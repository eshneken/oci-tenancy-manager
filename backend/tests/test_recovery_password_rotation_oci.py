"""Exercise the OCI rotation journal and no-resend boundaries with synthetic custody only."""

from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from oci.exceptions import ServiceError
from sqlalchemy.sql.dml import Update
from test_recovery_password_units import NOW, custody, password_case

from otm.providers.read_backoff_oci import SigningPropagationPending
from otm.providers.recovery_password import PasswordChange, PasswordVersion
from otm.tenancies import recovery_password_rotation_oci as module

__all__ = ["custody", "password_case"]


# Model only journal SQL effects. The separate disposable test exercises real transactions.
@pytest.fixture
def rotation(password_case, monkeypatch):
    c = password_case
    c.row.update(state="running", wait_reason=None)
    c.child["operation_id"] = c.identifier
    c.head["staged_version_id"] = None
    c.step = {
        "inputs": {"machine_context": c.context.model_dump(mode="json")},
        "effect_knowledge": "none",
    }
    c.previous = c.vault.current(c.location).reference
    c.candidate = PasswordVersion(location=c.location, version="5", operation_id=c.identifier)
    c.previous_ref = NS(binding="fixture", secret_ocid="fixture", version_number=3)
    c.current_ref = NS(binding="fixture", secret_ocid="fixture", version_number=5)
    c.retired_ref = NS(binding="fixture", secret_ocid="fixture", version_number=1)
    c.calls = []
    c.worker.locked = Mock(return_value=(c.row, c.frozen, c.child, c.head))
    c.worker.current = Mock(return_value=True)
    c.worker.finish = Mock()
    c.provider = Mock()
    c.vault_mock = c.provider.vault
    c.flow = module.OciRecoveryRotation(c.worker, c.provider)
    result = Mock()
    result.mappings.return_value.one.return_value = c.step
    result.scalar_one.return_value = c.head["current_version_id"]

    # Persist exactly the phase, retry and operation fields the implementation reads back.
    def execute(statement):
        if isinstance(statement, Update):
            values = statement.compile().params
            if "inputs" in values:
                c.step["inputs"] = values["inputs"]
            if "effect_knowledge" in values and statement.table.name == "otm_operation_step":
                c.step["effect_knowledge"] = values["effect_knowledge"]
            if "state" in values and statement.table.name == "otm_operation":
                c.row.update(state=values["state"], wait_reason=values.get("wait_reason"))
                if "effect_knowledge" in values:
                    c.row["effect_knowledge"] = values["effect_knowledge"]
        return result

    # A synthetic candidate can be created only by the claimed local worker attempt.
    def register(identifier, intent, attempt, candidate):
        assert (identifier, intent, attempt, candidate) == (
            c.identifier,
            c.intent,
            c.context.attempt_id,
            c.candidate,
        )
        c.head["staged_version_id"] = c.candidate.operation_id
        c.step["inputs"] = {"machine_context": c.context.model_dump(mode="json")}
        return True

    # Pin versions by the protected head's IDs without materializing Vault bytes.
    def version(connection, head, identifier):
        assert head == c.head and connection is c.connection
        return c.candidate if identifier == c.candidate.operation_id else c.previous

    # Verify each preflight and claim before recording a synthetic mutation.
    def mutation(name, *, read_guard, before_send, **options):
        read_guard()
        if before_send is not None:
            before_send()
            c.calls.append(name)
            raise SigningPropagationPending()

    # Password acknowledgement is retained independently of the later state verification.
    def change(material, context, *, claim, read_guard, prepared):
        read_guard()
        claim()
        c.calls.append("password")
        return PasswordChange(effect="known")

    c.connection.execute.side_effect = execute
    c.worker.stage = Mock(side_effect=register)
    monkeypatch.setattr(module, "version_of", version)
    c.provider.reference.side_effect = lambda item: (
        c.current_ref if item == c.candidate else c.previous_ref
    )
    c.provider.candidate.return_value = NS(reference=c.candidate)
    c.provider.change.side_effect = change
    c.vault_mock.stage_version.side_effect = lambda *args, **kwargs: mutation("stage", **kwargs)
    c.vault_mock.find_version.return_value = c.current_ref
    c.vault_mock.promote.side_effect = lambda *args, **kwargs: mutation("promote", **kwargs)
    c.vault_mock.reference.return_value = c.current_ref
    c.vault_mock.schedule_retired_version.side_effect = lambda *args, **kwargs: mutation(
        "delete", **kwargs
    )
    return c


