"""Exact child administrator assignments and public API keys; never parent-domain mutations."""

import hashlib
import re
from typing import Annotated, Literal
from uuid import uuid5

import oci
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import Field, model_validator

from otm.contracts import Contract, Text, UtcInstant
from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
from otm.providers.read_backoff_oci import preflight_read, retry_refresh_read

Guid = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


# Native and SCIM identifiers are frozen together; display names alone cannot authorize a write.
class ChildAdministratorTargets(Contract):
    scope: ChildIdentityScope
    group_id: Guid
    group_ocid: Annotated[str, Field(pattern=r"^ocid1\.group\.oc1\.[a-z0-9-]*\.[a-z0-9]+$")]
    role_id: Guid


# Only public key metadata and exact provider identifiers cross the durable receipt boundary.
class ChildAccessReceipt(Contract):
    kind: Literal["group", "role", "key"]
    subject: ChildUserBinding
    targets: ChildAdministratorTargets
    provider_id: Text
    uploaded_at: UtcInstant | None = Field(default=None, exclude_if=lambda value: value is None)
    fingerprint: Annotated[str, Field(pattern=r"^(?:[a-f0-9]{2}:){15}[a-f0-9]{2}$")] | None = None

    via_administrators: Literal[True] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # A console-only subject cannot gain an API key, and all receipt scopes must agree.
    @model_validator(mode="after")
    def bound_subject(self):
        if self.subject.scope != self.targets.scope or (self.kind == "key") != (
            self.fingerprint is not None
        ):
            raise ValueError("CHILD_ACCESS_RECEIPT_CHANGED")
        if self.via_administrators and (
            self.kind != "role"
            or (self.subject.purpose != "automation" and not self.subject.adopted)
        ):
            raise ValueError("CHILD_ACCESS_RECEIPT_CHANGED")
        if self.kind != "key" and self.uploaded_at is not None:
            raise ValueError("CHILD_ACCESS_RECEIPT_CHANGED")
        if self.kind == "key" and (
            self.subject.purpose != "automation" or self.provider_id != self.fingerprint
        ):
            raise ValueError("CHILD_ACCESS_RECEIPT_CHANGED")
        if self.kind == "group" and not re.fullmatch(
            r"ocid1\.groupmembership\.oc1\.[a-z0-9-]*\.[a-z0-9]+", self.provider_id
        ):
            raise ValueError("CHILD_ACCESS_RECEIPT_CHANGED")
        if self.kind == "role" and not re.fullmatch(r"[a-f0-9]{32}", self.provider_id):
            raise ValueError("CHILD_ACCESS_RECEIPT_CHANGED")
        return self


# Failures disclose no SDK body and never authorize resending a possibly accepted mutation.
class ChildAccessBlocked(RuntimeError):
    pass


# Canonical serialization excludes appended private PEMs or other hidden upload content.
def canonical_public(public_pem):
    if not isinstance(public_pem, str) or len(public_pem) > 4096:
        raise ValueError("RSA_PUBLIC_KEY_REQUIRED")
    public = serialization.load_pem_public_key(public_pem.encode("ascii"))
    if not isinstance(public, rsa.RSAPublicKey) or not 2048 <= public.key_size <= 4096:
        raise ValueError("RSA_PUBLIC_KEY_REQUIRED")
    canonical = public.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")
    if public_pem.strip() != canonical.strip():
        raise ValueError("CANONICAL_PUBLIC_KEY_REQUIRED")
    return canonical


# OCI uses MD5 public-key fingerprints for identity; independent byte equality still verifies
# content.
def public_fingerprint(public_pem):
    public = serialization.load_pem_public_key(canonical_public(public_pem).encode("ascii"))
    der = public.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    digest = hashlib.md5(der, usedforsecurity=False).hexdigest()
    return ":".join(digest[i : i + 2] for i in range(0, 32, 2))


