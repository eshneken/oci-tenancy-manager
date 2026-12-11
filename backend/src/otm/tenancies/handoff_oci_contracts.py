"""Verified child handoff and explicit administrator setup approval, without credentials."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from otm.contracts import Contract
from otm.providers.onboarding_bootstrap_oci import ChildBootstrapHandoff, ChildBootstrapProof
from otm.tenancies.import_contracts import (
    ExistingAccessInventory,
    ImportAccountNames,
    ImportManifest,
)


# Only the read-only child signer inspection can publish this exact handoff result.
class OciHandoffEvidence(Contract):
    contract_version: Literal["oci-handoff-1"] = "oci-handoff-1"
    safe_code: Literal["OCI_HANDOFF_VERIFIED", "OCI_HANDOFF_BLOCKED"] = "OCI_HANDOFF_VERIFIED"
    operation_id: UUID
    handoff: ChildBootstrapHandoff
    proof: ChildBootstrapProof | None = None
    import_inventory: ExistingAccessInventory | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # Display names are separate from the reviewed identities and privilege fingerprints.
    import_account_names: ImportAccountNames = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    # Closed diagnostics for blocked reads; omission preserves historical hashes.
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
    # Actual HTTP error status, if present; no provider message or headers are retained.
    http_status: int | None = Field(
        default=None, ge=400, le=599, exclude_if=lambda value: value is None
    )

    # Human-supplied accounts and requested child must equal the independently observed bindings.
    @model_validator(mode="after")
    def exact_handoff(self):
        if self.import_account_names and (
            self.import_inventory is None
            or not self.import_account_names.keys()
            <= {user.user_ocid for user in self.import_inventory.users}
        ):
            raise ValueError("OCI_HANDOFF_EVIDENCE_CHANGED")
        if (self.safe_code == "OCI_HANDOFF_VERIFIED") != (self.proof is not None):
            raise ValueError("OCI_HANDOFF_EVIDENCE_CHANGED")
        if self.proof is None:
            if self.import_inventory is not None:
                raise ValueError("OCI_HANDOFF_EVIDENCE_CHANGED")
            return self
        if self.read_failure is not None or self.http_status is not None:
            raise ValueError("OCI_HANDOFF_EVIDENCE_CHANGED")
        if (
            self.operation_id != self.proof.child.request_key
            or self.handoff.tenancy_ocid != self.proof.scope.tenancy_ocid
            or self.handoff.bootstrap_user_ocid != self.proof.bootstrap_user_ocid
            or self.handoff.activation_user_ocid != self.proof.activation_user_ocid
            or self.import_inventory is not None
            and (
                self.import_inventory.tenancy_ocid != self.proof.scope.tenancy_ocid
                or self.import_inventory.domain_ocid != self.proof.scope.domain_ocid
                or not self.import_inventory.complete
            )
        ):
            raise ValueError("OCI_HANDOFF_EVIDENCE_CHANGED")
        return self


# Setup consent binds one observed child and pinned recipe; later handoff or policy changes need
# review.
class OciSetupApproval(Contract):
    contract_version: Literal["oci-approval-1"] = "oci-approval-1"
    graph_version: Literal["oci-child-1"] = "oci-child-1"
    safe_code: Literal["OCI_SETUP_APPROVED"] = "OCI_SETUP_APPROVED"
    operation_id: UUID
    intent_event_id: UUID
    baseline_id: UUID
    handoff_event_id: UUID
    handoff_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    recovery_policy_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    client_request_key: UUID
    request_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    # Bind consent to the authority at the reviewed operation revision across later takeovers.
    operation_revision: int | None = Field(default=None, ge=1, exclude_if=lambda v: v is None)
    # Shared account mappings are frozen from the exact verified handoff inventory.
    import_manifest: ImportManifest | None = Field(default=None, exclude_if=lambda v: v is None)
    # Only an explicit retirement confirmation grants conditional final cleanup consent.
    # Legacy setup-only approvals retain False without changing their historical wire bytes.
    cleanup_confirmed: bool = Field(default=False, exclude_if=lambda value: value is False)
