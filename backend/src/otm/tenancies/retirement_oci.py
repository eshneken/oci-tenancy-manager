"""Retire only approved temporary access through the existing durable child-step journal."""

from datetime import timedelta

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_retirement_oci import (
    ChildRetirementInput,
    ChildRetirementWriter,
    retirement_keys,
)
from otm.tenancies.setup_oci import RetirementReadinessExpired
from otm.tenancies.setup_oci_contracts import ChildSetupPlan


# Reauthenticate the host's bounded management proof before each effect. Retain verified key
# absence before deleting its user; acknowledge-only recovery performs reads without another send.
def retire_child_access(
    steps,
    identifier,
    users,
    handoff,
    protected,
    vault,
    baseline,
    *,
    verify_management,
    step_verified=None,
    renew_readiness=None,
):
    writer = ChildRetirementWriter(users, vault, steps.authority.clock)
    completed = {}
    keys = retirement_keys(handoff, protected)
    for index, key in enumerate(keys):
        if verify_management() is not True:
            raise ValueError("OCI_MANAGEMENT_NOT_VERIFIED")
        with steps.engine.begin() as connection:
            row = steps.authority._locked(connection, identifier)
            steps.authority._intent(connection, row, writing=False)
            original = steps._step(connection, identifier, "oci:retire:" + key)
            if original is not None:
                inputs = steps.evidence(connection, original).plan.inputs
                expected = ChildRetirementInput(
                    logical_key=key,
                    handoff=handoff,
                    protected=protected,
                    reference=steps.bootstrap_reference(connection, identifier)
                    if key == "bootstrap_secret"
                    else None,
                    deletion_at=inputs.deletion_at if key == "bootstrap_secret" else None,
                )
                if inputs != expected:
                    raise ValueError("OCI_TEMPORARY_TARGET_CHANGED")
            else:
                inputs = ChildRetirementInput(
                    logical_key=key,
                    handoff=handoff,
                    protected=protected,
                    reference=steps.bootstrap_reference(connection, identifier)
                    if key == "bootstrap_secret"
                    else None,
                    # Freeze new schedules at whole-second precision supported by OCI.
                    deletion_at=(steps.authority.clock() + timedelta(days=14)).replace(
                        microsecond=0
                    )
                    if key == "bootstrap_secret"
                    else None,
                )
        prerequisites = (
            ("oci:retire:" + keys[index - 1],)
            if index
            else tuple("oci:baseline:" + canonical_hash(k) for k in baseline)
            + ("oci:set_recovery_password", "oci:console:policy")
            + (
                ("oci:access:owner:role",)
                if any(user.purpose == "owner" for user in protected)
                else ()
            )
        )
        plan = ChildSetupPlan(
            step_key="oci:retire:" + key,
            scope=handoff.scope,
            input_hash=canonical_hash(inputs.model_dump(mode="json")),
            inputs=inputs,
            prerequisites=prerequisites,
        )

        # The kernel reauthenticates explicit cleanup consent immediately before the one send.
        def mutate(frozen, *, before_send, capture_receipt):
            return writer.retire(
                frozen, consent=True, before_send=before_send, capture_receipt=capture_receipt
            )

        # Independent readback cannot replace a missing acknowledgement or authorize another DELETE.
        def verify(receipt, frozen=inputs):
            return writer.absent(receipt, frozen)

        try:
            receipt = steps.run(identifier, plan, mutate=mutate, verify=verify)
        except RetirementReadinessExpired:
            # One fresh proof per target, outside transactions and read retries. The
            # kernel must reclaim the exact unsent plan and repeat target inspection.
            if renew_readiness is None:
                raise
            renew_readiness(identifier)
            receipt = steps.run(identifier, plan, mutate=mutate, verify=verify)
        if receipt is None:
            return None
        if step_verified is not None:
            step_verified(identifier, plan, dict(original) if original is not None else None)
        completed[key] = receipt
    return completed