# Read-only throttling can outlast the short budget without recording a write or losing the job.
def test_preflight_throttling_stays_waiting_then_stages_once(rotation):
    c = rotation
    stage = c.vault_mock.stage_version.side_effect
    c.step["inputs"]["oci_readback_count"] = len(module.READBACK_DELAYS)
    c.vault_mock.stage_version.side_effect = ServiceError(429, "TooManyRequests", {}, "test")
    c.flow.run(c.intent, c.context.attempt_id, c.context)
    assert c.row["state"] == "waiting" and c.row["effect_knowledge"] == "none"
    assert c.step["inputs"]["oci_readback_failure"] == {"read_failure": "http", "http_status": 429}
    delay = c.worker.enqueuer.enqueue.call_args.kwargs["delay_seconds"]
    assert module.PREFLIGHT_DELAY_CAP // 2 <= delay <= module.PREFLIGHT_DELAY_CAP
    assert c.worker.enqueuer.enqueue.call_args.kwargs["deduplicate"] is True
    assert not c.calls and "oci_rotation_phase" not in c.step["inputs"]
    c.provider.change.assert_not_called()
    c.worker.finish.assert_not_called()

    c.vault_mock.stage_version.side_effect = stage
    c.row.update(state="running", wait_reason=None)
    c.flow.run(c.intent, c.context.attempt_id, c.context)
    assert c.calls == ["stage"]
    assert c.step["inputs"]["oci_rotation_phase"] == "stage_sent"
    assert c.row["effect_knowledge"] == "unknown"


# Republish only readback after transport acceptance, preserving the exact attempt and version.
def test_rotation_runs_each_accepted_mutation_once(rotation):
    c = rotation
    for expected in (["stage"], ["stage", "password", "promote"]):
        c.flow.run(c.intent, c.context.attempt_id, c.context)
        assert c.calls == expected
        assert c.row["wait_reason"] == "recovery_rotation_readback"
        assert c.step["inputs"]["oci_readback_at"] > NOW.isoformat()
        c.row.update(state="running", wait_reason=None)
        c.worker.finish.assert_not_called()
    c.flow.run(c.intent, c.context.attempt_id, c.context)
    assert c.calls == ["stage", "password", "promote"]
    assert c.worker.finish.call_args.args[2:4] == ("verified", c.candidate)
    assert c.worker.finish.call_args.kwargs["vault_cleanup_result"] is None
    assert c.provider.custody_egress.call_count == 2
    c.provider.confirm_installation.assert_called_once()


# After an acknowledged password change a resumed run proves it before handling already CURRENT.
def test_rotation_resumes_acknowledged_password_without_resending(rotation):
    c = rotation
    c.head["staged_version_id"] = c.candidate.operation_id
    c.step["inputs"]["oci_rotation_phase"] = "password_sent"
    c.vault_mock.promote.side_effect = None
    c.flow.run(c.intent, c.context.attempt_id, c.context)
    c.provider.change.assert_not_called()
    c.provider.confirm_installation.assert_called_once()
    assert c.calls == []
    assert c.worker.finish.call_args.args[2:4] == ("verified", c.candidate)


# An uncertain PUT cannot promote a candidate or create a second installation attempt.
def test_rotation_holds_unknown_password_write(rotation):
    c = rotation
    c.head["staged_version_id"] = c.candidate.operation_id
    c.provider.change.side_effect = None
    c.provider.change.return_value = PasswordChange(effect="unknown")
    c.flow.run(c.intent, c.context.attempt_id, c.context)
    c.provider.change.assert_called_once()
    c.provider.confirm_installation.assert_not_called()
    c.vault_mock.promote.assert_not_called()
    assert c.worker.finish.call_args.args[2:4] == ("unknown", None)


# A removed checkpoint cannot acquire a second mutation claim on the same operation.
def test_rotation_claim_cannot_replace_established_phase(rotation):
    c = rotation
    c.step["inputs"]["oci_rotation_phase"] = "stage_sent"
    with pytest.raises(ValueError, match="OCI_RECOVERY_ROTATION_CHANGED"):
        c.flow.claim_stage(c.intent, c.identifier, c.context.attempt_id)
    c.provider.custody_egress.assert_not_called()


