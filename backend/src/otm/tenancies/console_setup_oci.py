"""Ordered recovery Console setup through the existing durable mutation kernel."""

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_console_oci import ChildConsoleWriter
from otm.tenancies.setup_oci_contracts import ChildSetupPlan
from otm.tenancies.setup_oci_inputs import ChildConsoleInput


# Replays recover the original policy snapshot; they never treat the patched graph as a new default.
def console_snapshot(steps, identifier, writer):
    with steps.engine.begin() as connection:
        row = steps.authority._locked(connection, identifier)
        step = steps._step(connection, identifier, "oci:console:group")
        if step is not None:
            proof = steps.evidence(connection, step)
            steps.authorize(connection, row, proof.plan, writing=False)
            return proof.plan.inputs.snapshot
    return steps.observe_read(identifier, writer.policy)


# Every object is independently receipted before dependencies, with no CIDRs in persisted inputs.
def apply_child_console(
    steps,
    identifier,
    users,
    recovery,
    desired,
    *,
    administrator_targets=None,
    environment="development",
    temporary_owner=None,
):
    with steps.engine.begin() as connection:
        original = steps._step(connection, identifier, "oci:console:group")
        ownerless = (
            steps.evidence(connection, original).plan.inputs.ownerless
            if original
            else (True if temporary_owner else None)
        )
    writer = ChildConsoleWriter(
        users,
        recovery,
        desired,
        administrator_targets=administrator_targets,
        environment=environment,
        ownerless=ownerless,
        temporary_owner=temporary_owner,
    )
    snapshot = console_snapshot(steps, identifier, writer)
    receipts = {}
    for index, key in enumerate((*writer.keys, "policy")):
        payload = (
            writer.compiled_assignment(snapshot, receipts)
            if key == "policy"
            else writer.payload(key, receipts)
        )
        inputs = ChildConsoleInput(
            logical_key=key,
            ownerless=ownerless,
            recovery=recovery,
            policy_fingerprint=desired.fingerprint,
            payload_hash=canonical_hash(payload),
            snapshot=snapshot,
            prior=tuple(receipts.values()),
        )
        plan = ChildSetupPlan(
            step_key="oci:console:" + key,
            scope=users.scope,
            inputs=inputs,
            input_hash=canonical_hash(inputs.model_dump(mode="json")),
            prerequisites=(
                ("oci:console:" + writer.keys[index - 1],)
                if index
                else ("oci:set_recovery_password",)
            ),
        )

        frozen_receipts = tuple(receipts.items())

        # Bind loop values explicitly; a replay must inspect this exact frozen dependency set.
        def mutate(frozen, *, before_send, capture_receipt, name=key, previous=frozen_receipts):
            previous = dict(previous)
            if name == "policy":
                return writer.apply(
                    frozen.snapshot,
                    previous,
                    before_write=before_send,
                    capture_receipt=capture_receipt,
                )
            return writer.create(
                name, previous, before_write=before_send, capture_receipt=capture_receipt
            )

        # Known accepted objects are read back without replaying their SDK writes.
        def verify(receipt, name=key, previous=frozen_receipts):
            previous = dict(previous)
            return (
                writer.applied(receipt, snapshot, previous)
                if name == "policy"
                else writer.inspect(receipt, previous)
            )

        result = steps.run(identifier, plan, mutate=mutate, verify=verify)
        if result is None:
            return None
        if key != "policy":
            receipts[key] = result
    return result
