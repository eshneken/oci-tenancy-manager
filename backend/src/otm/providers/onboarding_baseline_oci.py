"""Apply one pinned baseline object per durable step, using actual OCI identities and readback."""

import re
from decimal import Decimal
from functools import partial
from typing import Literal
from uuid import UUID, uuid5

import oci
from pydantic import model_validator

from otm.configuration.contracts import BaselinePublicationEvidence, BaselineVersion
from otm.contracts import Contract, Text
from otm.operations.contracts import canonical_hash
from otm.providers.baseline_oci import OciBaselineQualifier
from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.oci_write_transport import require_write_transport
from otm.providers.read_backoff_oci import preflight_read, retry_read
from otm.providers.verification_reads_oci import VerificationReadClient


# Billing currency must be independently qualified; the Budget API cannot establish it by echo.
class ChildBaselineScope(Contract):
    parent_tenancy_ocid: TenancyOcid
    tenancy_ocid: TenancyOcid
    environment: Literal["development", "staging", "production"]
    billing_currency: str

    # Fixed child scope cannot be substituted by a root or a guessed currency.
    @model_validator(mode="after")
    def child_scope(self):
        if (
            self.parent_tenancy_ocid == self.tenancy_ocid
            or re.fullmatch(r"[A-Z]{3}", self.billing_currency) is None
        ):
            raise ValueError("QUALIFIED_CHILD_BASELINE_SCOPE_REQUIRED")
        return self


# A retained binding identifies one exact resource; names and desired hashes never stand in for IDs.
class BaselineObjectBinding(Contract):
    tenancy_ocid: TenancyOcid
    baseline_id: UUID
    logical_key: Text
    object_ocid: Text
    parent_ocid: Text | None = None
    payload_hash: Text
    revision: Text

    # Resource kinds and parent kinds are closed; arbitrary strings cannot become SDK URL paths.
    @model_validator(mode="after")
    def exact_resource_kinds(self):
        kinds = {
            "policy": "policy",
            "quota": "quota",
            "budget": "budget",
            "namespace": "tagnamespace",
        }
        kind = (
            "tagdefinition"
            if self.logical_key.startswith("tag:")
            else "tagdefault"
            if self.logical_key.startswith("default:")
            else kinds.get(self.logical_key)
        )
        parent = (
            "tagnamespace"
            if kind == "tagdefinition"
            else "tagdefinition"
            if kind == "tagdefault"
            else None
        )
        for value, expected in ((self.object_ocid, kind), (self.parent_ocid, parent)):
            if expected is None:
                if value is not None:
                    raise ValueError("BASELINE_RESOURCE_KIND_CHANGED")
            elif (
                value is None
                or re.fullmatch(
                    rf"ocid1\.{expected}\.oc1\.[a-z0-9-]{{0,80}}\.[a-z0-9]{{1,220}}", value
                )
                is None
            ):
                raise ValueError("BASELINE_RESOURCE_KIND_CHANGED")
        return self


# No raw provider errors or authored statements are returned in mutation failures.
class ChildBaselineBlocked(RuntimeError):
    pass


