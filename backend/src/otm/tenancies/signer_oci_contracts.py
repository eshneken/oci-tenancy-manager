"""Administrator-visible digests of a read with the retained permanent child signer."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from otm.contracts import Contract
from otm.providers.onboarding_signer_oci import ChildSignerProof

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


# Store digests rather than raw candidate/approval fields, contact routes or provider responses.
class OciSignerEvidence(Contract):
    contract_version: Literal["oci-signer-1"] = "oci-signer-1"
    safe_code: Literal["OCI_AUTOMATION_VERIFIED", "OCI_AUTOMATION_UNVERIFIED"]
    operation_id: UUID
    intent_event_id: UUID
    operation_revision: int = Field(ge=1)
    approval_hash: Digest
    candidate_hash: Digest
    proof: ChildSignerProof | None = None

    # Success requires exactly the same candidate commitment as the independently returned proof.
    @model_validator(mode="after")
    def verified_candidate(self):
        if (self.safe_code == "OCI_AUTOMATION_VERIFIED") != (self.proof is not None) or (
            self.proof is not None and self.proof.candidate_hash != self.candidate_hash
        ):
            raise ValueError("OCI_SIGNER_EVIDENCE_CHANGED")
        return self
