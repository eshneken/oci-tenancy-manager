"""Rejected-create custody retirement preserves one-send and acknowledgement boundaries."""

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from test_creation_dispatch import claimed_case, result
from test_vault_writer_oci import writer_case

from otm.tenancies.creation_contracts import OciCreationEvidence, RejectedBootstrapRetirement
from otm.tenancies.rejected_bootstrap_oci import RejectedBootstrapCleanup


# Keep real phase/record logic and SQL expressions while replacing only DB/provider I/O.
def cleanup_case(phase="pending"):
    c = claimed_case()
    v = writer_case()
    c.row.update(state="failed")
    c.intent = c.intent.model_copy(update={"oci_cleanup_rejected_bootstrap": True})
    c.vault = Mock(scope=v.scope)
    c.worker._locked = Mock(return_value=c.row)
    c.worker._intent = Mock(return_value=c.intent)
    c.worker.verified_follow_up = Mock()
    c.worker._audit = Mock(return_value=UUID(int=99))
    reference = v.writer.reference(v.binding, v.secret.id)
    c.proof = OciCreationEvidence(
        safe_code="OCI_CREATE_NAME_TAKEN",
        request_key=c.identifier,
        attempt_id=c.claim.attempt_id,
        rejection_not_sent=False,
        retirement=RejectedBootstrapRetirement(
            reference=reference,
            deletion_at=c.worker.clock() + timedelta(days=8),
            deadline=c.worker.clock() + timedelta(minutes=10),
            phase=phase,
        ),
    )
    c.step.update(
        intent_revision=1,
        intent_event_id=c.row["current_intent_event_id"],
        evidence_event_id=UUID(int=98),
    )
    c.connection.execute.return_value = result(c.step)
    c.connection.execute.return_value.rowcount = 1
    c.connection.scalar.side_effect = [None, None] * 100
    c.worker.step_evidence = Mock(side_effect=lambda *_: c.proof)
    c.worker._bootstrap_ready = Mock(
        return_value=NS(reference=reference, preparation=NS(scope=v.scope))
    )
    c.cleanup = RejectedBootstrapCleanup(c.worker, c.vault)
    return c


# Authenticate the actual guard against unrelated operations, custody, use and consent.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "state",
        "missing",
        "no_plan",
        "consent",
        "intent",
        "child",
        "used",
        "reference",
        "vault",
    ],
)
def test_cleanup_guard_rejects_foreign_or_used_custody(damage):
    c = cleanup_case()
    if damage == "state":
        c.row["state"] = "running"
    elif damage == "missing":
        c.connection.execute.return_value = result(None)
    elif damage == "no_plan":
        c.proof = c.proof.model_copy(update={"retirement": None})
    elif damage == "consent":
        c.intent = c.intent.model_copy(update={"oci_cleanup_rejected_bootstrap": None})
    elif damage == "intent":
        c.step["intent_revision"] = 2
    elif damage == "child":
        c.connection.scalar.side_effect = [UUID(int=55)]
    elif damage == "used":
        c.connection.scalar.side_effect = [None, "handoff"]
    elif damage == "reference":
        c.worker._bootstrap_ready.return_value.reference = None
    elif damage == "vault":
        c.vault.scope = None
    with patch(
        "otm.tenancies.rejected_bootstrap_oci.load_intent", return_value=NS(intent=c.intent)
    ):
        if damage in {"state", "missing", "no_plan"}:
            assert c.cleanup.load(c.connection, c.identifier) is None
        elif damage:
            with pytest.raises(ValueError, match="SCOPE_CHANGED"):
                c.cleanup.load(c.connection, c.identifier)
        else:
            assert c.cleanup.load(c.connection, c.identifier)[2] == c.proof
            c.worker._intent.assert_called_once()
    c.vault.retire_bootstrap.assert_not_called()


