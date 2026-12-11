"""Nonsecret worker qualification and completion facts for exact OCI child finalization."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from otm.contracts import Contract, UtcInstant


# Readiness is brief evidence bound to current database authority, never a permanent bypass.
class OciFinalizationEvidence(Contract):
    contract_version: Literal["oci-finalization-1"] = "oci-finalization-1"
    safe_code: Literal["OCI_FINALIZATION_READY", "OCI_FINALIZATION_BLOCKED", "OCI_SETUP_COMPLETED"]
    operation_id: UUID
    intent_event_id: UUID
    tenancy_id: UUID
    operation_revision: int = Field(ge=1)
    checked_at: UtcInstant
    registration_event_id: UUID | None = None
    signing_key_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    consent_event_id: UUID | None = None
    retirement_checks: tuple[
        Literal["bootstrap_key", "bootstrap_user", "activation_user", "bootstrap_secret"], ...
    ] = ()
    retirement_event_ids: tuple[UUID, ...] = ()
    # Baseline qualification is once per uninterrupted run; access refresh keeps its original
    # observation time and source event rather than claiming a new read of quotas/budget/tags.
    baseline_checked_at: UtcInstant | None = Field(default=None, exclude_if=lambda v: v is None)
    baseline_event_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)

    # Completion requires individually verified cleanup events in the exact authorized order.
    @model_validator(mode="after")
    def qualified_state(self):
        complete = self.safe_code == "OCI_SETUP_COMPLETED"
        if (
            self.baseline_checked_at is not None
            and self.baseline_checked_at > self.checked_at
            or self.baseline_event_id is not None
            and self.baseline_checked_at is None
            or self.safe_code != "OCI_FINALIZATION_BLOCKED"
            and (
                self.registration_event_id is None
                or self.signing_key_hash is None
                or self.consent_event_id is None
            )
            or complete
            and (
                len(self.retirement_event_ids) != len(self.retirement_checks)
                or len(set(self.retirement_event_ids)) != len(self.retirement_checks)
                or self.retirement_checks
                not in (
                    ("bootstrap_key", "bootstrap_user", "activation_user", "bootstrap_secret"),
                    ("bootstrap_key", "bootstrap_user", "bootstrap_secret"),
                )
            )
            or not complete
            and self.retirement_event_ids
        ):
            raise ValueError("OCI_FINALIZATION_EVIDENCE_CHANGED")
        return self
