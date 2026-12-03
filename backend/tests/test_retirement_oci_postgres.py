"""Real SQL retirement journals retain accepted targets across restart without repeat deletion."""

from unittest.mock import Mock

import pytest
from sqlalchemy import select, update
from test_bootstrap_oci_postgres import assert_no_transaction
from test_creation_dispatch_postgres import dispatch_case, factors, login_case, organization_case
from test_onboarding_retirement_oci import retirement_case

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_retirement_oci import RETIREMENT_KEYS, ChildRetirementReceipt
from otm.storage.tables import operation, operation_step
from otm.tenancies.setup_oci import OciChildSetupSteps
from otm.tenancies.setup_oci_contracts import ChildSetupPlan

pytestmark = pytest.mark.postgres
__all__ = ["dispatch_case", "factors", "login_case", "organization_case"]


# SQL constraints admit only the new closed keys; reconciliation retains the first target and send.
@pytest.mark.parametrize("key", RETIREMENT_KEYS)
def test_retirement_ack_survives_worker_restart(dispatch_case, monkeypatch, key):
    x, r = dispatch_case, retirement_case(monkeypatch, key)
    with x.c.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == x.identifier)
            .values(wait_reason="oci_finalize")
        )
    kernel = OciChildSetupSteps(x.worker)
    kernel.authorize = Mock()
    plan = ChildSetupPlan(
        step_key="oci:retire:" + key,
        scope=r.scope,
        inputs=r.inputs,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
    )
    receipt = ChildRetirementReceipt(
        logical_key=key,
        scope=r.scope,
        resource_id=r.retirement.target(r.inputs),
        deletion_at=r.inputs.deletion_at,
    )

    # Independent lock acquisition proves no transaction spans the destructive provider boundary.
    def send(frozen, *, before_send, capture_receipt):
        assert_no_transaction(x.c)
        before_send()
        capture_receipt(receipt)

    mutate = Mock(side_effect=send)
    assert (
        kernel.run(x.identifier, plan, mutate=mutate, verify=Mock(side_effect=TimeoutError()))
        is None
    )
    restarted = OciChildSetupSteps(x.worker)
    restarted.authorize = Mock()
    assert restarted.run(x.identifier, plan, mutate=mutate, verify=lambda value: value) == receipt
    assert (
        restarted.run(
            x.identifier,
            plan,
            mutate=mutate,
            verify=Mock(side_effect=AssertionError("no stale read")),
        )
        == receipt
    )
    mutate.assert_called_once()
    with x.c.engine.connect() as connection:
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier,
                    operation_step.c.step_key == plan.step_key,
                )
            )
            .mappings()
            .one()
        )
    assert step["attempt_number"] == 1
    assert step["state"] == "verified" and step["effect_knowledge"] == "known"


# A transient absence read retries over the same committed receipt, never the destructive callback.
def test_receipted_cleanup_retries_only_reads_in_disposable_database(dispatch_case, monkeypatch):
    x, r = dispatch_case, retirement_case(monkeypatch, "bootstrap_key")
    with x.c.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == x.identifier)
            .values(wait_reason="oci_finalize")
        )
    kernel = OciChildSetupSteps(x.worker)
    kernel.authorize = Mock()
    plan = ChildSetupPlan(
        step_key="oci:retire:bootstrap_key",
        scope=r.scope,
        inputs=r.inputs,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
    )
    receipt = ChildRetirementReceipt(
        logical_key="bootstrap_key",
        scope=r.scope,
        resource_id=r.retirement.target(r.inputs),
        deletion_at=r.inputs.deletion_at,
    )

    # Capture the original acknowledgement before any external read is allowed to fail.
    def send(frozen, *, before_send, capture_receipt):
        assert_no_transaction(x.c)
        before_send()
        capture_receipt(receipt)

    mutate = Mock(side_effect=send)
    verify = Mock(side_effect=[TimeoutError(), TimeoutError(), receipt])
    assert kernel.run(x.identifier, plan, mutate=mutate, verify=verify) == receipt
    mutate.assert_called_once()
    assert verify.call_count == 3
    with x.c.engine.connect() as connection:
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier,
                    operation_step.c.step_key == plan.step_key,
                )
            )
            .mappings()
            .one()
        )
        assert step["state"] == "verified" and step["attempt_number"] == 1