# Simulate row-locked projection changes, retaining the actual append-only record implementation.
def phase_case(phase="pending"):
    c = cleanup_case(phase)
    c.cleanup.load = Mock(side_effect=lambda *args, **kwargs: (c.row, c.step, c.proof))
    record = c.cleanup.record

    # Capture the actual SQL update/evidence before exposing it to the next transaction.
    def stored(*args):
        c.proof = record(*args)
        return c.proof

    c.cleanup.record = Mock(side_effect=stored)

    # The real writer promises egress fencing and acknowledgement before independent readback.
    def schedule(*args, **kwargs):
        kwargs["before_send"].check_read()
        kwargs["before_send"]()
        kwargs["capture_receipt"]()

    c.vault.retire_bootstrap.side_effect = schedule
    return c


# Pending cleanup schedules once; all later deliveries are reads/no-ops on the same exact plan.
@pytest.mark.parametrize(
    "phase", ["pending", "acknowledged", "dispatched", "verified", "needs_review"]
)
def test_cleanup_single_send_and_terminal_redelivery(phase):
    c = phase_case(phase)
    assert c.cleanup.run(c.identifier) is True
    assert c.cleanup.run(c.identifier) is True
    assert c.vault.retire_bootstrap.call_count == int(phase == "pending")
    assert c.proof.retirement.phase == (
        "needs_review"
        if phase == "dispatched"
        else "needs_review"
        if phase == "needs_review"
        else "verified"
    )


# Expired plans cannot send, and an expiry occurring inside metadata retries is checked at egress.
@pytest.mark.parametrize("during", [False, True])
def test_cleanup_deadline_blocks_send(during):
    c = phase_case()
    if during:
        original = c.vault.retire_bootstrap.side_effect

        # Advancing the wall clock after a metadata read cannot authorize a late schedule.
        def expired(*args, **kwargs):
            c.worker.clock = lambda: c.proof.retirement.deadline
            return original(*args, **kwargs)

        c.vault.retire_bootstrap.side_effect = expired
    else:
        c.worker.clock = lambda: c.proof.retirement.deadline
    assert c.cleanup.run(c.identifier) is True
    assert c.proof.retirement.phase == "needs_review"
    assert not any(call.args[-1] == "dispatched" for call in c.cleanup.record.call_args_list)


# A failed schedule keeps its fence, never creates or deletes another secret and never repeats.
@pytest.mark.parametrize("sent", [False, True])
def test_uncertain_schedule_never_repeats(sent):
    c = phase_case()

    # A failure after this gate represents an ambiguous external mutation, before it a blocked send.
    def fail(*args, **kwargs):
        if sent:
            kwargs["before_send"]()
        raise TimeoutError()

    c.vault.retire_bootstrap.side_effect = fail
    assert c.cleanup.run(c.identifier) is True
    assert c.cleanup.run(c.identifier) is True
    assert c.proof.retirement.phase == "needs_review"
    c.vault.retire_bootstrap.assert_called_once()
    c.vault.retired_bootstrap.assert_not_called()


# Readback retries preserve the schedule acknowledgement and may only requeue within the deadline.
@pytest.mark.parametrize("transient", [False, True])
def test_acknowledged_readback_failure_never_reschedules(monkeypatch, transient):
    c = phase_case("acknowledged")
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _: None)
    c.vault.retired_bootstrap.side_effect = (
        TimeoutError() if transient else ValueError("BINDING_CHANGED")
    )
    assert c.cleanup.run(c.identifier) is True
    assert c.proof.retirement.phase == ("acknowledged" if transient else "needs_review")
    assert c.worker.verified_follow_up.call_count == int(transient)
    c.vault.retire_bootstrap.assert_not_called()
    if transient:
        c.vault.retired_bootstrap.side_effect = None
        c.cleanup.run(c.identifier)
        assert c.proof.retirement.phase == "verified"


