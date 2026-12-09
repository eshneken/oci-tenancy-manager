"""Exercise delayed deletion gates and exact secret progress with synthetic OCI evidence."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from oci.exceptions import ServiceError

from otm.operations.contracts import canonical_hash
from otm.providers import oci_write_transport
from otm.providers.termination_oci import (
    TerminationReceipt,
    TerminationTarget,
)
from otm.secrets.vault_writer_oci import SecretBinding, SecretReference, VaultMutationUncertain
from otm.tenancies import termination_cleanup_oci as cleanup
from otm.tenancies.termination_oci import OciTerminationEvidence

NOW = datetime(2030, 1, 1, tzinfo=UTC)


# Build a protected termination journal with independently inspectable data and Vault calls.
@pytest.fixture
def follow_up(monkeypatch):
    target = TerminationTarget(
        operation_id=uuid4(),
        organization_id="synthetic-org",
        parent_tenancy_ocid="ocid1.tenancy.oc1..testparent",
        child_tenancy_ocid="ocid1.tenancy.oc1..testchild",
    )
    tenancy_id, source_id, policy_revision = uuid4(), uuid4(), uuid4()
    references = tuple(
        SecretReference(
            binding=SecretBinding(workspace_id="synthetic", credential_id=uuid4(), purpose=purpose),
            secret_ocid=f"ocid1.vaultsecret.oc1.iad.{index}",
            version_number=1,
        )
        for index, purpose in enumerate(("automation-key", "recovery-password"), start=1)
    )
    intent = NS(
        policy_revision=policy_revision,
        organization_id=target.organization_id,
        parent_tenancy_ocid=target.parent_tenancy_ocid,
        target=NS(tenancy_ocid=target.child_tenancy_ocid),
        pending_tenancy_id=tenancy_id,
        home_region="us-phoenix-1",
        oci_termination_source=source_id,
        whole_tenancy_deletion=True,
        oci_termination_user_purge=True,
    )
    row = dict(
        id=target.operation_id,
        kind="organization_action",
        state="succeeded",
        accepted_at=NOW - cleanup.TENANCY_RETENTION,
        completed_at=NOW - cleanup.TENANCY_RETENTION,
    )
    subject = {"kind": "worker", "subject": "oci-onboarding"}
    queued = cleanup.CleanupEvidence(safe_code=cleanup.QUEUED, due=NOW)
    journal = {}

    # Add worker evidence using the same serialized fields and hash as the SQL authority.
    def note(connection, operation, evidence):
        value = evidence.model_dump(mode="json")
        journal.setdefault("entries", []).append(
            {
                "data": value,
                "data_hash": canonical_hash(value),
                "actor_subject": cleanup.WORKER,
                "actor_snapshot": subject,
            }
        )

    note(None, row, queued)
    evidence = OciTerminationEvidence(
        safe_code="OCI_TERMINATION_INITIATED",
        receipt=TerminationReceipt(target=target, status=202, request_id="synthetic"),
    ).model_dump(mode="json")
    inputs = NS(
        child={
            "id": tenancy_id,
            "tenancy_ocid": target.child_tenancy_ocid,
            "parent_tenancy_ocid": target.parent_tenancy_ocid,
            "organization_id": target.organization_id,
        },
        source={"data": evidence, "data_hash": canonical_hash(evidence)},
        signing={"id": references[0].binding.credential_id, "source_evidence_event_id": uuid4()},
        recovery={
            "id": references[1].binding.credential_id,
            "location": {"secret_reference": references[1].secret_ocid},
        },
    )
    genesis = NS(
        tenancy_id=tenancy_id,
        signer=NS(
            child=NS(
                tenancy_ocid=target.child_tenancy_ocid,
                parent_tenancy_ocid=target.parent_tenancy_ocid,
                organization_id=target.organization_id,
            ),
            credential=references[0],
        ),
        recovery=NS(reference=references[1]),
    )
    journal_query = Mock()
    journal_query.mappings.side_effect = lambda: list(journal["entries"])

    # Adapt fixed table reads while tests exercise the production journal and phase machine.
    def execute(statement):
        table = statement.get_final_froms()[0].name
        if table == "audit_event" and "audit_event.id =" not in str(statement):
            return journal_query
        value = {
            "audit_event": inputs.source,
            "otm_tenancy": inputs.child,
            "otm_signing_credential": inputs.signing,
            "otm_credential": inputs.recovery,
        }[table]
        return Mock(mappings=Mock(return_value=Mock(one=Mock(return_value=value))))

    connection = Mock(execute=execute)
    engine = Mock(begin=Mock(side_effect=lambda: nullcontext(connection)))
    authority = Mock(_locked=Mock(return_value=row), _audit=Mock(side_effect=note))
    termination = Mock(
        authority=authority,
        engine=engine,
        workspace="synthetic",
        clock=Mock(return_value=NOW),
        current_policy=Mock(
            return_value=NS(
                workspace_id="synthetic",
                policy_revision=policy_revision,
                organization_id=target.organization_id,
                parent_tenancy_ocid=target.parent_tenancy_ocid,
            )
        ),
        step=Mock(
            return_value={
                "state": "verified",
                "effect_knowledge": "known",
                "evidence_event_id": uuid4(),
                "inputs": {"user_purge_verified": True},
            }
        ),
        target=Mock(return_value=target),
    )
    monkeypatch.setattr(cleanup, "load_intent", Mock(return_value=NS(intent=intent)))
    monkeypatch.setattr(cleanup, "read_management_genesis", Mock(return_value=genesis))
    vault = Mock()
    worker = cleanup.OciTerminationCleanup(termination, vault)
    return NS(
        worker=worker,
        target=target,
        termination=termination,
        vault=vault,
        row=row,
        references=references,
        genesis=genesis,
        inputs=inputs,
        journal=journal["entries"],
        connection=connection,
        note=note,
    )


# A rejected schedule can retry against its own retained fence with or without a new recheck ETA.
@pytest.mark.parametrize("future_recheck", [True, False])
def test_cleanup_retry_reuses_actual_post_fence_journal(follow_up, future_recheck, monkeypatch):
    f = follow_up
    monkeypatch.setattr(oci_write_transport, "sleep", Mock())
    direct = ServiceError(429, "TooManyRequests", {}, "synthetic")
    dispatch = Mock(side_effect=[direct, None])
    f.vault.terminated_secret.return_value.data.lifecycle_state = "ACTIVE"
    f.vault.terminated_secret.return_value.data.time_of_deletion = None

    # Emulate a throttle below the SDK, after the actual worker records the cleanup schedule.
    def schedule(reference, observed, deletion_at, *, before_send):
        if not future_recheck:
            f.termination.clock.return_value = NOW + cleanup.SCHEDULE_POLL
        before_send()
        oci_write_transport.retry_rejected_write(dispatch)

    f.vault.schedule_terminated_secret.side_effect = schedule
    f.worker.run(f.target.operation_id)
    assert dispatch.call_count == 2
    codes = [entry["data"]["safe_code"] for entry in f.journal]
    assert codes.count(cleanup.SENT) == 1
    assert (cleanup.RECHECK in codes) is future_recheck
    assert cleanup.REVIEW not in codes


# Finish both exact secrets, including a lost response that later appears in Vault.
@pytest.mark.parametrize("lost", [False, True])
def test_cleanup_preserves_checkpoints_and_fences(follow_up, lost):
    f = follow_up
    worker = f.worker
    identifier = f.target.operation_id
    f.termination.clock.return_value = NOW - timedelta(seconds=1)
    worker.run(identifier)
    f.vault.terminated_secret.assert_not_called()
    f.termination.clock.return_value = NOW
    scheduled = {}

    # Use fresh authority at each read and model the exact two Vault lifecycle transitions.
    def state(reference, *, after_due, read_guard):
        read_guard()
        if after_due:
            return None
        deletion = scheduled.get(reference)
        return NS(
            data=NS(
                lifecycle_state="PENDING_DELETION" if deletion else "ACTIVE",
                time_of_deletion=deletion,
            )
        )

    # Force readback even after a possible OCI send response was lost.
    def schedule(reference, response, at, *, before_send):
        before_send()
        scheduled[reference] = at
        if lost:
            raise VaultMutationUncertain("synthetic")

    f.vault.terminated_secret.side_effect = state
    f.vault.schedule_terminated_secret.side_effect = schedule
    worker.run(identifier)
    worker.run(identifier)
    assert f.vault.terminated_secret.call_count == 1
    f.termination.clock.return_value += cleanup.SCHEDULE_POLL
    worker.run(identifier)
    worker.run(identifier)
    f.termination.clock.return_value += cleanup.SCHEDULE_POLL
    worker.run(identifier)
    worker.run(identifier)
    assert tuple(scheduled) == f.references
    assert f.vault.schedule_terminated_secret.call_count == 2
    assert f.vault.terminated_secret.call_count == 4
    f.termination.clock.return_value = max(scheduled.values())
    worker.run(identifier)
    worker.run(identifier)
    worker.run(identifier)
    assert f.vault.terminated_secret.call_count == 6
    result = worker.events(f.connection, identifier)
    assert all((cleanup.DELETED, item) in result for item in f.references)


# Bad authority, unverified removal and historical operations cannot reach Vault.
@pytest.mark.parametrize(
    "problem",
    ["scope", "binding", "legacy", "hash", "duplicate", "unverified", "operation", "bad_intent"],
)
def test_cleanup_closes_unsafe_boundaries(follow_up, problem):
    f = follow_up
    worker = f.worker
    identifier = f.target.operation_id
    if problem == "scope":
        f.termination.current_policy.return_value.workspace_id = "wrong"
    elif problem == "binding":
        f.inputs.signing["id"] = uuid4()
    elif problem == "legacy":
        f.journal.clear()
    elif problem == "hash":
        f.journal[0]["data_hash"] = "wrong"
    elif problem == "duplicate":
        f.journal.append(f.journal[0])
    elif problem == "unverified":
        f.termination.step.return_value["inputs"] = {}
    elif problem == "operation":
        f.row["state"] = "waiting"
    elif problem == "bad_intent":
        f.inputs.source["data_hash"] = "wrong"
    if problem == "legacy":
        worker.run(identifier)
    else:
        with pytest.raises(ValueError, match="OCI_TERMINATION_CLEANUP_"):
            worker.run(identifier)
    f.vault.terminated_secret.assert_not_called()
    f.vault.schedule_terminated_secret.assert_not_called()


# Initiation schedules from the OCI start timestamp with no early provider call.
def test_cleanup_queue_retains_provider_start(follow_up):
    f = follow_up
    f.journal.clear()
    start = NOW - timedelta(minutes=2)
    f.worker.enqueue(f.connection, f.row, NOW, start)
    payload = json.loads(json.dumps(f.journal[0]["data"]))
    assert (
        cleanup.CleanupEvidence.model_validate_json(json.dumps(payload)).due
        == start + cleanup.TENANCY_RETENTION
    )
    f.termination.enqueuer.enqueue.assert_called_once_with(
        f.connection,
        f.target.operation_id,
        deduplicate=True,
        delay_seconds=int((cleanup.TENANCY_RETENTION - timedelta(minutes=2)).total_seconds()),
    )
    f.vault.terminated_secret.assert_not_called()


# Vault propagation can exhaust without sending again or starting the other secret prematurely.
def test_cleanup_holds_when_an_uncertain_schedule_never_appears(follow_up):
    f = follow_up
    identifier = f.target.operation_id
    f.vault.terminated_secret.return_value = NS(
        data=NS(lifecycle_state="ACTIVE", time_of_deletion=None),
    )

    # Test the durable send fence with no provider response or confirmed schedule.
    def send(reference, response, at, *, before_send):
        before_send()
        raise VaultMutationUncertain("synthetic")

    f.vault.schedule_terminated_secret.side_effect = send
    f.worker.run(identifier)
    f.termination.clock.return_value = NOW + cleanup.SCHEDULE_POLL
    f.worker.run(identifier)
    f.termination.clock.return_value = NOW + cleanup.SCHEDULE_LIMIT
    f.worker.run(identifier)
    journal = f.worker.events(f.connection, identifier)
    assert (cleanup.REVIEW, None) in journal
    f.vault.schedule_terminated_secret.assert_called_once()
    assert (cleanup.SCHEDULED, f.references[0]) not in journal
    assert (cleanup.SENT, f.references[1]) not in journal
