"""Nonsecret durable OCI creation attempt and outcome evidence."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from otm.contracts import Contract, UtcInstant
from otm.providers.creation_contracts import (
    ChildCreationRequest,
    ChildCreationSubmission,
    CreatedChildBinding,
)
from otm.secrets.vault_writer_oci import SecretReference


# Rejected creates retain one exact bounded cleanup obligation in their existing creation proof.
class RejectedBootstrapRetirement(Contract):
    reference: SecretReference
    # Frozen UTC deletion time, eight days after rejection; no secret is purged immediately.
    deletion_at: UtcInstant
    # Frozen ten-minute UTC processing deadline bounds automatic scheduling/readback work.
    deadline: UtcInstant
    phase: Literal["pending", "dispatched", "acknowledged", "verified", "needs_review"]


# Evidence records a dispatch/result relation and contains no credential or raw provider payload.
class OciCreationEvidence(Contract):
    contract_version: Literal["oci-creation-1"] = "oci-creation-1"
    safe_code: Literal[
        "OCI_CREATE_DISPATCHED",
        "OCI_CREATE_ACCEPTED",
        "OCI_CREATE_UNCERTAIN",
        "OCI_CREATE_NOT_SENT",
        "OCI_CREATE_NAME_TAKEN",
        "OCI_CREATE_VERIFIED",
    ]
    request_key: UUID
    attempt_id: UUID
    submission: ChildCreationSubmission | None = None
    child: CreatedChildBinding | None = Field(default=None, exclude_if=lambda value: value is None)
    # Distinguish inventory refusal from server rejection without changing historical bytes.
    rejection_not_sent: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    # Omitted for historical outcomes; a name rejection alone never authorizes a foreign secret.
    retirement: RejectedBootstrapRetirement | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # An accepted response belongs to this exact request; other outcomes cannot carry a receipt.
    @model_validator(mode="after")
    def response_binding(self):
        if self.retirement is not None and (
            self.safe_code != "OCI_CREATE_NAME_TAKEN"
            or self.retirement.reference.binding.purpose != "bootstrap-key"
        ):
            raise ValueError("OCI_CREATION_RESULT_CHANGED")
        if (self.safe_code == "OCI_CREATE_NAME_TAKEN") != (self.rejection_not_sent is not None):
            raise ValueError("OCI_CREATION_RESULT_CHANGED")
        if (self.safe_code in {"OCI_CREATE_ACCEPTED", "OCI_CREATE_VERIFIED"}) != (
            self.submission is not None
        ) or (self.submission is not None and self.submission.request_key != self.request_key):
            raise ValueError("OCI_CREATION_RESULT_CHANGED")
        if (self.safe_code == "OCI_CREATE_VERIFIED") != (self.child is not None) or (
            self.child is not None
            and (
                self.child.request_key != self.request_key
                or self.child.work_request_id != self.submission.work_request_id
            )
        ):
            raise ValueError("OCI_CREATION_RESULT_CHANGED")
        return self


# Transient claim carries immutable dispatch input; the database retains only references/evidence.
@dataclass(frozen=True)
class CreationClaim:
    operation_id: UUID
    intent_revision: int
    intent_event_id: UUID
    attempt_id: UUID
    request: ChildCreationRequest
    operation_revision: int
