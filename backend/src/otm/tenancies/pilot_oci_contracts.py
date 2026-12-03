"""Nonsecret recovery-pilot observations and exact replacement custody for one OCI child."""

from typing import Annotated, Literal
from uuid import UUID, uuid5

from pydantic import Field, model_validator

from otm.contracts import Contract, UtcInstant
from otm.providers.onboarding_console_oci import KEYS, ChildConsoleApplied, ChildConsoleObject
from otm.providers.onboarding_identity_oci import ChildUserBinding, ChildUserRequest
from otm.providers.required_user_contracts import UserOcid
from otm.secrets.vault_writer_oci import SecretReference

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


# Each observation records an operator report, never an inferred provider or browser success.
class OciPilotObservation(Contract):
    observed_at: UtcInstant
    outcome: Literal["allowed_recovery_login", "network_policy_denial", "non_recovery_mfa"]


# The original exposure clock and immutable V1/Console preview cannot be renewed by a retry.
class OciPilotStarted(Contract):
    contract_version: Literal["oci-pilot-start-1"] = "oci-pilot-start-1"
    safe_code: Literal["OCI_RECOVERY_PILOT_STARTED"] = "OCI_RECOVERY_PILOT_STARTED"
    operation_id: UUID
    intent_event_id: UUID
    preview_hash: Digest
    recovery: ChildUserBinding
    reference: SecretReference
    policy_fingerprint: Digest
    console: ChildConsoleApplied
    console_objects: tuple[ChildConsoleObject, ...]
    started_at: UtcInstant
    remediation_due_at: UtcInstant
    client_request_key: UUID
    request_hash: Digest

    # Direct V1 access is an owned four-hour obligation even if the operator abandons the pilot.
    @model_validator(mode="after")
    def bounded_exposure(self):
        from datetime import timedelta

        if (
            self.recovery.purpose != "recovery"
            or self.reference.binding.purpose != "recovery-password"
            or self.reference.binding.credential_id
            != uuid5(self.operation_id, "recovery-credential")
            or self.remediation_due_at != self.started_at + timedelta(hours=4)
            or self.console.scope != self.recovery.scope
            or {obj.logical_key for obj in self.console_objects} != set(KEYS)
            or len(self.console_objects) != len(KEYS)
            or any(obj.scope != self.recovery.scope for obj in self.console_objects)
        ):
            raise ValueError("OCI_RECOVERY_PILOT_SCOPE_CHANGED")
        objects = {obj.logical_key: obj for obj in self.console_objects}
        if tuple((rule.value, rule.sequence) for rule in self.console.rules[:2]) != (
            (objects["allow"].resource_id, 1),
            (objects["deny"].resource_id, 2),
        ):
            raise ValueError("OCI_RECOVERY_PILOT_POLICY_CHANGED")
        return self


# Completion acknowledges the exact tested policy and closed session before replacement/retirement.
class OciPilotApproval(Contract):
    contract_version: Literal["oci-pilot-approval-1"] = "oci-pilot-approval-1"
    safe_code: Literal["OCI_RECOVERY_PILOT_REPORTED"] = "OCI_RECOVERY_PILOT_REPORTED"
    operation_id: UUID
    intent_event_id: UUID
    started_event_id: UUID
    preview_hash: Digest
    allowed: OciPilotObservation
    denied: OciPilotObservation
    mfa: OciPilotObservation
    non_recovery_user_ocid: UserOcid
    session_closed: Literal[True]
    cleanup_confirmed: Literal[True]
    client_request_key: UUID
    request_hash: Digest

    # Require the explicit reported outcome type for each test; this does not prove the report true.
    @model_validator(mode="after")
    def exact_observations(self):
        if (self.allowed.outcome, self.denied.outcome, self.mfa.outcome) != (
            "allowed_recovery_login",
            "network_policy_denial",
            "non_recovery_mfa",
        ):
            raise ValueError("OCI_RECOVERY_PILOT_OBSERVATIONS_REQUIRED")
        return self

    # The controller must supply authenticated current receipts and the exact immutable start row.
    # A late report never renews V1 exposure or authorizes cleanup; owned remediation stays due.
    def require_context(
        self,
        start,
        *,
        started_event_id,
        console,
        console_objects,
        policy_fingerprint,
        non_recovery,
        at,
    ):
        start = OciPilotStarted.model_validate(start)
        console = ChildConsoleApplied.model_validate(console)
        non_recovery = ChildUserBinding.model_validate(non_recovery)
        # A policy revision alone cannot detect in-place changes to its referenced rule graph.
        current_objects = tuple(ChildConsoleObject.model_validate(obj) for obj in console_objects)
        if (
            self.started_event_id != started_event_id
            or self.operation_id != start.operation_id
            or self.intent_event_id != start.intent_event_id
            or self.preview_hash != start.preview_hash
            or console != start.console
            or current_objects != start.console_objects
            or policy_fingerprint != start.policy_fingerprint
            or non_recovery.scope != start.recovery.scope
            or non_recovery.user_ocid != self.non_recovery_user_ocid
            or non_recovery.user_ocid == start.recovery.user_ocid
            or non_recovery.scim_id == start.recovery.scim_id
            or non_recovery.purpose != "owner"
            or not start.started_at <= at < start.remediation_due_at
            or any(
                not start.started_at <= observation.observed_at <= at
                for observation in (self.allowed, self.denied, self.mfa)
            )
        ):
            raise ValueError("OCI_RECOVERY_PILOT_CONTEXT_CHANGED")
        return self


# Persist the new material commitment before Vault egress; no password bytes enter this plan.
class ChildRecoveryReplacementInput(Contract):
    kind: Literal["recovery_replacement"] = "recovery_replacement"
    action: Literal["stage", "promote"]
    request: ChildUserRequest
    subject: ChildUserBinding
    previous: SecretReference
    material_digest: Digest
    candidate: SecretReference | None = None

    # Both versions belong to the original recovery identity, workspace and one stable secret.
    @model_validator(mode="after")
    def exact_recovery(self):
        if (
            self.request.purpose != "recovery"
            or self.subject.purpose != "recovery"
            or self.subject.user_name != self.request.user_name
            or self.subject.external_id != self.request.marker
            or self.previous.binding.purpose != "recovery-password"
            or self.previous.binding.workspace_id != self.request.workspace_id
            or self.previous.binding.credential_id
            != uuid5(self.request.operation_id, "recovery-credential")
            or (self.action == "promote") != (self.candidate is not None)
            or self.candidate is not None
            and (
                self.candidate.binding != self.previous.binding
                or self.candidate.secret_ocid != self.previous.secret_ocid
                or self.candidate.version_number <= self.previous.version_number
            )
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_SCOPE_CHANGED")
        return self


# Acceptance of a staged version and positive CURRENT readback remain separate durable outcomes.
class ChildRecoveryReplacementReceipt(Contract):
    action: Literal["staged", "current"]
    subject: ChildUserBinding
    previous: SecretReference
    candidate: SecretReference
    material_digest: Digest

    # A receipt cannot change accounts, switch a secret, or publish an older/equal version.
    @model_validator(mode="after")
    def exact_versions(self):
        if (
            self.subject.purpose != "recovery"
            or self.previous.binding.purpose != "recovery-password"
            or self.candidate.binding != self.previous.binding
            or self.candidate.secret_ocid != self.previous.secret_ocid
            or self.candidate.version_number <= self.previous.version_number
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_SCOPE_CHANGED")
        return self