# Dependencies are child-signed SDK clients; this adapter does not own transactions or retries.
class ChildBaselineWriter:
    # Parent membership, child region and signer probes belong to the injected fresh scope check.
    def __init__(
        self,
        scope,
        baseline,
        identity,
        quotas,
        budgets,
        verify_child,
        *,
        transport_guard=require_write_transport,
    ):
        self.scope = ChildBaselineScope.model_validate(scope)
        self.baseline = BaselineVersion.model_validate(baseline)
        BaselinePublicationEvidence(
            qualification_version="baseline-structure-oci-1", baseline=self.baseline
        )
        OciBaselineQualifier().qualify(self.baseline.content)
        self.identity, self.quotas, self.budgets = identity, quotas, budgets
        self.verify_child = verify_child
        self.transport_guard = transport_guard

    # Each logical object has a separate frozen request token, preserving partial setup progress.
    def keys(self):
        return ("policy", "quota", "budget", "namespace") + tuple(
            key
            for tag in self.baseline.content.tag_defaults
            for key in ("tag:" + tag.key, "default:" + tag.key)
        )

    # Desired content comes only from the pinned immutable recipe, never from a later publication.
    def desired(self, key):
        content = self.baseline.content
        if key == "policy":
            return {
                "name": f"otm-{self.scope.environment}-application",
                "statements": list(content.policy_statements),
            }
        if key == "quota":
            return {
                "name": f"otm-{self.scope.environment}-quota",
                "statements": list(content.quota_statements),
            }
        if key == "budget":
            if content.budget_currency != self.scope.billing_currency:
                raise ValueError("BILLING_CURRENCY_NOT_QUALIFIED")
            amount = float(content.monthly_budget_amount)
            if Decimal(str(amount)) != content.monthly_budget_amount:
                raise ValueError("BUDGET_AMOUNT_NOT_REPRESENTABLE")
            return {
                "display_name": f"otm-{self.scope.environment}-budget",
                "amount": amount,
                "reset_period": "MONTHLY",
                "target_type": "COMPARTMENT",
                "targets": [self.scope.tenancy_ocid],
            }
        if key == "namespace":
            return {"name": "OTM"}
        for tag in content.tag_defaults:
            if key == "tag:" + tag.key:
                return {"name": tag.key, "is_cost_tracking": False}
            if key == "default:" + tag.key:
                return {"value": tag.value, "is_required": False}
        raise ValueError("PINNED_BASELINE_OBJECT_REQUIRED")

    # Marker scope excludes user names and binds each exact logical resource to this baseline/child.
    def marker(self, key):
        return canonical_hash(
            {"child": self.scope.tenancy_ocid, "baseline": str(self.baseline.id), "key": key}
        )

    # Independent GETs use only closed resource kinds and a retained exact provider identity.
    def _get(self, key, identifier, parent_id=None):
        if key == "policy":
            return self.identity.get_policy(
                identifier, retry_strategy=oci.retry.NoneRetryStrategy()
            )
        if key == "quota":
            return self.quotas.get_quota(identifier, retry_strategy=oci.retry.NoneRetryStrategy())
        if key == "budget":
            return self.budgets.get_budget(identifier, retry_strategy=oci.retry.NoneRetryStrategy())
        if key == "namespace":
            return self.identity.get_tag_namespace(
                identifier, retry_strategy=oci.retry.NoneRetryStrategy()
            )
        if key.startswith("tag:"):
            if parent_id is None:
                raise ValueError("BASELINE_PARENT_REQUIRED")
            # The released get_tag wrapper rejects this encoding option even though its
            # BaseClient supports it. Keep every dynamic name one encoded path component.
            return self.identity.base_client.call_api(
                "/tagNamespaces/{tagNamespaceId}/tags/{tagName}",
                "GET",
                path_params={"tagNamespaceId": parent_id, "tagName": key.split(":", 1)[1]},
                header_params={"accept": "application/json", "content-type": "application/json"},
                response_type="Tag",
                enable_strict_url_encoding=True,
            )
        if key.startswith("default:"):
            return self.identity.get_tag_default(
                identifier, retry_strategy=oci.retry.NoneRetryStrategy()
            )
        raise ValueError("PINNED_BASELINE_OBJECT_REQUIRED")

    # A descendant write independently verifies its recorded parent rather than trusting a DTO.
    def parent(self, key, binding):
        expected = (
            "namespace"
            if key.startswith("tag:")
            else "tag:" + key.split(":", 1)[1]
            if key.startswith("default:")
            else None
        )
        if expected is None:
            if binding is not None:
                raise ValueError("UNEXPECTED_PARENT_BINDING")
            return None
        binding = BaselineObjectBinding.model_validate(binding)
        if binding.logical_key != expected:
            raise ValueError("BASELINE_PARENT_CHANGED")
        self.read(binding)
        return binding.object_ocid

    # Readback validates actual scope, ownership, hierarchy and content independently.
    def read(self, binding):
        try:
            binding = self._checked_binding(binding)
            self.verify_child()
            return self._read_verified(binding)
        except Exception:
            raise ChildBaselineBlocked("BASELINE_OBJECT_UNVERIFIED") from None

    # One bounded pass shares parent/child discovery; each exact object still gets its independent
    # content, ownership, lifecycle and ETag validation. Mutations retain their own scope checks.
    def read_many(self, bindings, *, read_guard=None):
        # Only this pass's cached metadata is discarded; verified objects are not read again.
        def invalidate(detail):
            if detail["read_failure"] not in {"http", "network"} and isinstance(
                self.identity, VerificationReadClient
            ):
                self.identity.invalidate()

        try:
            bindings = tuple(self._checked_binding(binding) for binding in bindings)
            if read_guard is None:
                self.verify_child()
                return tuple(self._read_verified(binding) for binding in bindings)
            retry_read(self.verify_child, guard=read_guard, on_retry=invalidate)
            return tuple(
                retry_read(
                    lambda binding=binding: self._read_verified(binding),
                    guard=read_guard,
                    on_retry=invalidate,
                )
                for binding in bindings
            )
        except Exception:
            raise ChildBaselineBlocked("BASELINE_OBJECT_UNVERIFIED") from None

    # Reject a foreign object binding before any parent discovery or object request is sent.
    def _checked_binding(self, binding):
        binding = BaselineObjectBinding.model_validate(binding)
        if (
            binding.tenancy_ocid != self.scope.tenancy_ocid
            or binding.baseline_id != self.baseline.id
        ):
            raise ValueError("BASELINE_BINDING_CHANGED")
        return binding

    # The public entry points establish the scope before reaching the per-object validation.
    def _read_verified(self, binding):
        try:
            binding = BaselineObjectBinding.model_validate(binding)
            if (
                binding.tenancy_ocid != self.scope.tenancy_ocid
                or binding.baseline_id != self.baseline.id
            ):
                raise ValueError("BASELINE_BINDING_CHANGED")
            expected = self.desired(binding.logical_key)
            response = self._get(binding.logical_key, binding.object_ocid, binding.parent_ocid)
            value = response.data
            if value.id != binding.object_ocid or value.compartment_id != self.scope.tenancy_ocid:
                raise ValueError("BASELINE_BINDING_CHANGED")
            if value.lifecycle_state != "ACTIVE":
                if value.lifecycle_state not in {"CREATING", "UPDATING"}:
                    raise ValueError("BASELINE_OBJECT_RETIRED")
                raise ValueError("BASELINE_OBJECT_NOT_READY")
            if (
                binding.logical_key == "namespace" or binding.logical_key.startswith("tag:")
            ) and value.is_retired is not False:
                raise ValueError("BASELINE_OBJECT_RETIRED")
            if not binding.logical_key.startswith("default:") and (value.freeform_tags or {}).get(
                "otm-binding"
            ) != self.marker(binding.logical_key):
                raise ValueError("BASELINE_OWNERSHIP_UNVERIFIED")
            if (
                binding.logical_key.startswith("tag:")
                and value.tag_namespace_id != binding.parent_ocid
            ):
                raise ValueError("BASELINE_PARENT_CHANGED")
            if (
                binding.logical_key.startswith("default:")
                and value.tag_definition_id != binding.parent_ocid
            ):
                raise ValueError("BASELINE_PARENT_CHANGED")
            if any(getattr(value, key, None) != desired for key, desired in expected.items()):
                raise ValueError("BASELINE_CONTENT_UNVERIFIED")
            if binding.payload_hash != canonical_hash(expected) or not response.headers.get("etag"):
                raise ValueError("BASELINE_CONTENT_UNVERIFIED")
            return binding.model_copy(update={"revision": response.headers["etag"]})
        except Exception:
            raise ChildBaselineBlocked("BASELINE_OBJECT_UNVERIFIED") from None

    # Perform exactly one create after parent/scope checks, then an independent exact-ID readback.
    def create(self, key, operation_id, *, parent=None, before_send, capture_receipt=None):
        try:
            if not isinstance(operation_id, UUID):
                raise ValueError("BASELINE_STEP_REQUIRED")
            preflight_read(self.verify_child, before_send)
            desired = self.desired(key)
            parent_id = preflight_read(lambda: self.parent(key, parent), before_send)
            tags = {"otm-binding": self.marker(key)}
            common = {
                "compartment_id": self.scope.tenancy_ocid,
                "description": "Application managed configuration",
            }
            if key == "policy":
                call = self.identity.create_policy
                details = oci.identity.models.CreatePolicyDetails(
                    **common, **desired, freeform_tags=tags
                )
            elif key == "quota":
                call = self.quotas.create_quota
                details = oci.limits.models.CreateQuotaDetails(
                    **common, **desired, freeform_tags=tags
                )
            elif key == "budget":
                call = self.budgets.create_budget
                details = oci.budget.models.CreateBudgetDetails(
                    **common, **desired, freeform_tags=tags
                )
            elif key == "namespace":
                call = self.identity.create_tag_namespace
                details = oci.identity.models.CreateTagNamespaceDetails(
                    **common, **desired, freeform_tags=tags
                )
            elif key.startswith("tag:"):
                call = partial(self.identity.create_tag, parent_id)
                details = oci.identity.models.CreateTagDetails(
                    description=common["description"], **desired, freeform_tags=tags
                )
            else:
                call = self.identity.create_tag_default
                details = oci.identity.models.CreateTagDefaultDetails(
                    compartment_id=self.scope.tenancy_ocid, tag_definition_id=parent_id, **desired
                )
            client = (
                self.quotas
                if key == "quota"
                else self.budgets
                if key == "budget"
                else self.identity
            )
            self.transport_guard(client)
            before_send()
        except Exception:
            raise ChildBaselineBlocked("BASELINE_PREFLIGHT_FAILED") from None
        try:
            response = call(
                details,
                opc_retry_token=str(uuid5(operation_id, key)),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            binding = BaselineObjectBinding(
                tenancy_ocid=self.scope.tenancy_ocid,
                baseline_id=self.baseline.id,
                logical_key=key,
                object_ocid=response.data.id,
                parent_ocid=parent_id,
                payload_hash=canonical_hash(desired),
                revision="awaiting-readback",
            )
            if capture_receipt is not None:
                capture_receipt(binding)
                return binding
            return self.read(binding)
        except Exception:
            raise ChildBaselineBlocked("BASELINE_WRITE_OUTCOME_UNKNOWN") from None
