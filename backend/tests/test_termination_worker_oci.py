"""Check termination admission, resume and publication without any OCI or database I/O."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.sql.dml import Insert, Update

from otm.operations.contracts import ActorIdentity, IntentEventData, canonical_hash
from otm.providers.termination_oci import TerminationReceipt, TerminationUncertain
from otm.tenancies import termination_oci as module

NOW = datetime(2030, 1, 1, tzinfo=UTC)


# Track the exact durable step and operation projection; disposable tests cover real SQL guards.
@pytest.fixture
def lifecycle(monkeypatch):
    workspace = "termination-test"
    child_id, person_id, source_id = uuid4(), uuid4(), uuid4()
    child = dict(
        id=child_id,
        status="active",
        operation_id=None,
        provider_mode="oci",
        origin="create",
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        name="test-child",
        kind="individual",
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
        organization_id="test-org",
        home_region="us-ashburn-1",
        revision=2,
    )
    person = NS(id=person_id, absence_review=False, known_manager=False)
    association = dict(
        id=uuid4(),
        tenancy_id=child_id,
        person_id=person_id,
        status="active",
        operation_id=None,
        role="owner",
        user_ocid="ocid1.user.oc1..testuser",
        compartment_ocid=child["tenancy_ocid"],
    )
    state = NS(
        workspace=workspace,
        tenancies={child_id: child},
        people={person_id: person},
        associations=Mock(return_value=(association,)),
        controls={person_id: dict(pending_operation_id=None, directory_status="included")},
    )
    context = NS(
        policy=NS(
            workspace_id=workspace,
            policy_revision=uuid4(),
            organization_id=child["organization_id"],
            parent_tenancy_ocid=child["parent_tenancy_ocid"],
        ),
        execution_paused=False,
    )
    actor = ActorIdentity(issuer="urn:test:termination", subject="synthetic-admin")
    grant = dict(id=uuid4(), authorization_revision=uuid4())
    record = NS(row=None, step=None, event=None, terminal=None)
    connection, cursor = Mock(), Mock()
    cursor.scalar_one_or_none.return_value = grant["id"]

    # The harness models commits at the command boundaries. It does not replace PostgreSQL tests.
    def execute(stm):
        if isinstance(stm, (Insert, Update)):
            values = stm.compile().params
            dest = stm.table.name
            if isinstance(stm, Insert):
                if dest == "otm_operation":
                    record.row = values
                elif dest == "otm_operation_step":
                    record.step = dict(values, evidence_event_id=None)
                elif dest == "audit_event":
                    record.event = values["data"]
            elif dest == "otm_operation":
                record.row.update(
                    {
                        k: v
                        for k, v in values.items()
                        if k
                        in {
                            "state",
                            "revision",
                            "stage",
                            "effect_knowledge",
                            "wait_reason",
                        }
                    }
                )
            elif dest == "otm_operation_step":
                record.step.update(
                    {
                        k: v
                        for k, v in values.items()
                        if k
                        in {
                            "state",
                            "inputs",
                            "effect_knowledge",
                            "evidence_event_id",
                            "last_outcome",
                            "verified_at",
                        }
                    }
                )
            elif dest == "otm_tenancy":
                child.update(status=values["status"], operation_id=values["operation_id"])
            elif dest == "otm_tenancy_membership":
                association.update(status=values["status"], operation_id=values["operation_id"])
            elif dest == "org_person":
                state.controls[person_id]["pending_operation_id"] = values["pending_operation_id"]
        cursor.mappings.return_value.one_or_none.return_value = record.step
        if record.terminal:
            payload = record.terminal.model_dump(mode="json")
            cursor.mappings.return_value.one.return_value = dict(
                data=payload, data_hash=canonical_hash(payload)
            )
        else:
            cursor.mappings.return_value.one.return_value = grant
        return cursor

    # Keep the fake audit record typed so receipt replay authenticates its exact candidate.
    def audit(connection, row, proof):
        record.terminal = proof
        return uuid4()

    connection.execute.side_effect = execute
    engine = Mock()
    engine.begin.side_effect = lambda: nullcontext(connection)
    engine.connect.side_effect = lambda: nullcontext(connection)
    authority = Mock(engine=engine, workspace=workspace, clock=Mock(return_value=NOW))
    authority._locked.side_effect = lambda *_: dict(record.row)
    authority._audit.side_effect = audit
    provider, queue = Mock(), Mock()
    worker = module.OciTenancyTermination(authority, NS(policy=lambda: context), provider, queue)
    monkeypatch.setattr(module, "require_registered_child", Mock(return_value=source_id))
    monkeypatch.setattr(module, "require_published_baseline", Mock())
    monkeypatch.setattr(module, "require_termination_ready", Mock(return_value=None))
    monkeypatch.setattr(module, "require_signing_admission", Mock())
    monkeypatch.setattr(module, "registry_state", Mock(return_value=state))
    monkeypatch.setattr(
        module,
        "execution_authority",
        Mock(return_value=(grant["id"], grant["authorization_revision"], actor)),
    )
    monkeypatch.setattr(module, "publish_deletion", Mock())
    monkeypatch.setattr(module, "retire_terminated_credentials", Mock())

    # Reparse exactly what the audit INSERT would persist, rather than sharing mutable intent.
    def frozen(*args, **kwargs):
        return IntentEventData.model_validate_json(json.dumps(record.event))

    monkeypatch.setattr(module, "load_intent", frozen)
    plan = worker.plan(connection, state, child_id)
    receipt = worker.admit(
        connection,
        state,
        NS(tenancy_id=child_id, client_request_key=uuid4()),
        person,
        NS(actor=actor),
        NOW,
        plan=plan,
        request_digest="a" * 64,
    )
    return NS(
        worker=worker,
        authority=authority,
        provider=provider,
        record=record,
        child=child,
        context=context,
        receipt=receipt,
        queue=queue,
        connection=connection,
    )


# Prevent repeating provider I/O after each of the known and uncertain terminal dispositions.
@pytest.mark.parametrize(
    "outcome",
    [
        "confirmed",
        "deferred",
        "timeout",
        "paused",
        "slow_pending",
        "policy_changed",
        "region_changed",
        "repeated_claim",
        "lost_ack",
    ],
)
def test_worker_never_resends_termination(lifecycle, outcome):
    c = lifecycle
    identifier = c.receipt.operation_id
    if outcome == "paused":
        c.context.execution_paused = True
    elif outcome == "policy_changed":
        c.context.policy.policy_revision = uuid4()
    elif outcome == "region_changed":
        c.child["home_region"] = "us-phoenix-1"

    # Egress can happen only after the worker has committed possible send for this attempt.
    def send(target, *, read_guard, before_send, prepare_writer):
        read_guard()
        before_send()
        assert c.record.step["effect_knowledge"] == "unknown"
        if outcome == "timeout":
            raise TerminationUncertain("synthetic")
        if outcome == "repeated_claim":
            before_send()
        if outcome == "lost_ack":
            raise SystemExit(17)
        return TerminationReceipt(target=target, status=204, request_id="fixture")

    # Readback performs independent authority validation before observing the target state.
    def readback(receipt, guard, *, prepare_writer):
        guard()
        return outcome == "confirmed" or (outcome == "deferred" and c.worker.clock() > NOW)

    c.provider.initiate.side_effect = send
    c.provider.initiated.side_effect = readback
    if outcome == "lost_ack":
        with pytest.raises(SystemExit):
            c.worker.run(identifier)
        assert c.record.row["state"] == "running"
    else:
        c.worker.run(identifier)
    if outcome in {"deferred", "slow_pending"}:
        assert c.record.row["state"] == "waiting"
        c.worker.run(identifier)
        assert c.provider.initiated.call_count == 1
        c.authority.clock.return_value = NOW + timedelta(seconds=10)
        if outcome == "slow_pending":
            c.record.step["inputs"]["readback_count"] = len(module.READBACK_DELAYS)
        c.worker.run(identifier)
        if outcome == "slow_pending":
            delay = c.queue.enqueue.call_args.kwargs["delay_seconds"]
            assert module.SLOW_READBACK_CAP // 2 <= delay <= module.SLOW_READBACK_CAP
            assert c.record.row["wait_reason"] == module.WAIT
            assert c.provider.initiated.call_count == 2
    c.worker.run(identifier)
    expected = {
        "confirmed": "succeeded",
        "deferred": "succeeded",
        "timeout": "needs_attention",
        "paused": "failed",
        "slow_pending": "waiting",
        "policy_changed": "failed",
        "region_changed": "failed",
        "repeated_claim": "needs_attention",
        "lost_ack": "needs_attention",
    }[outcome]
    assert c.record.row["state"] == expected
    assert c.provider.initiate.call_count == 1
    assert module.publish_deletion.call_count == int(expected == "succeeded")
    assert module.retire_terminated_credentials.call_count == int(expected == "succeeded")


# Preserve the original rotation through delayed readback or restore it after rejection.
@pytest.mark.parametrize("rejected", [False, True])
def test_worker_preserves_cancelled_rotation_identity(lifecycle, monkeypatch, rejected):
    c = lifecycle
    rotation, due = uuid4(), NOW + timedelta(hours=2)
    module.require_termination_ready.return_value = (rotation, due)
    cancel, queue_factory = Mock(), Mock()
    monkeypatch.setattr(module, "cancel_queued_oci_recovery", cancel)
    monkeypatch.setattr(module, "InspectionEnqueuer", queue_factory)
    writer, writer_guard = Mock(), Mock()
    c.worker.runtime.termination_client = Mock(return_value=(writer, writer_guard))

    # Claim once before either an immediate definitive refusal or a retained acknowledgment.
    def send(target, *, read_guard, before_send, prepare_writer):
        assert prepare_writer() == (writer, writer_guard)
        assignment, guard = c.worker.runtime.termination_client.call_args.args
        assert assignment.home_region == c.child["home_region"]
        assert assignment.tenancy_ocid == target.child_tenancy_ocid
        assert assignment.tenancy_id == c.child["id"]
        assert guard is read_guard
        before_send()
        cancel.assert_called_once_with(c.connection, rotation, c.queue.queue)
        if rejected:
            raise module.TerminationRejected(403, "synthetic-refusal")
        return TerminationReceipt(target=target, status=204, request_id="fixture")

    c.provider.initiate.side_effect = send
    c.provider.initiated.side_effect = [False, True]
    c.worker.run(c.receipt.operation_id)
    if rejected:
        assert c.record.row["state"] == "failed"
        assert c.record.row["effect_knowledge"] == "none"
        assert c.record.step["last_outcome"]["status"] == 403
        queue_factory.return_value.enqueue.assert_called_once_with(
            c.connection, rotation, delay_seconds=7200
        )
    else:
        assert c.record.row["state"] == "waiting"
        c.authority.clock.return_value += timedelta(seconds=10)
        c.worker.run(c.receipt.operation_id)
        assert c.record.row["state"] == "succeeded"
        assert (
            module.retire_terminated_credentials.call_args.kwargs["cancelled_oci_rotation"]
            == rotation
        )
        queue_factory.assert_not_called()
    c.provider.initiate.assert_called_once()


# Routing checks the authenticated OCI marker. A queued or substituted attempt cannot send.
def test_routing_and_step_claim_require_current_operation(lifecycle):
    c = lifecycle
    identifier = c.receipt.operation_id
    assert not c.worker.handles(identifier)
    with pytest.raises(ValueError, match="OCI_TERMINATION_ATTEMPT_CHANGED"):
        c.worker.current_attempt(c.connection, identifier, uuid4())
    c.connection.execute.side_effect = None
    c.connection.execute.return_value.mappings.return_value.one_or_none.return_value = c.record.row
    assert c.worker.handles(identifier)


# A tampered acknowledgment cannot lead to readback against a different registered child.
def test_replayed_receipt_cannot_switch_child(lifecycle):
    c = lifecycle
    intent = IntentEventData.model_validate_json(json.dumps(c.record.event)).intent
    target = c.worker.target(c.receipt.operation_id, intent)
    substitute = target.model_copy(update={"child_tenancy_ocid": "ocid1.tenancy.oc1..different"})
    c.record.terminal = module.OciTerminationEvidence(
        safe_code="OCI_TERMINATION_ACKNOWLEDGED",
        receipt=TerminationReceipt(target=substitute, status=204, request_id="synthetic"),
    )
    with pytest.raises(ValueError, match="OCI_TERMINATION_RECEIPT_INVALID"):
        c.worker.retained_receipt(
            c.connection, c.record.row, {"evidence_event_id": uuid4()}, target
        )
    c.provider.initiated.assert_not_called()


# Verify every purge boundary with the original accepted intent and retained provider receipt.
@pytest.mark.parametrize(
    "outcome",
    [
        "complete",
        "lost",
        "late_user",
        "changed",
        "fatal",
        "stale",
        "unavailable",
        "pending_limit",
        "work_request",
        "published_redelivery",
        "preflight_rejected",
        "empty",
        "empty_with_late_user",
        "delete_rejected",
    ],
)
def test_worker_resumes_user_purge_without_a_second_send(lifecycle, outcome):
    from otm.providers.read_backoff_oci import SigningPropagationPending
    from otm.providers.termination_users_oci import TerminationUser, TerminationUserDeleteUnverified

    c = lifecycle
    identifier = c.receipt.operation_id
    c.worker.users_enabled = outcome != "unavailable"
    c.record.event["intent"]["oci_termination_user_purge"] = True
    c.worker.cleanup = Mock()
    if outcome == "published_redelivery":
        c.connection.scalar.return_value = "succeeded"
        c.worker.run(identifier)
        c.worker.cleanup.run.assert_called_once_with(identifier)
        c.provider.initiate.assert_not_called()
        return

    # Record the actual termination fence before acknowledging anything.
    def send(target, *, read_guard, before_send, **unused):
        read_guard()
        before_send()
        return TerminationReceipt(
            target=target,
            status=202,
            request_id="synthetic",
            work_request_id="work" if outcome == "work_request" else None,
        )

    c.provider.initiate.side_effect = send
    c.provider.initiated.return_value = (
        module.TerminationWorkRequest(
            child_tenancy_ocid=c.child["tenancy_ocid"],
            work_request_id="work",
            operation_type="SOFT_TERMINATE_TENANCY",
            state="ACCEPTED",
        )
        if outcome == "work_request"
        else True
    )
    users = Mock()
    c.worker.runtime.termination_users = Mock(return_value=users)
    item = TerminationUser(
        tenancy_ocid=c.child["tenancy_ocid"],
        domain_ocid="ocid1.domain.oc1..synthetic",
        scim_id="1" * 32,
        user_ocid="ocid1.user.oc1..member",
        etag="original",
    )
    other = item.model_copy(update={"scim_id": "2" * 32, "user_ocid": "ocid1.user.oc1..other"})
    changed = item.model_copy(update={"user_ocid": "ocid1.user.oc1..replaced"})
    later = {
        "late_user": {other.key: other},
        "empty_with_late_user": {other.key: other},
        "changed": {item.key: changed},
        "pending_limit": {item.key: item},
    }.get(outcome, {})
    if outcome == "preflight_rejected":
        users.inventory.side_effect = ValueError("scope changed")
    elif outcome == "fatal":
        users.inventory.side_effect = [{item.key: item}, ValueError("scope changed")]
    else:
        before = {} if outcome in {"empty", "empty_with_late_user"} else {item.key: item}
        users.inventory.side_effect = [before, later]

    # Mutation uncertainty is recorded after, and can never bypass, the committed user fence.
    def delete(target, fence):
        assert target == item
        fence()
        if outcome in {"lost", "pending_limit"}:
            raise SigningPropagationPending()
        if outcome == "delete_rejected":
            raise TerminationUserDeleteUnverified(NS(status=400))
        if outcome == "stale":
            fence()

    users.delete.side_effect = delete
    c.worker.run(identifier)
    if outcome in {"lost", "pending_limit"}:
        assert c.record.row["state"] == "waiting"
        c.worker.cleanup.enqueue.assert_not_called()
        c.authority.clock.return_value = NOW + timedelta(seconds=10)
        if outcome == "pending_limit":
            c.authority.clock.return_value += module.USER_PURGE_READBACK_LIMIT
        c.worker.run(identifier)
    succeeded = outcome in {"complete", "lost", "work_request", "empty"}
    assert c.record.row["state"] == (
        "succeeded"
        if succeeded
        else "failed"
        if outcome in {"unavailable", "preflight_rejected"}
        else "needs_attention"
    )
    assert c.provider.initiate.call_count == (outcome != "unavailable")
    assert c.provider.initiated.call_count == (outcome not in {"unavailable", "preflight_rejected"})
    assert users.delete.call_count == (
        outcome not in {"preflight_rejected", "unavailable", "empty", "empty_with_late_user"}
    )
    if outcome in {"empty", "empty_with_late_user"}:
        assert users.inventory.call_count == 2
    assert c.worker.cleanup.enqueue.call_count == succeeded
    if not succeeded and outcome not in {"unavailable", "preflight_rejected"}:
        assert c.record.step["last_outcome"]["safe_code"] == "OCI_TERMINATION_USER_PURGE_UNVERIFIED"
    if outcome == "delete_rejected":
        assert c.record.step["last_outcome"]["provider_status"] == 400
