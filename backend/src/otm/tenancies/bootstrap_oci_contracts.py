"""Nonsecret immutable evidence for OCI bootstrap Vault preparation."""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field, model_validator

from otm.contracts import Contract, UtcInstant
from otm.providers.bootstrap_keys_local import PublicBootstrapKey
from otm.secrets.vault_writer_oci import SecretBinding, SecretReference, VaultWriteScope


# This metadata binds exact custody and public material, never a private key or a CURRENT alias.
class BootstrapPreparation(Contract):
    operation_id: UUID
    scope: VaultWriteScope
    binding: SecretBinding
    request_key: UUID
    public_key: PublicBootstrapKey | None
    material_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    material_created_at: UtcInstant | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # An operation cannot prepare another workspace's credential or adopt arbitrary request tokens.
    @model_validator(mode="after")
    def bound_operation(self):
        prefix = {
            "bootstrap-key": "bootstrap",
            "automation-key": "automation",
            "recovery-password": "recovery",
        }[self.binding.purpose]
        if (
            (self.public_key is None) != (self.binding.purpose == "recovery-password")
            or self.public_key is not None
            and (
                self.public_key.operation_id != self.operation_id
                or self.public_key.workspace != self.binding.workspace_id
            )
            or self.binding.credential_id != uuid5(self.operation_id, prefix + "-credential")
            or self.request_key != uuid5(self.operation_id, prefix + "-secret")
        ):
            raise ValueError("BOOTSTRAP_CUSTODY_BINDING_CHANGED")
        return self


# Each immutable event authenticates one exact dispatch and its independently reconciled result.
class BootstrapPreparationEvidence(Contract):
    contract_version: Literal["oci-bootstrap-1"] = "oci-bootstrap-1"
    safe_code: Literal[
        "OCI_BOOTSTRAP_DISPATCHED",
        "OCI_BOOTSTRAP_READBACK_PENDING",
        "OCI_BOOTSTRAP_VERIFIED",
        "OCI_BOOTSTRAP_NOT_SENT",
    ]
    attempt_id: UUID
    operation_revision: int = Field(ge=1)
    preparation: BootstrapPreparation
    reference: SecretReference | None = None
    # Failed reconciliation keeps only a closed category; omission preserves historical hashes.
    read_failure: (
        Literal[
            "network",
            "http",
            "membership_pending",
            "domain_role_pending",
            "key_pending",
            "object_pending",
            "user_pending",
            "binding_mismatch",
            "verification_failed",
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    # Optional bounded error status excludes provider messages, response headers and addresses.
    http_status: int | None = Field(
        default=None, ge=400, le=599, exclude_if=lambda value: value is None
    )

    # A verified event must carry only the exact immutable version under its original binding.
    @model_validator(mode="after")
    def verified_reference(self):
        if (self.safe_code == "OCI_BOOTSTRAP_VERIFIED") != (self.reference is not None) or (
            self.reference is not None and self.reference.binding != self.preparation.binding
        ):
            raise ValueError("BOOTSTRAP_REFERENCE_CHANGED")
        if self.reference is not None and (
            self.read_failure is not None or self.http_status is not None
        ):
            raise ValueError("BOOTSTRAP_REFERENCE_CHANGED")
        return self