# All SDK clients come from the verified child identity writer, with no parent signer fallback.
class ChildAccessWriter:
    # Identity scope verification is repeated at every read and immediately before egress.
    def __init__(self, users, *, read_guard=None, candidate_auth_pending=False):
        self.users, self.scope = users, users.scope
        self.identity, self.client = users.identity, users.client
        self.read_guard = read_guard
        self.candidate_auth_pending = candidate_auth_pending

    # When composed by the signing worker, retry only this read under its current attempt fence.
    def _provider_read(self, method, *args, acknowledged_create=False, verify=None, **kwargs):
        # Keep SDK retries disabled so a read has only one backoff owner.
        def read():
            result = method(*args, **kwargs, retry_strategy=oci.retry.NoneRetryStrategy())
            if verify is not None:
                verify(result.data)
            return result

        options = {"candidate_auth_pending": True} if self.candidate_auth_pending else {}
        if acknowledged_create:
            options["acknowledged_create"] = True
        return (
            retry_refresh_read(read, self.read_guard, **options)
            if self.read_guard is not None
            else read()
        )

    # A bounded filtered singleton must account for its entire result, never a truncated first page.
    def _single(self, result):
        if type(result.total_results) is int and result.total_results == 0 and not result.resources:
            raise ValueError("CHILD_ADMINISTRATOR_TARGET_NOT_VISIBLE")
        if (
            type(result.total_results) is not int
            or result.total_results != 1
            or len(result.resources or []) != 1
        ):
            raise ValueError("CHILD_ADMINISTRATOR_TARGET_AMBIGUOUS")
        return result.resources[0]

    # Resolve only the built-in child group and the IDCS administrative app's exact role.
    def discover(self):
        try:
            if self.read_guard is None:
                self.users.verify_scope()
            else:
                self.users.verify_scope(read_guard=self.read_guard)
            group = self._single(
                self._provider_read(
                    self.client.list_groups,
                    filter='displayName eq "Administrators"',
                    count=2,
                    attributes="id,ocid,displayName,domainOcid,tenancyOcid,deleteInProgress",
                ).data
            )
            role = self._single(
                self._provider_read(
                    self.client.list_app_roles,
                    filter=(
                        'app.value eq "IDCSAppId" and '
                        'displayName eq "Identity Domain Administrator"'
                    ),
                    count=2,
                    attributes="id,app,displayName,adminRole,domainOcid,tenancyOcid,deleteInProgress",
                ).data
            )
            targets = ChildAdministratorTargets(
                scope=self.scope, group_id=group.id, group_ocid=group.ocid, role_id=role.id
            )
            if self.read_guard is None:
                self.verify_targets(targets)
            else:
                self.verify_targets(targets, scope_verified=True)
            return targets
        except Exception:
            raise ChildAccessBlocked("CHILD_ADMINISTRATOR_TARGET_UNVERIFIED") from None

    # Cross-check native and SCIM group bindings and the built-in role on every privileged call.
    def verify_targets(self, targets, *, scope_verified=False):
        targets = ChildAdministratorTargets.model_validate(targets)
        if targets.scope != self.scope:
            raise ValueError("CHILD_ADMINISTRATOR_SCOPE_CHANGED")
        if scope_verified:
            if self.read_guard is None:
                raise ValueError("CHILD_ADMINISTRATOR_SCOPE_CHANGED")
            self.read_guard()
        elif self.read_guard is not None:
            options = {"candidate_auth_pending": True} if self.candidate_auth_pending else {}
            self.users.verify_scope(read_guard=self.read_guard, **options)
        else:
            self.users.verify_scope()
        group = self._provider_read(
            self.client.get_group,
            targets.group_id,
            attributes="id,ocid,displayName,domainOcid,tenancyOcid,deleteInProgress",
        ).data
        native = self._provider_read(self.identity.get_group, targets.group_ocid).data
        role = self._provider_read(
            self.client.get_app_role,
            targets.role_id,
            attributes="id,app,displayName,adminRole,domainOcid,tenancyOcid,deleteInProgress",
        ).data
        if (
            group.id != targets.group_id
            or group.ocid != native.id
            or native.id != targets.group_ocid
            or native.compartment_id != self.scope.tenancy_ocid
            or native.lifecycle_state != "ACTIVE"
            or group.display_name != "Administrators"
            or group.delete_in_progress not in (None, False)
            or role.id != targets.role_id
            or role.admin_role is not True
            or role.app is None
            or role.app.value != "IDCSAppId"
            or role.display_name != "Identity Domain Administrator"
            or role.delete_in_progress not in (None, False)
            or any(
                x.tenancy_ocid != self.scope.tenancy_ocid or x.domain_ocid != self.scope.domain_ocid
                for x in (group, role)
            )
        ):
            raise ValueError("CHILD_ADMINISTRATOR_TARGET_CHANGED")

    # Verify an accepted exact membership, grant or key without mutating or adopting by name.
    def read(self, receipt, request, *, public_pem=None):
        try:
            receipt = ChildAccessReceipt.model_validate(receipt)
            self.verify_targets(receipt.targets)
            self.users.inspect(receipt.subject, request)
            if receipt.kind in {"group", "role"}:
                self._read_direct_assignment(receipt)
            else:
                if public_pem is None or public_fingerprint(public_pem) != receipt.fingerprint:
                    raise ValueError("CHILD_PUBLIC_KEY_CHANGED")
                values = self._keys(receipt.subject.user_ocid)
                matches = [x for x in values if x.fingerprint == receipt.fingerprint]
                if not matches:
                    raise ValueError("CHILD_PUBLIC_KEY_NOT_VISIBLE")
                if (
                    len(matches) != 1
                    or matches[0].user_id != receipt.subject.user_ocid
                    or matches[0].lifecycle_state != "ACTIVE"
                    or public_fingerprint(matches[0].key_value) != receipt.fingerprint
                    or canonical_public(matches[0].key_value) != canonical_public(public_pem)
                    or receipt.uploaded_at is not None
                    and getattr(matches[0], "time_created", None) != receipt.uploaded_at
                ):
                    raise ValueError("CHILD_PUBLIC_KEY_UNVERIFIED")
            return receipt
        except Exception:
            raise ChildAccessBlocked("CHILD_ACCESS_UNVERIFIED") from None

    # The caller already authenticated this exact subject with this same child signer.
    # Shared targets are verified once; membership and role grants remain separate reads.
    def read_administrator_assignments(self, subject, receipts):
        group, role = (ChildAccessReceipt.model_validate(receipt) for receipt in receipts)
        if (
            (group.kind, role.kind) != ("group", "role")
            or group.subject != subject
            or role.subject != subject
            or group.targets != role.targets
        ):
            raise ValueError("CHILD_ADMINISTRATOR_TARGET_CHANGED")
        self.verify_targets(group.targets)
        self._read_direct_assignment(group)
        self._read_direct_assignment(role)

    # The caller verified the receipt’s bound target before this independent OCI result check.
    def _read_direct_assignment(self, receipt, *, acknowledged_create=False):
        if receipt.kind == "group":
            # Retry only an exact newly acknowledged membership in its pending lifecycle.
            def verify_membership(value):
                if (
                    value.id != receipt.provider_id
                    or value.user_id != receipt.subject.user_ocid
                    or value.group_id != receipt.targets.group_ocid
                    or value.compartment_id != self.scope.tenancy_ocid
                ):
                    raise ValueError("CHILD_MEMBERSHIP_CHANGED")
                if acknowledged_create and value.lifecycle_state == "CREATING":
                    raise ValueError("OCI_OWNER_TRANSFER_GRANT_PENDING")
                if value.lifecycle_state != "ACTIVE":
                    raise ValueError("CHILD_MEMBERSHIP_CHANGED")

            self._provider_read(
                self.identity.get_user_group_membership,
                receipt.provider_id,
                acknowledged_create=acknowledged_create,
                verify=verify_membership,
            )
        else:
            self._provider_read(
                self.client.get_grant,
                receipt.provider_id,
                acknowledged_create=acknowledged_create,
                attributes="id,grantee,app,entitlement,grantMechanism,isFulfilled,domainOcid,tenancyOcid,deleteInProgress",
                verify=lambda value: self._grant(
                    value, receipt, acknowledged_create=acknowledged_create
                ),
            )

    # Bound read-only pagination explicitly; SDK convenience pagination retries outside our policy.
    def _keys(self, user_ocid, *, check_single_page=None):
        values, seen, page = [], set(), None
        for _ in range(32):
            # Retry the exact page only. A continuation page cannot establish whole-list
            # visibility, so the optional check runs only on one complete first page.
            def read_page(page=page):
                result = self.identity.list_api_keys(
                    user_ocid,
                    **({"page": page} if page else {}),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
                if (
                    check_single_page is not None
                    and page is None
                    and not result.headers.get("opc-next-page")
                ):
                    check_single_page(result.data)
                return result

            response = (
                retry_refresh_read(
                    read_page, self.read_guard, candidate_auth_pending=self.candidate_auth_pending
                )
                if self.read_guard is not None
                else read_page()
            )
            values.extend(response.data)
            page = response.headers.get("opc-next-page")
            if not page:
                return values
            if page in seen or len(values) > 2048:
                break
            seen.add(page)
        raise ValueError("CHILD_PUBLIC_KEY_INVENTORY_INCOMPLETE")

    # Match the direct user or the exact built-in group named by an inherited-role receipt.
    def _grant(self, value, receipt, *, acknowledged_create=False):
        grantee_type, grantee_id, mechanism = (
            ("Group", receipt.targets.group_id, "ADMINISTRATOR_TO_GROUP")
            if receipt.via_administrators
            else ("User", receipt.subject.scim_id, "ADMINISTRATOR_TO_USER")
        )
        if (
            value.id != receipt.provider_id
            or value.tenancy_ocid != self.scope.tenancy_ocid
            or value.domain_ocid != self.scope.domain_ocid
            or value.delete_in_progress not in (None, False)
            or value.grant_mechanism != mechanism
            or value.grantee is None
            or value.grantee.type != grantee_type
            or value.grantee.value != grantee_id
            or value.app is None
            or value.app.value != "IDCSAppId"
            or value.entitlement is None
            or value.entitlement.attribute_name != "appRoles"
            or value.entitlement.attribute_value != receipt.targets.role_id
        ):
            raise ValueError("CHILD_DOMAIN_GRANT_CHANGED")
        if acknowledged_create and value.is_fulfilled is False:
            raise ValueError("OCI_OWNER_TRANSFER_GRANT_PENDING")
        if value.is_fulfilled is not True:
            raise ValueError("CHILD_DOMAIN_GRANT_CHANGED")

    # Callers commit their durable dispatch before this callback; capture precedes any readback.
    def create(
        self, kind, subject, request, targets, *, before_send, capture_receipt, public_pem=None
    ):
        try:
            subject = ChildUserBinding.model_validate(subject)
            targets = ChildAdministratorTargets.model_validate(targets)

            # The read-only exact-target preflight may retry; the grant/upload below cannot.
            def inspect_targets():
                self.verify_targets(targets)
                self.users.inspect(subject, request)

            preflight_read(inspect_targets, before_send)
            if subject.scope != self.scope or kind not in {"group", "role", "key"}:
                raise ValueError("CHILD_ACCESS_TARGET_CHANGED")
            public_pem = canonical_public(public_pem) if kind == "key" else None
            fingerprint = public_fingerprint(public_pem) if kind == "key" else None
            if kind == "key" and subject.purpose != "automation":
                raise ValueError("AUTOMATION_KEY_ONLY")
            self.users.transport_guard(self.client if kind == "role" else self.identity)
            before_send()
        except Exception:
            raise ChildAccessBlocked("CHILD_ACCESS_PREFLIGHT_FAILED") from None
        return self._dispatch(
            kind,
            subject,
            request.operation_id,
            targets,
            capture_receipt,
            public_pem=public_pem,
            fingerprint=fingerprint,
        )

    # Transfer and recovery replacement supply exact subjects and already verified default targets.
    def grant_verified_administrator(
        self, kind, subject, operation_id, targets, *, before_send, capture_receipt
    ):
        if (
            kind not in {"group", "role"}
            or subject.purpose not in {"owner", "member", "recovery"}
            or subject.purpose == "recovery"
            and subject.user_name != "otm-recovery"
            or subject.scope != self.scope
            or targets.scope != self.scope
            or self.read_guard is None
        ):
            raise ValueError("CHILD_ACCESS_TARGET_CHANGED")
        self.users.transport_guard(self.client if kind == "role" else self.identity)
        before_send()
        return self._dispatch(kind, subject, operation_id, targets, capture_receipt)

    # After independently checked authority and a committed send fence, dispatch exactly one grant.
    def _dispatch(
        self,
        kind,
        subject,
        operation_id,
        targets,
        capture_receipt,
        *,
        public_pem=None,
        fingerprint=None,
    ):
        try:
            if kind == "group":
                value = self.identity.add_user_to_group(
                    oci.identity.models.AddUserToGroupDetails(
                        user_id=subject.user_ocid, group_id=targets.group_ocid
                    ),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
                identifier = value.id
            elif kind == "role":
                value = self.client.create_grant(
                    grant={
                        "schemas": ["urn:ietf:params:scim:schemas:oracle:idcs:Grant"],
                        "grantMechanism": "ADMINISTRATOR_TO_USER",
                        "grantee": {"type": "User", "value": subject.scim_id},
                        "app": {"value": "IDCSAppId"},
                        "entitlement": {
                            "attributeName": "appRoles",
                            "attributeValue": targets.role_id,
                        },
                    },
                    opc_retry_token=str(uuid5(operation_id, subject.purpose + ":domain-admin")),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
                identifier = value.id
            else:
                value = self.identity.upload_api_key(
                    subject.user_ocid,
                    oci.identity.models.CreateApiKeyDetails(key=public_pem),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
                identifier = value.fingerprint
            receipt = ChildAccessReceipt(
                kind=kind,
                subject=subject,
                targets=targets,
                provider_id=identifier,
                uploaded_at=getattr(value, "time_created", None) if kind == "key" else None,
                fingerprint=fingerprint,
            )
            capture_receipt(receipt)
            return receipt
        except Exception:
            raise ChildAccessBlocked("CHILD_ACCESS_OUTCOME_UNKNOWN") from None
