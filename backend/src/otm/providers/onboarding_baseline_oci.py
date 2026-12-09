"""Apply one pinned baseline object per durable step, using actual OCI identities and readback."""

import re
from decimal import Decimal
from functools import partial
from typing import Literal
from uuid import UUID, uuid5

import oci
from pydantic import Field, model_validator

from otm.configuration.contracts import BaselinePublicationEvidence, BaselineVersion
from otm.contracts import Contract, Text
from otm.operations.contracts import canonical_hash
from otm.providers.baseline_oci import OciBaselineQualifier
from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.oci_write_transport import require_write_transport
from otm.providers.read_backoff_oci import (
    preflight_read,
    read_failure_details,
    retry_read,
    retry_refresh_read,
)
from otm.providers.verification_reads_oci import VerificationReadClient


# Billing currency must be independently qualified; the Budget API cannot establish it by echo.
class ChildBaselineScope(Contract):
    parent_tenancy_ocid: TenancyOcid
    tenancy_ocid: TenancyOcid
    environment: Literal["development", "staging", "production"]
    billing_currency: str
    # A verified successor recipe retains the namespace and object markers from setup.
    ownership_baseline_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)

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


# The exact conditional update returned a definitive client rejection before readback.
class OverrideUpdateRejected(RuntimeError):
    pass


# Distinguish a revoked worker read guard from one unavailable managed object.
class BaselineReadAuthorityChanged(RuntimeError):
    pass


# Distinguish ambiguous absence from a failed or positively conflicting ownership check.
class BoundBaselineObjectNotVisible(ValueError):
    pass


