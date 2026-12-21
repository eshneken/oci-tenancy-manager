"""Closed nonsecret receipts for individually fenced OCI child setup mutations."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from otm.contracts import Contract
from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_access_oci import ChildAccessReceipt
from otm.providers.onboarding_baseline_oci import BaselineObjectBinding
from otm.providers.onboarding_console_oci import ChildConsoleApplied, ChildConsoleObject
from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
from otm.providers.onboarding_password_oci import (
    ChildRecoveryPasswordInstalled,
    ChildRecoveryPasswordProof,
)
from otm.providers.onboarding_retirement_oci import ChildRetirementInput, ChildRetirementReceipt
from otm.tenancies.setup_oci_inputs import (
    ChildAccessInput,
    ChildBaselineInput,
    ChildConsoleInput,
    ChildPasswordCheckInput,
    ChildUserInput,
)

SetupReceipt = (
    ChildUserBinding
    | BaselineObjectBinding
    | ChildAccessReceipt
    | ChildConsoleObject
    | ChildConsoleApplied
    | ChildRecoveryPasswordProof
    | ChildRecoveryPasswordInstalled
    | ChildRetirementReceipt
)
StepKey = Annotated[
    str,
    Field(
        pattern=r"^oci:(?:user:(?:automation|recovery|owner)|access:(?:automation|recovery|owner):(?:group|role|key)|baseline:[a-f0-9]{64}|verify_recovery|set_recovery_password|retire:(?:bootstrap_key|bootstrap_user|activation_user|bootstrap_secret)|console:(?:group|group_ownership|perimeter|subject|network|allow_conditions|deny_conditions|allow|deny|policy))$"
    ),
]


# Freeze exact child scope and caller input bytes before requests; never persist secret payloads.
class ChildSetupPlan(Contract):
    step_key: StepKey
    scope: ChildIdentityScope
    input_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    inputs: (
        ChildUserInput
        | ChildAccessInput
        | ChildBaselineInput
        | ChildConsoleInput
        | ChildPasswordCheckInput
        | ChildRetirementInput
    )
    prerequisites: tuple[StepKey, ...] = ()
    baseline_id: UUID | None = None

    # A cycle or duplicate prerequisite cannot authorize out-of-order setup.
    @model_validator(mode="after")
    def ordered(self):
        if canonical_hash(self.inputs.model_dump(mode="json")) != self.input_hash:
            raise ValueError("OCI_SETUP_INPUT_HASH_CHANGED")
        if self.step_key in self.prerequisites or len(set(self.prerequisites)) != len(
            self.prerequisites
        ):
            raise ValueError("OCI_SETUP_PREREQUISITE_CHANGED")
        if self.step_key.startswith("oci:baseline:") != (self.baseline_id is not None):
            raise ValueError("OCI_SETUP_BASELINE_REQUIRED")
        value = self.inputs
        if isinstance(value, ChildUserInput):
            valid = self.step_key == "oci:user:" + value.request.purpose
        elif isinstance(value, ChildAccessInput):
            valid = (
                self.step_key == f"oci:access:{value.subject.purpose}:{value.access_kind}"
                and value.subject.scope == self.scope
                and value.targets.scope == self.scope
            )
        elif isinstance(value, ChildPasswordCheckInput):
            key = (
                "oci:set_recovery_password"
                if value.kind == "password_install"
                else "oci:verify_recovery"
            )
            valid = self.step_key == key and value.subject.scope == self.scope
        elif isinstance(value, ChildConsoleInput):
            valid = (
                self.step_key == "oci:console:" + value.logical_key
                and value.recovery.scope == self.scope
                and value.recovery.purpose == "recovery"
                and value.snapshot.scope == self.scope
            )
        elif isinstance(value, ChildRetirementInput):
            valid = (
                self.step_key == "oci:retire:" + value.logical_key
                and value.handoff.scope == self.scope
            )
        else:
            valid = (
                self.step_key == "oci:baseline:" + canonical_hash(value.logical_key)
                and value.baseline.id == self.baseline_id
                and value.scope.tenancy_ocid == self.scope.tenancy_ocid
                and value.scope.parent_tenancy_ocid == self.scope.parent_tenancy_ocid
            )
        if not valid:
            raise ValueError("OCI_SETUP_INPUT_TARGET_CHANGED")
        return self


# A receipt means accepted, not verified; uncertainty never permits another create attempt.
class ChildSetupEvidence(Contract):
    contract_version: Literal["oci-setup-1"] = "oci-setup-1"
    safe_code: Literal[
        "OCI_SETUP_DISPATCHED",
        "OCI_SETUP_RECEIPTED",
        "OCI_SETUP_VERIFIED",
        "OCI_SETUP_NOT_SENT",
        "OCI_SETUP_UNCERTAIN",
        "OCI_SETUP_NOT_REQUIRED",
    ]
    operation_id: UUID
    attempt_id: UUID
    operation_revision: int = Field(ge=1)
    plan: ChildSetupPlan
    receipt: SetupReceipt | None = None
    # Sanitized HTTP failure facts aid investigation without storing provider messages or headers.
    # Omission preserves historical audit bytes; status never authorizes replay by itself.
    http_status: int | None = Field(default=None, ge=400, le=599, exclude_if=lambda v: v is None)
    request_id_digest: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )

    # Resource kinds and exact scopes must match the immutable planned command family.
    @model_validator(mode="after")
    def bound_receipt(self):
        if (self.safe_code in {"OCI_SETUP_RECEIPTED", "OCI_SETUP_VERIFIED"}) != (
            self.receipt is not None
        ):
            raise ValueError("OCI_SETUP_RECEIPT_CHANGED")
        if (
            self.safe_code == "OCI_SETUP_NOT_REQUIRED"
            and self.plan.step_key != "oci:verify_recovery"
        ):
            raise ValueError("OCI_SETUP_REQUIREMENT_CHANGED")
        value = self.receipt
        if value is None:
            return self
        key = self.plan.step_key
        if key.startswith("oci:user:"):
            valid = (
                isinstance(value, ChildUserBinding)
                and value.scope == self.plan.scope
                and key == "oci:user:" + value.purpose
            )
        elif key.startswith("oci:access:"):
            valid = (
                isinstance(value, ChildAccessReceipt)
                and value.subject.scope == self.plan.scope
                and key == f"oci:access:{value.subject.purpose}:{value.kind}"
            )
        elif key in {"oci:verify_recovery", "oci:set_recovery_password"}:
            expected = (
                ChildRecoveryPasswordInstalled
                if key == "oci:set_recovery_password"
                else ChildRecoveryPasswordProof
            )
            valid = isinstance(value, expected) and value.subject.scope == self.plan.scope
        elif key.startswith("oci:console:"):
            valid = (
                isinstance(value, (ChildConsoleObject, ChildConsoleApplied))
                and value.scope == self.plan.scope
            )
        elif key.startswith("oci:retire:"):
            valid = (
                isinstance(value, ChildRetirementReceipt)
                and value.scope == self.plan.scope
                and key == "oci:retire:" + value.logical_key
            )
        else:
            valid = (
                isinstance(value, BaselineObjectBinding)
                and value.tenancy_ocid == self.plan.scope.tenancy_ocid
                and value.baseline_id == self.plan.baseline_id
            )
        inputs = self.plan.inputs
        if isinstance(inputs, ChildUserInput):
            valid = (
                valid
                and isinstance(value, ChildUserBinding)
                and (
                    value.user_name == inputs.request.user_name
                    and (
                        value == inputs.activation
                        if inputs.activation is not None
                        else not value.adopted and value.external_id == inputs.request.marker
                    )
                )
            )
        elif isinstance(inputs, ChildAccessInput):
            valid = (
                valid
                and isinstance(value, ChildAccessReceipt)
                and (
                    value.subject == inputs.subject
                    and value.targets == inputs.targets
                    and value.kind == inputs.access_kind
                )
            )
        elif isinstance(inputs, ChildPasswordCheckInput):
            valid = (
                valid
                and isinstance(
                    value,
                    ChildRecoveryPasswordInstalled
                    if inputs.kind == "password_install"
                    else ChildRecoveryPasswordProof,
                )
                and value.subject == inputs.subject
                and value.reference == inputs.user.credential
                and value.material_digest == inputs.user.material_digest
            )
        elif isinstance(inputs, ChildConsoleInput):
            if inputs.logical_key == "policy":
                from otm.providers.onboarding_console_oci import ConsoleRuleReference

                expected = tuple(
                    ConsoleRuleReference(value=r.resource_id, sequence=i + 1)
                    for i, r in enumerate(inputs.prior[-2:])
                ) + tuple(
                    ConsoleRuleReference(value=r.value, sequence=i + 3)
                    for i, r in enumerate(inputs.snapshot.rules)
                )
                valid = valid and isinstance(value, ChildConsoleApplied) and value.rules == expected
            else:
                valid = (
                    valid
                    and isinstance(value, ChildConsoleObject)
                    and value.logical_key == inputs.logical_key
                    and value.payload_hash == inputs.payload_hash
                )
        elif isinstance(inputs, ChildRetirementInput):
            from otm.providers.onboarding_access_oci import public_fingerprint

            h, kind = inputs.handoff, inputs.logical_key
            target = (
                inputs.reference.secret_ocid
                if kind == "bootstrap_secret"
                else h.bootstrap_user_ocid + "/" + public_fingerprint(h.public_key)
                if kind == "bootstrap_key"
                else h.bootstrap_scim_id
                if kind == "bootstrap_user"
                else h.activation_scim_id
            )
            valid = (
                valid
                and isinstance(value, ChildRetirementReceipt)
                and value.resource_id == target
                and value.deletion_at == inputs.deletion_at
            )
        else:
            from otm.providers.onboarding_baseline_oci import ChildBaselineWriter

            writer = ChildBaselineWriter(inputs.scope, inputs.baseline, None, None, None, None)
            valid = (
                valid
                and isinstance(value, BaselineObjectBinding)
                and (
                    value.logical_key == inputs.logical_key
                    and key == "oci:baseline:" + canonical_hash(inputs.logical_key)
                    and value.payload_hash == canonical_hash(writer.desired(inputs.logical_key))
                    and value.parent_ocid == (inputs.parent.object_ocid if inputs.parent else None)
                )
            )
        if not valid:
            raise ValueError("OCI_SETUP_RECEIPT_CHANGED")
        return self
