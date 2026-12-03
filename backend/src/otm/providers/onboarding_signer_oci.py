"""Independent child API-key authentication before permanent setup replaces bootstrap authority."""

import hashlib
import hmac
from typing import Annotated
from uuid import uuid5

import oci
from cryptography.hazmat.primitives import serialization
from pydantic import Field, model_validator

from otm.contracts import Contract, UtcInstant
from otm.operations.contracts import canonical_hash
from otm.providers.automation_keys import MAXIMUM_AGE
from otm.providers.creation_contracts import CreatedChildBinding
from otm.providers.onboarding_access_oci import (
    ChildAccessReceipt,
    ChildAccessWriter,
    canonical_public,
    public_fingerprint,
)
from otm.providers.onboarding_bootstrap_oci import complete_native
from otm.providers.onboarding_identity_oci import (
    ChildIdentityWriter,
    ChildUserBinding,
    ChildUserRequest,
    configured_child_identity_writer,
)
from otm.secrets.vault_writer_oci import SecretReference


# Structural consistency only: the caller authenticates receipts and exact Vault preparation.
# Private bytes are resolved only after this operation-derived public selection is checked.
class ChildSignerCandidate(Contract):
    child: CreatedChildBinding
    subject: ChildUserBinding
    request: ChildUserRequest
    credential: SecretReference
    material_digest: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    material_created_at: UtcInstant | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    public_key: Annotated[str, Field(max_length=4096)]
    group: ChildAccessReceipt
    role: ChildAccessReceipt
    key: ChildAccessReceipt

    # One operation, exact child user, public key and Vault purpose must identify the same signer.
    @model_validator(mode="after")
    def exact_signer(self):
        if (
            self.subject.purpose != "automation"
            or self.request.purpose != "automation"
            or self.subject.scope.tenancy_ocid != self.child.tenancy_ocid
            or self.subject.scope.parent_tenancy_ocid != self.child.parent_tenancy_ocid
            or self.request.operation_id != self.child.request_key
            or self.subject.user_name != self.request.user_name
            or self.subject.external_id != self.request.marker
            or self.credential.binding.purpose != "automation-key"
            or self.credential.binding.workspace_id != self.request.workspace_id
            or self.credential.binding.credential_id
            != uuid5(self.request.operation_id, "automation-credential")
            or any(
                r.subject != self.subject or r.targets != self.group.targets
                for r in (self.group, self.role, self.key)
            )
            or (self.group.kind, self.role.kind, self.key.kind) != ("group", "role", "key")
            or public_fingerprint(canonical_public(self.public_key)) != self.key.fingerprint
        ):
            raise ValueError("CHILD_SIGNER_BINDING_CHANGED")
        return self


# Successful SDK authentication and exact assignment reads are distinct from key-upload acceptance.
class ChildSignerProof(Contract):
    candidate_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    checked_at: UtcInstant


# Neither a private key nor provider exception text may reach operation diagnostics.
class ChildSignerBlocked(RuntimeError):
    pass


# The original generation and native upload clocks bound lifetime, including across a human pause.
def require_key_lifetime(candidate, now):
    created, uploaded = candidate.material_created_at, candidate.key.uploaded_at
    if (
        created is None
        or uploaded is None
        or created > now
        or uploaded > now
        or now >= min(created, uploaded) + MAXIMUM_AGE
    ):
        raise ChildSignerBlocked("CHILD_AUTOMATION_KEY_EXPIRED_OR_UNQUALIFIED")


# Returned write-capable clients must retain the exact permanent API signer, never bootstrap access.
def require_permanent_writer(candidate, users):
    expected = "/".join(
        (
            candidate.subject.scope.tenancy_ocid,
            candidate.subject.user_ocid,
            candidate.key.fingerprint,
        )
    )
    if not isinstance(users, ChildIdentityWriter) or users.scope != candidate.subject.scope:
        raise ChildSignerBlocked("CHILD_AUTOMATION_CLIENT_CHANGED")
    native = users.identity.base_client.signer
    domain = users.client.base_client.signer
    if (
        not isinstance(native, oci.signer.Signer)
        or domain is not native
        or native.api_key != expected
    ):
        raise ChildSignerBlocked("CHILD_AUTOMATION_CLIENT_CHANGED")
    return users


# Use only the permanent Vault key to prove child, home, grants and key inventory. Return the
# timestamped readback and in-memory writer without parent, bootstrap or recovery fallback.
def inspect_automation_signer(candidate, vault, mail_policy, discovery, clock):
    try:
        candidate = ChildSignerCandidate.model_validate(candidate)
        require_key_lifetime(candidate, clock())
        child, subject = candidate.child, candidate.subject
        current = discovery.discover()
        matches = [t for t in current.tenancies if t.tenancy_ocid == child.tenancy_ocid]
        if (
            current.parent_tenancy_ocid != child.parent_tenancy_ocid
            or current.organization_id != child.organization_id
            or len(matches) != 1
            or matches[0].lifecycle_state != "ACTIVE"
            or matches[0].name != child.observed_name
        ):
            raise ValueError("CHILD_PARENT_CHANGED")
        private = vault.material(candidate.credential)
        raw = private.get_secret_value()
        if not hmac.compare_digest(
            hashlib.sha256(raw.encode()).hexdigest(), candidate.material_digest
        ):
            raise ValueError("CHILD_AUTOMATION_MATERIAL_CHANGED")
        public = (
            serialization.load_pem_private_key(raw.encode(), password=None)
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("ascii")
        )
        if canonical_public(public) != canonical_public(candidate.public_key):
            raise ValueError("CHILD_AUTOMATION_MATERIAL_CHANGED")
        config = dict(
            tenancy=child.tenancy_ocid,
            user=subject.user_ocid,
            region=child.requested_home_region,
            fingerprint=candidate.key.fingerprint,
            key_content=raw,
        )
        signer = oci.signer.Signer(
            child.tenancy_ocid,
            subject.user_ocid,
            candidate.key.fingerprint,
            None,
            private_key_content=raw,
        )
        users = configured_child_identity_writer(
            subject.scope, signer, child.requested_home_region, mail_policy, client_config=config
        )
        require_permanent_writer(candidate, users)
        tenancy = users.identity.get_tenancy(
            child.tenancy_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
        ).data
        regions = complete_native(users.identity.list_region_subscriptions, child.tenancy_ocid)
        homes = [r for r in regions if r.is_home_region is True and r.status == "READY"]
        if (
            tenancy.id != child.tenancy_ocid
            or tenancy.name != child.observed_name
            or len(homes) != 1
            or homes[0].region_name != child.requested_home_region
            or tenancy.home_region_key != homes[0].region_key
        ):
            raise ValueError("CHILD_AUTOMATION_HOME_CHANGED")
        access = ChildAccessWriter(users)
        for receipt in (candidate.group, candidate.role, candidate.key):
            access.read(
                receipt,
                candidate.request,
                public_pem=candidate.public_key if receipt.kind == "key" else None,
            )
        keys = access._keys(subject.user_ocid)
        if len(keys) != 1 or keys[0].fingerprint != candidate.key.fingerprint:
            raise ValueError("CHILD_AUTOMATION_KEY_INVENTORY_CHANGED")
        return ChildSignerProof(
            candidate_hash=canonical_hash(candidate.model_dump(mode="json")), checked_at=clock()
        ), users
    except Exception:
        raise ChildSignerBlocked("CHILD_AUTOMATION_UNVERIFIED") from None