# A definitive SDK response anywhere in the causal chain stops immediate reconciliation.
def override_update_ambiguous(error):
    failure = read_failure_details(error)
    if failure["read_failure"] not in {"http", "network"}:
        return False
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, oci.exceptions.ServiceError):
            if error.status not in {408, 429} and (error.status < 500 or error.status == 501):
                return False
        error = error.__cause__ or error.__context__
    return True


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
        ownership_baseline_id=None,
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
        self.ownership_baseline_id = ownership_baseline_id or self.scope.ownership_baseline_id

    # Each logical object has a separate frozen request token, preserving partial setup progress.
    def keys(self):
        return ("policy", "quota", "budget", "namespace") + tuple(
            key
            for tag in self.baseline.content.tag_defaults
            for key in ("tag:" + tag.key, "default:" + tag.key)
        )

    # Desired content comes only from the pinned immutable recipe, never from a later publication.
    def desired(self, key, *, content=None):
        content = content if content is not None else self.baseline.content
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
            {
                "child": self.scope.tenancy_ocid,
                "baseline": str(self.ownership_baseline_id or self.baseline.id),
                "key": key,
            }
        )

    # Rebind verified object identities to this recipe without changing their provider ownership.
    def assignment_bindings(self, bindings):
        if set(bindings) != set(self.keys()):
            raise ValueError("BASELINE_INVENTORY_INCOMPLETE")
        return {key: self.assignment_binding(binding, key) for key, binding in bindings.items()}

    # Only the assigned recipe and payload hash change during promotion of an existing object.
    def assignment_binding(self, binding, key):
        if binding.logical_key != key or binding.tenancy_ocid != self.scope.tenancy_ocid:
            raise ValueError("BASELINE_BINDING_CHANGED")
        return BaselineObjectBinding.model_validate(
            {
                **binding.model_dump(),
                "baseline_id": self.baseline.id,
                "payload_hash": canonical_hash(self.desired(key)),
            }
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

    # A single read-only pass compares pinned resources independently, keeping successful results.
    # An eligible object 404 needs a complete authorized search of its child inventory.
    def observe_assigned(self, bindings, *, read_guard, effective=None, evidence=False, known=None):
        if read_guard is None:
            raise ValueError("BASELINE_READ_AUTHORITY_REQUIRED")
        bound = tuple(self._checked_binding(binding) for binding in bindings)
        inventory = {binding.logical_key: binding for binding in bound}
        if len(inventory) != len(bound) or frozenset(inventory) != frozenset(self.keys()):
            raise ValueError("BASELINE_INVENTORY_INCOMPLETE")
        for key, binding in inventory.items():
            parent_key = (
                "namespace"
                if key.startswith("tag:")
                else "tag:" + key.split(":", 1)[1]
                if key.startswith("default:")
                else None
            )
            if parent_key and binding.parent_ocid != inventory[parent_key].object_ocid:
                raise ValueError("BASELINE_PARENT_CHANGED")
            if binding.payload_hash != canonical_hash(self.desired(key)):
                raise ValueError("BASELINE_BINDING_CHANGED")

        # Lost authority must stop the whole pass, including after a delayed GET retry.
        def guard():
            try:
                read_guard()
            except Exception:
                raise BaselineReadAuthorityChanged("BASELINE_READ_AUTHORITY_CHANGED") from None

        if known is None:
            retry_refresh_read(self.verify_child, guard)
        observations = dict(known or {})
        default_pages = {}
        for key in self.keys():
            if key in observations:
                continue
            binding = inventory[key]
            namespace = observations.get("namespace")
            if (
                evidence
                and key.startswith(("tag:", "default:"))
                and (namespace is None or isinstance(namespace, dict) and namespace.get("conflict"))
            ):
                observations[key] = None
                continue
            if (
                evidence
                and key.startswith("tag:")
                and isinstance(namespace, dict)
                and namespace.get("missing") is True
            ):
                # Completed namespace deletion also removes its contained definitions.
                observations[key] = self.missing_object(binding, effective)
                continue
            parent = observations.get("tag:" + key.removeprefix("default:"))
            orphanable = (
                evidence
                and key.startswith("default:")
                and isinstance(parent, dict)
                and parent.get("missing") is True
            )
            if orphanable:
                observations[key] = self._observe_absence(
                    binding,
                    effective,
                    guard,
                    inspect_retained_default=True,
                    default_pages=default_pages,
                )
                continue
            try:
                response, expected = retry_refresh_read(
                    lambda binding=binding: self._read_owned(
                        binding, check_absence=evidence, read_retired_tag=evidence
                    ),
                    guard,
                )
                comparison = (
                    self.desired(key, content=effective) if effective is not None else expected
                )
                observations[key] = (
                    self._retired_tag_observation(binding, response, comparison)
                    if evidence
                    and (key == "namespace" or key.startswith("tag:"))
                    and response.data.is_retired is True
                    else self._repair_observation(key, response, comparison)
                    if evidence
                    else self._matches(response.data, comparison)
                )
            except BaselineReadAuthorityChanged:
                raise
            except BoundBaselineObjectNotVisible:
                pass
            except Exception as error:
                # Definitive read denial and exhausted eligible reads leave this object unknown.
                # TLS, malformed metadata and substituted bindings stop the entire pass.
                unavailable = isinstance(error, ValueError) and str(error) in {
                    "OCI_REFRESH_READ_UNVERIFIED",
                    "BASELINE_OBJECT_RETIRED",
                }
                if not unavailable and read_failure_details(error)["read_failure"] not in {
                    "http",
                    "network",
                    "object_pending",
                }:
                    raise
                observations[key] = None
            if key not in observations:
                observations[key] = self._observe_absence(
                    binding, effective, guard, default_pages=default_pages
                )
        guard()
        return observations

    # Use the inventory to qualify absence or identify the original default on a deleted parent.
    def _observe_absence(
        self, binding, effective, guard, *, inspect_retained_default=False, default_pages=None
    ):
        candidate, absent = self.replacement_inventory(
            binding, guard, include_original=inspect_retained_default, default_pages=default_pages
        )
        if absent:
            return self.missing_object(binding, effective)
        if candidate is None:
            return None
        if inspect_retained_default and candidate.id == binding.object_ocid:
            return self._orphan_default_observation(binding, effective)
        return {"conflict": True}

    # Keep exact overwrite evidence for editable fields only; OCI statement text stays in memory.
    def _repair_observation(self, key, response, expected):
        observed = {field: getattr(response.data, field, None) for field in expected}
        field = {"policy": "statements", "quota": "statements", "budget": "amount"}.get(key)
        matching = observed == expected
        result = {"matching": matching}
        if field is not None:
            value = observed[field]
            well_formed = (
                type(value) in {int, float} and 0 < value < 1_000_000_000_000
                if key == "budget"
                else isinstance(value, list) and all(isinstance(v, str) for v in value)
            )
            if (
                not matching
                and well_formed
                and all(
                    observed[name] == desired for name, desired in expected.items() if name != field
                )
            ):
                result["repair_fingerprint"] = canonical_hash(
                    {
                        "etag": response.headers["etag"],
                        "observed": observed,
                    }
                )
            if well_formed and key == "budget":
                result["expected"] = {
                    "monthly_amount": str(expected[field]),
                    "currency": self.scope.billing_currency,
                }
                result["observed"] = {
                    "monthly_amount": str(value),
                    "currency": self.scope.billing_currency,
                }
            elif well_formed:
                result["expected"] = {"Statement count": len(expected[field])}
                result["observed"] = {
                    "Statement count": len(value),
                    "Matches assigned statements": matching,
                }
        return result

    # Limit recreation to the managed baseline objects that have an exact inventory proof.
    def can_recreate(self, key):
        return key in self.keys()

    # Cover the exact destination slot; a retained default on its old parent is a separate slot.
    def replacement_inventory(
        self, binding, guard, *, new_parent=None, include_original=False, default_pages=None
    ):
        binding = self._checked_binding(binding)
        return self._slot_inventory(
            binding.logical_key,
            guard,
            parent_id=new_parent or binding.parent_ocid,
            original=binding,
            include_original=include_original,
            default_pages=default_pages,
        )

    # A slot is scoped by the qualified child and its exact parent, even before an OCI ID exists.
    def _slot_inventory(
        self, key, guard, *, parent_id, original=None, include_original=False, default_pages=None
    ):
        root = self.scope.tenancy_ocid
        desired = self.desired(key)
        names = {
            "policy": (partial(self.identity.list_policies, root), "name"),
            "quota": (partial(self.quotas.list_quotas, root), "name"),
            "budget": (partial(self.budgets.list_budgets, root), "display_name"),
            "namespace": (partial(self.identity.list_tag_namespaces, root), "name"),
        }
        if key.startswith("tag:"):
            inventory = partial(self.identity.list_tags, parent_id)
            field, expected = "name", desired["name"]
        elif key.startswith("default:"):
            expected = parent_id
            inventory = partial(self.identity.list_tag_defaults, compartment_id=root)
            field = "tag_definition_id"
        else:
            inventory, field = names[key]
            expected = desired[field]
        # A check shares compartment-default pages; write preflight always uses a fresh inventory.
        pages = default_pages if key.startswith("default:") and default_pages is not None else {}
        page, seen, candidates = None, set(), []
        for _ in range(10):
            # Retry only this exact page, with no secondary SDK retry policy.
            def read_page(page=page):
                return inventory(
                    limit=100,
                    **({"page": page} if page else {}),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )

            try:
                if page not in pages:
                    pages[page] = retry_refresh_read(read_page, guard)
                response = pages[page]
            except Exception as error:
                if str(error) == "OCI_REFRESH_READ_UNVERIFIED" or read_failure_details(error)[
                    "read_failure"
                ] in {"http", "network"}:
                    pages[page] = None
                    return None, False
                raise
            if response is None:
                return None, False
            if not isinstance(response.data, list):
                raise ValueError("BASELINE_INVENTORY_INVALID")
            for item in response.data:
                value = getattr(item, field, None)
                scope = getattr(item, "compartment_id", None) == root
                if not scope or not isinstance(value, str) or not isinstance(item.id, str):
                    raise ValueError("BASELINE_INVENTORY_INVALID")
                if getattr(item, "lifecycle_state", None) == "DELETED":
                    continue
                if original and item.id == original.object_ocid:
                    if key.startswith("default:") and value == original.parent_ocid:
                        if parent_id != original.parent_ocid:
                            continue
                        if include_original:
                            return item, False
                    return None, False
                if value.casefold() == expected.casefold():
                    candidates.append(item)
            page = response.headers.get("opc-next-page")
            if not page:
                if len(candidates) > 1:
                    raise ValueError("BASELINE_INVENTORY_INVALID")
                return (candidates[0], False) if candidates else (None, True)
            if not isinstance(page, str) or page in seen:
                raise ValueError("BASELINE_INVENTORY_INVALID")
            seen.add(page)
        return None, False

    # Add a reviewed tag or default once, using its verified parent and a durable acknowledgement.
    def add_rollout_leaf(self, key, operation, parent, guard, before_send, acknowledge, *, receipt):
        parent = self._checked_binding(parent)
        expected_parent = (
            "namespace" if key.startswith("tag:") else "tag:" + key.removeprefix("default:")
        )
        if not key.startswith(("tag:", "default:")) or parent.logical_key != expected_parent:
            raise ValueError("BASELINE_PARENT_CHANGED")
        desired = self.desired(key)
        token = str(uuid5(operation, "baseline-rollout:" + key))
        tags = {"otm-binding": self.marker(key), "otm-repair": token}
        parent_id = parent.object_ocid
        identifier = receipt.get("candidate") if receipt else None
        if not receipt:
            _, clear = self._slot_inventory(key, guard, parent_id=parent_id)
            if not clear:
                raise ValueError("BASELINE_DESTINATION_OCCUPIED")
            send, details, client = self.creation_request(key, desired, parent_id, tags)
            self.transport_guard(client)
            before_send()
            guard()
            try:
                identifier = send(
                    details, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy()
                ).data.id
            except Exception as error:
                if not override_update_ambiguous(error):
                    raise
                identifier = None
            if identifier is not None:
                acknowledge(identifier)
        if identifier is None:
            if key.startswith("default:"):
                raise ValueError("CONFIGURATION_UNVERIFIED")
            candidate, _ = self._slot_inventory(key, guard, parent_id=parent_id)
            if candidate is None or (candidate.freeform_tags or {}).get("otm-repair") != token:
                raise ValueError("CONFIGURATION_UNVERIFIED")
            identifier = candidate.id
            acknowledge(identifier)
        binding = BaselineObjectBinding(
            tenancy_ocid=self.scope.tenancy_ocid,
            baseline_id=self.baseline.id,
            logical_key=key,
            object_ocid=identifier,
            parent_ocid=parent_id,
            payload_hash=canonical_hash(desired),
            revision="awaiting-readback",
        )

        # Read the exact candidate ID; tag definitions also require this operation’s marker.
        def readback():
            try:
                response, _ = self._read_owned(binding, check_absence=True)
            except BoundBaselineObjectNotVisible:
                response = None
            if response is None:
                raise ValueError("BASELINE_OBJECT_NOT_READY")
            if not self._matches(response.data, desired) or (
                key.startswith("tag:")
                and (response.data.freeform_tags or {}).get("otm-repair") != token
            ):
                raise ValueError("BASELINE_CONTENT_UNVERIFIED")
            return response

        response = retry_refresh_read(readback, guard)
        guard()
        return binding.model_copy(update={"revision": response.headers["etag"]})

    # Remove only the reviewed root default and use exact scoped inventory to prove absence.
    def remove_rollout_default(self, binding, guard, before_send, *, receipt):
        if not binding.logical_key.startswith("default:"):
            raise ValueError("BASELINE_DEFAULT_REQUIRED")
        if not receipt:
            try:
                response, old = retry_refresh_read(
                    lambda: self._read_owned(binding, check_absence=True), guard
                )
            except BoundBaselineObjectNotVisible:
                response = None
            if response is not None:
                if not self._matches(response.data, old):
                    raise ValueError("BASELINE_CONTENT_UNVERIFIED")
                self.transport_guard(self.identity)
                before_send()
                guard()
                try:
                    self.identity.delete_tag_default(
                        binding.object_ocid,
                        if_match=response.headers["etag"],
                        retry_strategy=oci.retry.NoneRetryStrategy(),
                    )
                except Exception as error:
                    if not override_update_ambiguous(error):
                        raise
                receipt = True
        if receipt:
            # A successful point read can still expose the old default while deletion propagates.
            def read_deleted():
                try:
                    self._read_owned(binding, check_absence=True, waiting_for_delete=True)
                except BoundBaselineObjectNotVisible:
                    return
                raise ValueError("BASELINE_OBJECT_NOT_READY")

            retry_refresh_read(read_deleted, guard)
        candidate, clear = self.replacement_inventory(binding, guard)
        if candidate is not None or not clear:
            raise ValueError("CONFIGURATION_UNVERIFIED")
        guard()

    # Inspect the complete child-root default inventory before any rollout writes that add slots.
    def require_rollout_default_capacity(self, guard, additions, removing):
        root = self.scope.tenancy_ocid
        page, seen, active = None, set(), set()
        for _ in range(10):
            response = retry_refresh_read(
                lambda page=page: self.identity.list_tag_defaults(
                    compartment_id=root,
                    limit=100,
                    **({"page": page} if page else {}),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ),
                guard,
            )
            if not isinstance(response.data, list):
                raise ValueError("BASELINE_INVENTORY_INVALID")
            for value in response.data:
                if value.compartment_id != root or not isinstance(value.id, str):
                    raise ValueError("BASELINE_INVENTORY_INVALID")
                if value.lifecycle_state != "DELETED":
                    active.add(value.id)
            page = response.headers.get("opc-next-page")
            if not page:
                if len(active - removing) + additions > 20:
                    raise ValueError("BASELINE_TAG_DEFAULT_CAPACITY")
                return
            if not isinstance(page, str) or page in seen:
                break
            seen.add(page)
        raise ValueError("BASELINE_INVENTORY_INVALID")

    # Absence fingerprints fence the original binding and the immutable recipe.
    def missing_object(self, binding, effective):
        expected = self.desired(binding.logical_key, content=effective)
        return {
            "missing": True,
            "expected": expected,
            "repair_fingerprint": canonical_hash(
                {
                    "binding": binding.model_dump(mode="json"),
                    "expected": expected,
                    "owner": self.marker(binding.logical_key),
                }
            ),
        }

    # A default's retained ID and deleted parent authorize only creating against a new parent.
    # OCI can mask an orphan on direct GET; the original baseline and approved inventory bind it.
    def _orphan_default_observation(self, binding, effective):
        expected = self.desired(binding.logical_key, content=effective)
        return {
            "orphaned": True,
            "expected": expected,
            "repair_fingerprint": canonical_hash(
                {"orphaned": binding.model_dump(mode="json"), "expected": expected}
            ),
        }

    # Recognize only an owned tag definition or namespace with retirement as its sole difference.
    def _retired_tag_observation(self, binding, response, expected):
        if not self._matches(response.data, expected):
            return {"matching": False}
        return {
            "reactivate": True,
            "expected": {**expected, "is_retired": False},
            "repair_fingerprint": canonical_hash(
                {
                    "binding": binding.model_dump(mode="json"),
                    "etag": response.headers["etag"],
                    "expected": expected,
                    "is_retired": True,
                }
            ),
        }

    # Retain the exact binding and recheck the reviewed state before a single reactivation.
    def reactivate_tag(self, binding, fingerprint, guard, before_send, *, receipt):
        key = binding.logical_key
        if key != "namespace" and not key.startswith("tag:"):
            raise ValueError("TAG_REACTIVATION_BINDING_REQUIRED")
        if not receipt:
            response, expected = retry_refresh_read(
                lambda: self._read_owned(binding, read_retired_tag=True), guard
            )
            if response.data.is_retired is not True or (
                self._retired_tag_observation(binding, response, expected).get("repair_fingerprint")
                != fingerprint
            ):
                raise ValueError("OCI_REPAIR_OBSERVATION_CHANGED")
            self.transport_guard(self.identity)
            before_send()
            guard()
            try:
                if key == "namespace":
                    # UpdateTagNamespace has no If-Match option. Change only its retirement flag.
                    self.identity.update_tag_namespace(
                        binding.object_ocid,
                        oci.identity.models.UpdateTagNamespaceDetails(is_retired=False),
                        retry_strategy=oci.retry.NoneRetryStrategy(),
                    )
                else:
                    self.identity.update_tag(
                        binding.parent_ocid,
                        expected["name"],
                        oci.identity.models.UpdateTagDetails(is_retired=False),
                        if_match=response.headers["etag"],
                        retry_strategy=oci.retry.NoneRetryStrategy(),
                        enable_strict_url_encoding=True,
                    )
            except Exception as error:
                if isinstance(error, oci.exceptions.ServiceError) and error.status in {400, 412}:
                    raise OverrideUpdateRejected(error.status) from None
                if not override_update_ambiguous(error):
                    raise

        # A retired result can still be visible during propagation of the acknowledged change.
        def readback():
            response, expected = self._read_owned(binding, read_retired_tag=True)
            if not self._matches(response.data, expected):
                raise ValueError("BASELINE_CONTENT_UNVERIFIED")
            if response.data.is_retired is True:
                raise ValueError("BASELINE_OBJECT_NOT_READY")
            return response, expected

        response, expected = retry_refresh_read(readback, guard)
        guard()
        return binding, self._repair_observation(key, response, expected)

    # Reuse onboarding creation after proving absence; subsequent deliveries only reconcile.
    def recreate_object(
        self,
        binding,
        content,
        operation,
        fingerprint,
        guard,
        before_send,
        acknowledge,
        *,
        receipt,
        parent=None,
        orphaned=False,
    ):
        key = binding.logical_key
        expected = self.desired(key, content=content)
        parent_id = parent.object_ocid if parent else binding.parent_ocid
        if orphaned and (
            not key.startswith("default:")
            or parent is None
            or parent.logical_key != "tag:" + key.removeprefix("default:")
            or parent_id == binding.parent_ocid
        ):
            raise ValueError("OCI_REPAIR_OBSERVATION_CHANGED")
        source = self._orphan_default_observation if orphaned else self.missing_object
        if source(binding, content)["repair_fingerprint"] != fingerprint:
            raise ValueError("OCI_REPAIR_OBSERVATION_CHANGED")
        token = str(uuid5(operation, "replace:" + key))
        tags = {"otm-binding": self.marker(key), "otm-repair": token}
        candidate_id = receipt.get("candidate") if receipt else None
        if not receipt:
            replaced_namespace = key.startswith("tag:") and parent_id != binding.parent_ocid
            if not orphaned and not replaced_namespace:
                try:
                    retry_refresh_read(lambda: self._read_owned(binding, check_absence=True), guard)
                except BoundBaselineObjectNotVisible:
                    pass
                else:
                    raise ValueError("OCI_REPAIR_OBSERVATION_CHANGED")
            _, absent = self.replacement_inventory(binding, guard, new_parent=parent_id)
            if not absent:
                raise ValueError("OCI_REPAIR_OBSERVATION_CHANGED")
            call, details, client = self.creation_request(key, expected, parent_id, tags)
            self.transport_guard(client)
            before_send()
            guard()
            try:
                response = call(
                    details, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy()
                )
                candidate_id = response.data.id
            except Exception as error:
                if isinstance(error, oci.exceptions.ServiceError) and error.status == 400:
                    raise OverrideUpdateRejected(400) from None
                if not override_update_ambiguous(error):
                    raise
                candidate_id = None
            if candidate_id is not None:
                self.replacement_binding(binding, candidate_id, parent_id)
                acknowledge(candidate_id)
        if candidate_id is None:
            # OCI tag defaults cannot carry a dispatch marker. Without an acknowledged ID,
            # keep the operation held for review rather than attributing someone else's create.
            if key.startswith("default:"):
                raise ValueError("CONFIGURATION_UNVERIFIED")
            item, _ = self.replacement_inventory(binding, guard, new_parent=parent_id)
            if item is None or (item.freeform_tags or {}).get("otm-repair") != token:
                raise ValueError("CONFIGURATION_UNVERIFIED")
            candidate_id = item.id
            self.replacement_binding(binding, candidate_id, parent_id)
            acknowledge(candidate_id)
        candidate = self.replacement_binding(binding, candidate_id, parent_id)

        # Only the just-created exact ID may get bounded visibility retries.
        def readback():
            try:
                response, _ = self._read_owned(candidate, check_absence=True)
            except BoundBaselineObjectNotVisible:
                response = None
            if response is None:
                raise ValueError("BASELINE_OBJECT_NOT_READY") from None
            if (
                not key.startswith("default:")
                and (response.data.freeform_tags or {}).get("otm-repair") != token
                or not self._matches(response.data, expected)
            ):
                raise ValueError("BASELINE_OWNERSHIP_UNVERIFIED")
            return response

        response = retry_refresh_read(readback, guard)
        if key == "budget":
            # Budget names are not unique. A concurrent create must not leave two active slots.
            item, _ = self.replacement_inventory(binding, guard)
            if item is None or item.id != candidate.object_ocid:
                raise ValueError("CONFIGURATION_UNVERIFIED")
        return (
            candidate.model_copy(update={"revision": response.headers["etag"]}),
            self._repair_observation(key, response, expected),
        )

    # Preserve the original recipe and scope while replacing one exact OCID and verified parent.
    def replacement_binding(self, binding, candidate_id, parent_id):
        if candidate_id == binding.object_ocid:
            raise ValueError("BASELINE_BINDING_CHANGED")
        return BaselineObjectBinding.model_validate(
            {**binding.model_dump(), "object_ocid": candidate_id, "parent_ocid": parent_id}
        )

    # Dependent tag writes require the exact parent and its independently verified ownership.
    def verify_replacement_parent(self, binding, guard):
        response, expected = retry_refresh_read(lambda: self._read_owned(binding), guard)
        if not self._matches(response.data, expected):
            raise ValueError("BASELINE_PARENT_CHANGED")
        return self._repair_observation(binding.logical_key, response, expected)

    # Update an exact bound value with CAS, then independently verify the effective values.
    def apply_override(
        self,
        binding,
        old,
        desired,
        *,
        guard,
        checkpoint,
        before_send,
        repair_fingerprint=None,
        observe_result=False,
    ):
        key = binding.logical_key
        clients = {
            "policy": (
                self.identity,
                self.identity.update_policy,
                oci.identity.models.UpdatePolicyDetails,
            ),
            "quota": (self.quotas, self.quotas.update_quota, oci.limits.models.UpdateQuotaDetails),
            "budget": (
                self.budgets,
                self.budgets.update_budget,
                oci.budget.models.UpdateBudgetDetails,
            ),
        }
        if key.startswith("default:"):
            client, send, model = (
                self.identity,
                self.identity.update_tag_default,
                oci.identity.models.UpdateTagDefaultDetails,
            )
            fields = ("value", "is_required")
        else:
            client, send, model = clients[key]
            fields = ("amount",) if key == "budget" else ("statements",)
        return_observation = bool(repair_fingerprint or observe_result)
        previous = self.desired(key, content=old)
        expected = self.desired(key, content=desired)

        # Reconcile only the exact object and distinguish an old visible value from foreign drift.
        def readback():
            response, _ = self._read_owned(binding)
            if not self._matches(response.data, expected):
                if self._matches(response.data, previous) or (
                    repair_fingerprint
                    and self._repair_observation(key, response, expected).get("repair_fingerprint")
                    == repair_fingerprint
                ):
                    raise ValueError("BASELINE_OBJECT_NOT_READY")
                raise ValueError("OVERRIDE_OBJECT_CHANGED")
            return response

        if not checkpoint:
            response, _ = retry_refresh_read(lambda: self._read_owned(binding), guard)
            if self._matches(response.data, expected):
                guard()
                return (
                    self._repair_observation(key, response, expected)
                    if return_observation
                    else None
                )
            if repair_fingerprint:
                if (
                    self._repair_observation(key, response, expected).get("repair_fingerprint")
                    != repair_fingerprint
                ):
                    raise ValueError("OCI_REPAIR_OBSERVATION_CHANGED")
            elif not self._matches(response.data, previous):
                raise ValueError("OVERRIDE_OBJECT_CHANGED")
            details = model(**{field: expected[field] for field in fields})
            etag = response.headers["etag"]
            self.transport_guard(client)
            before_send(binding, canonical_hash(expected), etag)
            guard()
            try:
                send(
                    binding.object_ocid,
                    details,
                    if_match=etag,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            except Exception as error:
                if isinstance(error, oci.exceptions.ServiceError) and (
                    error.status == 400 or (repair_fingerprint and error.status == 412)
                ):
                    raise OverrideUpdateRejected(error.status) from None
                # Only ambiguous transport or server errors permit immediate readback.
                if not override_update_ambiguous(error):
                    raise
        response = retry_refresh_read(readback, guard)
        guard()
        return self._repair_observation(key, response, expected) if return_observation else None

    # Compare only authored fields; no raw provider values enter an observation result.
    def _matches(self, value, expected):
        return all(getattr(value, key, None) == desired for key, desired in expected.items())

    # Exact matching is still required by onboarding write readback.
    def _read_verified(self, binding):
        try:
            response, expected = self._read_owned(binding)
            if not self._matches(response.data, expected):
                raise ValueError("BASELINE_CONTENT_UNVERIFIED")
            return binding.model_copy(update={"revision": response.headers["etag"]})
        except Exception:
            raise ChildBaselineBlocked("BASELINE_OBJECT_UNVERIFIED") from None

    # Read exact identity, ownership and positive parent/lifecycle evidence before comparing data.
    def _read_owned(
        self, binding, *, check_absence=False, read_retired_tag=False, waiting_for_delete=False
    ):
        binding = self._checked_binding(binding)
        expected = self.desired(binding.logical_key)
        if binding.payload_hash != canonical_hash(expected):
            raise ValueError("BASELINE_BINDING_CHANGED")
        try:
            response = self._get(binding.logical_key, binding.object_ocid, binding.parent_ocid)
        except oci.exceptions.ServiceError as error:
            if check_absence and self.can_recreate(binding.logical_key) and error.status == 404:
                raise BoundBaselineObjectNotVisible() from None
            raise
        value = response.data
        if value.id != binding.object_ocid or value.compartment_id != self.scope.tenancy_ocid:
            raise ValueError("BASELINE_BINDING_CHANGED")
        if (
            check_absence
            and self.can_recreate(binding.logical_key)
            and value.lifecycle_state == "DELETED"
        ):
            raise BoundBaselineObjectNotVisible()
        if waiting_for_delete and value.lifecycle_state == "DELETING":
            raise ValueError("BASELINE_OBJECT_NOT_READY")
        tag = binding.logical_key == "namespace" or binding.logical_key.startswith("tag:")
        retired_tag = tag and read_retired_tag and value.is_retired is True
        # OCI returns INACTIVE for retired tags; the opt-in still verifies exact ownership.
        if value.lifecycle_state != "ACTIVE" and not (
            value.lifecycle_state == "INACTIVE" and retired_tag
        ):
            if value.lifecycle_state not in {"CREATING", "UPDATING"}:
                raise ValueError("BASELINE_OBJECT_RETIRED")
            raise ValueError("BASELINE_OBJECT_NOT_READY")
        if tag and value.is_retired is not False and not retired_tag:
            raise ValueError("BASELINE_OBJECT_RETIRED")
        if not binding.logical_key.startswith("default:") and (value.freeform_tags or {}).get(
            "otm-binding"
        ) != self.marker(binding.logical_key):
            raise ValueError("BASELINE_OWNERSHIP_UNVERIFIED")
        if binding.logical_key.startswith("tag:") and value.tag_namespace_id != binding.parent_ocid:
            raise ValueError("BASELINE_PARENT_CHANGED")
        if (
            binding.logical_key.startswith("default:")
            and value.tag_definition_id != binding.parent_ocid
        ):
            raise ValueError("BASELINE_PARENT_CHANGED")
        if not response.headers.get("etag"):
            raise ValueError("BASELINE_CONTENT_UNVERIFIED")
        return response, expected

    # Read the exact owned budget, preserving actual values even when they differ from the recipe.
    def read_owned_budget(self, binding):
        if binding.logical_key != "budget":
            raise ValueError("BASELINE_BINDING_CHANGED")
        return self._read_owned(binding)[0].data

    # Construct the same OCI request for onboarding and selected recreation.
    def creation_request(self, key, desired, parent_id, tags):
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
            details = oci.limits.models.CreateQuotaDetails(**common, **desired, freeform_tags=tags)
        elif key == "budget":
            call = self.budgets.create_budget
            details = oci.budget.models.CreateBudgetDetails(**common, **desired, freeform_tags=tags)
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
            self.quotas if key == "quota" else self.budgets if key == "budget" else self.identity
        )
        return call, details, client

    # Perform exactly one create after parent/scope checks, then an independent exact-ID readback.
    def create(self, key, operation_id, *, parent=None, before_send, capture_receipt=None):
        try:
            if not isinstance(operation_id, UUID):
                raise ValueError("BASELINE_STEP_REQUIRED")
            preflight_read(self.verify_child, before_send)
            desired = self.desired(key)
            parent_id = preflight_read(lambda: self.parent(key, parent), before_send)
            tags = {"otm-binding": self.marker(key)}
            call, details, client = self.creation_request(key, desired, parent_id, tags)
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