# Real Vault readback consumes transitional SDK metadata over one durable scheduling ACK.
# Restart after retry exhaustion must retain the original attempt and never send another schedule.
@pytest.mark.parametrize("restart", [False, True])
def test_vault_schedule_propagation_keeps_one_request_and_original_ack(
    dispatch_case, monkeypatch, restart
):
    from copy import copy
    from types import SimpleNamespace as NS

    from test_vault_writer_oci import writer_case

    from otm.providers.onboarding_retirement_oci import ChildRetirementWriter
    from otm.providers.read_backoff_oci import READ_DELAYS

    x, r, v = dispatch_case, retirement_case(monkeypatch, "bootstrap_secret"), writer_case()
    with x.c.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == x.identifier)
            .values(wait_reason="oci_finalize")
        )
    kernel = OciChildSetupSteps(x.worker)
    kernel.authorize = Mock()
    reference = r.inputs.reference
    v.secret.id = reference.secret_ocid
    v.secret.secret_name = reference.binding.name
    v.secret.freeform_tags = {"otm-binding": reference.binding.marker}
    v.secret.current_version_number = reference.version_number
    v.secret.time_of_deletion = None
    retirement = ChildRetirementWriter(r.writer, v.writer, r.clock)
    scheduled, reads = [], []
    waits = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", waits)

    # The fake service acknowledges once, then returns real-shaped asynchronous metadata.
    def schedule(identifier, details, **kwargs):
        assert_no_transaction(x.c)
        assert (
            identifier == reference.secret_ocid and details.time_of_deletion == r.inputs.deletion_at
        )
        scheduled.append(identifier)

    # Reading metadata cannot change a schedule; all observations keep exact ownership/version.
    def metadata(identifier, **kwargs):
        assert_no_transaction(x.c)
        assert identifier == reference.secret_ocid
        value = copy(v.secret)
        if scheduled:
            index = len(reads)
            reads.append(index)
            if index == 0:
                value.lifecycle_state = "SCHEDULING_DELETION"
            elif index < (len(READ_DELAYS) + 1 if restart else 2):
                value.lifecycle_state = "UPDATING"
                value.time_of_deletion = r.inputs.deletion_at
            else:
                value.lifecycle_state = "PENDING_DELETION"
                value.time_of_deletion = r.inputs.deletion_at
        return NS(data=value, headers={"etag": "synthetic-etag"})

    v.metadata.get_secret.side_effect = metadata
    v.metadata.schedule_secret_deletion.side_effect = schedule
    plan = ChildSetupPlan(
        step_key="oci:retire:bootstrap_secret",
        scope=r.scope,
        inputs=r.inputs,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
    )

    # Production writers record their ACK before any retried readback reaches Vault.
    def send(frozen, *, before_send, capture_receipt):
        return retirement.retire(
            frozen, consent=True, before_send=before_send, capture_receipt=capture_receipt
        )

    mutate = Mock(side_effect=send)

    # Read only the exact retained scheduling receipt; this closure has no mutation callback.
    def verify(receipt):
        return retirement.absent(receipt, r.inputs)

    receipt = kernel.run(x.identifier, plan, mutate=mutate, verify=verify)
    with x.c.engine.connect() as connection:
        prior = dict(kernel._step(connection, x.identifier, plan.step_key))
        acknowledgement = kernel.evidence(connection, prior)
    if restart:
        assert receipt is None and acknowledgement.safe_code == "OCI_SETUP_RECEIPTED"
        assert prior["effect_knowledge"] == "unknown"
        kernel = OciChildSetupSteps(x.worker)
        kernel.authorize = Mock()
        receipt = kernel.run(x.identifier, plan, mutate=mutate, verify=verify)
    assert receipt is not None and receipt.deletion_at == r.inputs.deletion_at
    assert kernel.run(x.identifier, plan, mutate=mutate, verify=verify) == receipt
    with x.c.engine.connect() as connection:
        current = kernel._step(connection, x.identifier, plan.step_key)
        accepted = kernel.evidence(connection, current)
    assert current["state"] == "verified" and current["effect_knowledge"] == "known"
    assert (
        current["attempt_number"] == 1
        and current["current_attempt_id"] == prior["current_attempt_id"]
    )
    assert accepted.receipt == acknowledgement.receipt
    assert accepted.attempt_id == acknowledgement.attempt_id
    assert waits.call_count == (len(READ_DELAYS) if restart else 2)
    mutate.assert_called_once()
    v.metadata.schedule_secret_deletion.assert_called_once()
    v.bundles.get_secret_bundle.assert_not_called()
    v.metadata.create_secret.assert_not_called()
    v.metadata.update_secret.assert_not_called()


# A corrected, proven pre-egress refusal creates a new retirement attempt in real PostgreSQL,
# retaining all prior immutable audit data and rejecting settlement from the obsolete attempt.
def test_not_sent_retirement_retry_preserves_history_in_postgres(dispatch_case, monkeypatch):
    from otm.storage.tables import audit_event
    from otm.tenancies.setup_oci import ChildSetupBlocked

    x, r = dispatch_case, retirement_case(monkeypatch, "bootstrap_user")
    with x.c.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == x.identifier)
            .values(wait_reason="oci_finalize")
        )
    kernel = OciChildSetupSteps(x.worker)
    kernel.authorize = Mock()
    plan = ChildSetupPlan(
        step_key="oci:retire:bootstrap_user",
        scope=r.scope,
        inputs=r.inputs,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
    )
    original, _ = kernel.claim(x.identifier, plan)
    kernel.failed(original, not_sent=True)
    with x.c.engine.begin() as connection:
        history = dict(connection.execute(select(audit_event.c.id, audit_event.c.data_hash)).all())
        connection.execute(
            update(operation)
            .where(operation.c.id == x.identifier)
            .values(state="queued", effect_knowledge="none")
        )
    retry, fresh = kernel.claim(x.identifier, plan)
    assert fresh and retry.attempt_id != original.attempt_id
    with pytest.raises(ChildSetupBlocked):
        kernel.failed(original, not_sent=True)
    with x.c.engine.connect() as connection:
        current = dict(connection.execute(select(audit_event.c.id, audit_event.c.data_hash)).all())
        assert all(current[k] == v for k, v in history.items())
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier,
                    operation_step.c.step_key == plan.step_key,
                )
            )
            .mappings()
            .one()
        )
        assert step["attempt_number"] == 2 and step["execution_generation"] == 2