# Known acknowledgements survive revocation or a stale hold without conferring new egress authority.
def test_acknowledgement_publication_does_not_reauthorize_egress():
    c = cleanup_case("dispatched")
    expected = c.proof
    c.row["state"] = "cancelled"
    c.worker._intent.side_effect = ValueError("REVOKED")
    c.proof = c.proof.model_copy(
        update={"retirement": c.proof.retirement.model_copy(update={"phase": "needs_review"})}
    )
    with patch(
        "otm.tenancies.rejected_bootstrap_oci.load_intent", return_value=NS(intent=c.intent)
    ):
        result = c.cleanup.advance(c.identifier, expected, "acknowledged", receipt=True)
    assert result.retirement.phase == "acknowledged"
    c.worker._intent.assert_not_called()


# Stale proofs and a missing row cannot mutate an unrelated retirement phase.
@pytest.mark.parametrize("missing", [False, True])
def test_phase_change_requires_exact_current_evidence(missing):
    c = phase_case()
    expected = c.proof.model_copy(update={"attempt_id": UUID(int=75)})
    if missing:
        c.cleanup.load.return_value = None
        c.cleanup.load.side_effect = None
    with pytest.raises(ValueError, match="ATTEMPT_CHANGED"):
        c.cleanup.advance(c.identifier, expected, "dispatched", writing=True)


# Revocation cannot strand a pending or acknowledged plan, nor authorize another provider call.
@pytest.mark.parametrize("phase", ["pending", "acknowledged"])
def test_authority_loss_records_local_hold_without_provider_access(phase):
    c = cleanup_case(phase)
    c.worker._intent.side_effect = ValueError("AUTHORIZATION_CHANGED")
    with patch(
        "otm.tenancies.rejected_bootstrap_oci.load_intent", return_value=NS(intent=c.intent)
    ):
        assert c.cleanup.run(c.identifier) is True
    held = c.worker._audit.call_args.args[-1]
    assert held.retirement.phase == "needs_review"
    assert held.retirement.reference == c.proof.retirement.reference
    assert held.safe_code == "OCI_CREATE_NAME_TAKEN"
    c.vault.retire_bootstrap.assert_not_called()
    c.vault.retired_bootstrap.assert_not_called()


# A successful authorized metadata read is retained even if the grant disappears during that GET.
def test_successful_read_fact_survives_revocation_in_flight():
    c = phase_case("acknowledged")
    c.revoked = False

    # Each live provider guard rejects revocation; local fact publication remains permitted.
    def load(*args, **kwargs):
        if c.revoked and kwargs.get("authorize", True):
            raise ValueError("AUTHORIZATION_CHANGED")
        return c.row, c.step, c.proof

    c.cleanup.load.side_effect = load
    c.vault.retired_bootstrap.side_effect = lambda *_: setattr(c, "revoked", True)
    assert c.cleanup.run(c.identifier) is True
    assert c.proof.retirement.phase == "verified"
    c.vault.retired_bootstrap.assert_called_once()
    c.vault.retire_bootstrap.assert_not_called()


# Losing authority at requeue time records a local hold instead of abandoning its acknowledgement.
def test_revocation_after_transient_reads_keeps_durable_review_hold(monkeypatch):
    c = phase_case("acknowledged")
    c.revoked = False
    c.reads = 0
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _: None)

    # Authority disappears only after the last permitted read, before the queue decision.
    def read(*args):
        c.reads += 1
        if c.reads == 6:
            c.revoked = True
        raise TimeoutError()

    # A phase receipt can always be retained, but no later read or queued job receives authority.
    def load(*args, **kwargs):
        if c.revoked and kwargs.get("authorize", True):
            raise ValueError("AUTHORIZATION_CHANGED")
        return c.row, c.step, c.proof

    c.vault.retired_bootstrap.side_effect = read
    c.cleanup.load.side_effect = load
    assert c.cleanup.run(c.identifier) is True
    assert c.proof.retirement.phase == "needs_review"
    c.worker.verified_follow_up.assert_not_called()
    c.vault.retire_bootstrap.assert_not_called()