# A deprecated-version schedule is sent once, with only exact metadata readback afterwards.
@pytest.mark.parametrize("outcome", ["scheduled", "exhausted", "denied"])
def test_rotation_cleanup_does_not_replay_or_invalidate_current(rotation, outcome):
    c = rotation
    c.step["inputs"]["oci_rotation_phase"] = "promoted"
    c.head["staged_version_id"] = c.candidate.operation_id
    retired = c.previous.model_copy(update={"operation_id": uuid4()})
    c.flow.retired = Mock(return_value=retired)
    c.provider.reference.side_effect = lambda item: (
        c.retired_ref
        if item == retired
        else c.current_ref
        if item == c.candidate
        else c.previous_ref
    )
    if outcome == "denied":
        c.vault_mock.schedule_retired_version.side_effect = ValueError("denied")
    c.flow.run(c.intent, c.context.attempt_id, c.context)
    if outcome != "denied":
        c.row.update(state="running", wait_reason=None)
        assert c.step["inputs"]["oci_rotation_phase"] == "cleanup_sent"
        if outcome == "exhausted":
            c.step["inputs"]["oci_readback_count"] = len(module.READBACK_DELAYS)
            c.vault_mock.schedule_retired_version.side_effect = SigningPropagationPending()
        c.flow.run(c.intent, c.context.attempt_id, c.context)
        assert c.vault_mock.schedule_retired_version.call_args.kwargs["before_send"] is None
    assert c.calls == ([] if outcome == "denied" else ["delete"])
    assert c.worker.finish.call_args.args[2:4] == ("verified", c.candidate)
    assert c.worker.finish.call_args.kwargs["vault_cleanup_result"] == (
        "scheduled" if outcome == "scheduled" else "unverified"
    )


# Distinguish transient absence, stale CURRENT and revoked authority without replaying writes.
@pytest.mark.parametrize(
    "fault", ["missing", "older", "wrong_current", "stale", "revoked", "phase"]
)
def test_readback_stops_or_defers_with_no_mutation(rotation, fault):
    c = rotation
    c.step["inputs"]["oci_rotation_phase"] = (
        "promotion_sent" if fault in {"wrong_current", "stale"} else "stage_sent"
    )
    if fault == "missing":
        c.vault_mock.find_version.return_value = None
    elif fault == "older":
        c.vault_mock.find_version.return_value = c.previous_ref
    elif fault in {"wrong_current", "stale"}:
        c.head["staged_version_id"] = c.candidate.operation_id
        c.vault_mock.reference.return_value = c.previous_ref if fault == "stale" else c.retired_ref
    elif fault == "revoked":
        c.worker.same_context.return_value = False
    else:
        c.step["inputs"]["oci_rotation_phase"] = "unexpected"
    c.flow.run(c.intent, c.context.attempt_id, c.context)
    assert c.calls == []
    if fault in {"missing", "stale"}:
        c.worker.finish.assert_not_called()
        assert c.row["state"] == "waiting"
    else:
        assert c.worker.finish.call_args.args[2:4] == ("unknown", None)


# An older version can only be found through an exact successful predecessor on the same head.
@pytest.mark.parametrize("wrong", [None, "missing", "generation", "state"])
def test_cleanup_resolves_only_retained_predecessor(rotation, wrong):
    c = rotation
    c.head["generation"] = 2
    predecessor = c.intent.model_copy(update={"generation": 2 if wrong == "generation" else 1})
    c.worker.locked.return_value = (
        (
            dict(c.row, state="failed" if wrong == "state" else "succeeded"),
            NS(intent=predecessor),
            c.child,
            c.head,
        )
        if wrong != "missing"
        else None
    )
    if wrong:
        with pytest.raises(ValueError, match="PREDECESSOR_CHANGED"):
            c.flow.retired(c.connection, c.head, c.previous)
    else:
        assert c.flow.retired(c.connection, c.head, c.previous) == c.previous


# Early delivery does not touch a staged rotation. The eligible delivery uses its original attempt.
def test_recovery_resume_requires_original_readback_time(rotation):
    c = rotation
    c.row.update(state="waiting", wait_reason="recovery_rotation_readback")
    c.worker.oci_rotation = c.flow
    c.step.update(current_attempt_id=c.context.attempt_id)
    c.step["inputs"]["oci_readback_at"] = NOW.replace(second=1).isoformat()
    assert c.worker.begin(c.identifier) is None
    c.worker.enqueuer.enqueue.assert_not_called()
    c.worker.clock = lambda: NOW.replace(second=1)
    assert c.worker.begin(c.identifier) == (c.intent, c.context.attempt_id, c.context)
