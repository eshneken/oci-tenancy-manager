"""Exercise replacement admission, scoped publication and worker replay without cloud access."""

import json
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_automation_recovery import recovery_case

from otm.auth.service import SessionFailure
from otm.operations.contracts import ActorIdentity, IntentEventData, canonical_hash
from otm.providers.automation_replacement_oci import AutomationReplacementProof
from otm.storage.admission import RequestConflict
from otm.storage.organization import OrganizationConflict
from otm.tenancies.automation_recovery import AutomationReplacementRequest
from otm.tenancies.automation_replacement_records import (
    cancel_delivery,
    effective_management,
    publish_replacement,
    scheduled_rotation,
)
from otm.tenancies.automation_replacement_worker import AutomationReplacementWorker
from otm.tenancies.signing_key_contracts import SigningReplacementAuthority


# A real signed genesis and enrolled rotation supply the immutable inputs for every mock database.
def case(monkeypatch):
    c = recovery_case(monkeypatch)
    c.principal.actor = ActorIdentity(issuer="local", subject="admin")
    c.child["id"] = c.target.tenancy_id
    c.prior = IntentEventData.model_validate_json(json.dumps(c.tables["audit_event"][-1]["data"]))
    c.frozen = c.prior.model_copy(
        update={
            "actor": c.principal.actor,
            "intent": c.prior.intent.model_copy(
                update={
                    "phase": "replacement",
                    "due_at": None,
                    "replacement": SigningReplacementAuthority(
                        user_ocid="ocid1.user.oc1..replacement",
                        session_id=c.principal.session.id,
                        rotation_id=c.head["rotation_operation_id"],
                        tenancy_revision=c.child["revision"],
                    ),
                }
            ),
        }
    )
    c.subject = c.genesis.signer.subject.model_copy(
        update={
            "user_ocid": c.frozen.intent.replacement.user_ocid,
            "scim_id": "f" * 32,
            "external_id": "manual-replacement",
        }
    )
    c.proof = AutomationReplacementProof(
        prior=c.key,
        user=c.subject,
        external_id=None,
        root_policy_ocid="ocid1.policy.oc1..sample",
        group=c.genesis.signer.group.model_copy(update={"subject": c.subject}),
        role=c.genesis.signer.role.model_copy(update={"subject": c.subject}),
    )
    c.row = {"id": uuid4(), "state": "queued", "workspace_id": c.target.workspace_id}
    c.db = Mock()
    c.worker = AutomationReplacementWorker(
        NS(
            locked=Mock(return_value=(c.row, c.frozen, c.child, c.head)),
            engine=NS(begin=lambda: nullcontext(c.db)),
            enqueuer=NS(queue="test"),
        ),
        c.runtime,
    )
    return c


# Resolve an exact actor-scoped replay before checking potentially changed custody.
@pytest.mark.parametrize("state", ["new", "replay", "collision", "changed", "schedule_changed"])
def test_replacement_admission(monkeypatch, state):
    c = case(monkeypatch)
    digest = c.service.context(c.principal, c.child["id"])[-1]
    command = AutomationReplacementRequest(
        client_request_key=uuid4(),
        acknowledged=True,
        user_ocid=c.subject.user_ocid,
        preview_hash=digest if state != "changed" else "a" * 64,
    )
    db = c.connection
    original_execute = db.execute.side_effect
    replay = {
        "id": c.row["id"],
        "request_digest": canonical_hash(
            {"tenancy_id": str(c.child["id"]), **command.model_dump(mode="json")}
        )
        if state == "replay"
        else "changed",
        "state": "succeeded",
        "kind": "signing_key",
        "accepted_at": c.runtime.clock(),
    }

    # Only the replay query is replaced; all ordinary source lookups use actual fixture records.
    def execute(stmt):
        if "client_request_key_1" in stmt.compile().params:
            return NS(
                mappings=lambda: NS(
                    one_or_none=lambda: replay if state in {"replay", "collision"} else None
                )
            )
        return original_execute(stmt)

    db.execute.side_effect = execute
    base = "otm.tenancies.automation_recovery."
    monkeypatch.setattr(base + "require_published_baseline", Mock())
    monkeypatch.setattr(
        base + "scheduled_rotation",
        Mock(
            return_value=c.prior
            if state != "schedule_changed"
            else c.prior.model_copy(
                update={"intent": c.prior.intent.model_copy(update={"old": None})}
            )
        ),
    )
    admit = Mock(return_value=c.row["id"])
    monkeypatch.setattr(base + "admit", admit)
    if state in {"collision", "changed", "schedule_changed"}:
        with pytest.raises((OrganizationConflict, RequestConflict)):
            c.service.start_replacement(c.principal, c.child["id"], command)
    else:
        assert (
            c.service.start_replacement(c.principal, c.child["id"], command).operation_id
            == c.row["id"]
        )
    assert admit.call_count == int(state == "new")


# Verify that authentic scheduled intent, native cancellation and worker evidence stay exact.
@pytest.mark.parametrize("damage", [None, "missing", "digest", "claimed", "cancel_failed"])
def test_rotation_predecessor(monkeypatch, damage):
    c = case(monkeypatch)
    event = dict(c.tables["audit_event"][-1])
    if damage == "digest":
        event["data_hash"] = "changed"
    c.db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        None
        if damage == "missing"
        else {"current_intent_event_id": event["id"], "current_intent_revision": 1}
    )
    c.db.execute.return_value.mappings.return_value.one.return_value = event
    if damage in {"missing", "digest"}:
        with pytest.raises(ValueError):
            scheduled_rotation(
                c.db, c.target.workspace_id, c.head["rotation_operation_id"], lock=True
            )
        return
    assert (
        scheduled_rotation(c.db, c.target.workspace_id, c.head["rotation_operation_id"]) == c.prior
    )
    c.db.execute.return_value.all.return_value = [
        NS(id=42, status="doing" if damage == "claimed" else "todo")
    ]
    c.db.scalar.return_value = 43 if damage == "cancel_failed" else 42
    if damage:
        with pytest.raises(OrganizationConflict):
            cancel_delivery(c.db, c.head["rotation_operation_id"], "test")
    else:
        cancel_delivery(c.db, c.head["rotation_operation_id"], "test")


# Validate every persisted pointer and reject tampered provenance before enabling a new signer.
@pytest.mark.parametrize("damage", [None, "digest", "binding", "genesis"])
def test_replacement_publication(monkeypatch, damage):
    c = case(monkeypatch)
    admit = Mock(return_value=uuid4())
    monkeypatch.setattr("otm.tenancies.automation_replacement_records.admit", admit)
    publish_replacement(
        c.db, c.row["id"], c.head, c.frozen, c.prior.intent, c.proof, c.runtime.clock(), Mock()
    )
    assert c.db.execute.call_count == 6
    successor = admit.call_args.args[1]
    assert successor.subject.provider_ocid == c.subject.user_ocid
    assert successor.old.retire_at == c.key.retire_at and successor.due_at == c.prior.intent.due_at
    assert successor.connection_revision == c.prior.intent.connection_revision + 1
    target = successor.subject
    event = c.db.execute.call_args_list[0].args[0].compile().params
    user = c.db.execute.call_args_list[2].args[0].compile().params
    event["data_hash"] = "changed" if damage == "digest" else event["data_hash"]
    if damage == "binding":
        user["provider_ocid"] = c.target.provider_ocid
    if damage == "genesis":
        event["data"] = {**event["data"], "registration_id": str(uuid4())}
        event["data_hash"] = canonical_hash(event["data"])
    c.db.execute.return_value.mappings.return_value.one.side_effect = [user, event]
    if damage:
        with pytest.raises(ValueError):
            effective_management(c.db, c.genesis, target.subject_binding_id)
    else:
        current = effective_management(c.db, c.genesis, target.subject_binding_id)
        assert current.automation_replacement.target == target
        assert current.signer.credential == c.genesis.signer.credential


# The durable job cannot use an expired/revoked or different initiating administrator session.
@pytest.mark.parametrize("damage", [None, "child", "session", "actor", "grant", "rotation"])
def test_replacement_worker_authority(monkeypatch, damage):
    c = case(monkeypatch)
    c.runtime.source = Mock(return_value=(c.genesis, c.head))
    grant = uuid4()
    session = {
        "issuer": "local",
        "subject": "other" if damage == "actor" else "admin",
        "entitlement_reference": str(grant),
        "entitlement_revision": uuid4(),
        "expires_at": c.runtime.clock() + timedelta(hours=1),
        "revoked_at": None,
        "last_seen_at": c.runtime.clock(),
        "idle_timeout_seconds": 100,
    }
    c.db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        None if damage == "session" else session
    )
    c.db.scalar.return_value = None if damage == "grant" else grant
    if damage == "child":
        c.child["revision"] += 1
    module = "otm.tenancies.automation_replacement_worker."
    prior = (
        c.prior
        if damage != "rotation"
        else c.prior.model_copy(
            update={"intent": c.prior.intent.model_copy(update={"connection_revision": 99})}
        )
    )
    monkeypatch.setattr(module + "scheduled_rotation", Mock(return_value=prior))
    if damage:
        with pytest.raises((SessionFailure, OrganizationConflict)):
            c.worker.authority(c.db, c.worker.signing.locked.return_value)
    else:
        assert c.worker.authority(c.db, c.worker.signing.locked.return_value) == (
            prior.intent,
            c.genesis,
        )


# Expired proof or late worker loss leaves every prior binding and delivery available.
@pytest.mark.parametrize("state", ["success", "failed", "expired", "terminal", "ordinary"])
def test_replacement_worker_delivery(monkeypatch, state):
    c = case(monkeypatch)
    c.worker.authority = Mock(return_value=(c.prior.intent, c.genesis))
    c.worker.finish = Mock()
    base = "otm.tenancies.automation_replacement_worker."
    cancel, publish = Mock(), Mock()
    monkeypatch.setattr(base + "cancel_delivery", cancel)
    monkeypatch.setattr(base + "publish_replacement", publish)
    if state == "terminal":
        c.row["state"] = "succeeded"
    if state == "ordinary":
        c.worker.signing.locked.return_value = (c.row, c.prior, c.child, c.head)
    now = c.runtime.clock()

    # The verification callback simulates elapsed time without sleeping or using OCI.
    def verify(runtime, genesis, prior, ocid, guard):
        assert ocid == c.subject.user_ocid
        guard()
        if state == "failed":
            raise ValueError("synthetic proof failure")
        if state == "expired":
            runtime.clock = Mock(return_value=now + timedelta(seconds=31))
        return c.proof

    monkeypatch.setattr(base + "verify_automation_replacement", verify)
    assert c.worker.run(c.row["id"]) == (state != "ordinary")
    assert publish.call_count == int(state == "success")
    if state in {"success", "expired", "failed"}:
        assert c.worker.finish.call_args.kwargs["succeeded"] == (state == "success")
    else:
        c.worker.finish.assert_not_called()


# Operation status exposes the validated worker summary without serializing custody or grant data.
def test_replacement_event_is_readable_and_redacted(monkeypatch):
    from otm.storage.operation_directory import SqlOperationDirectory

    c = case(monkeypatch)
    publish_replacement(
        c.db, c.row["id"], c.head, c.frozen, c.prior.intent, c.proof, c.runtime.clock(), Mock()
    )
    event = c.db.execute.call_args_list[2].args[0].compile().params
    directory = SqlOperationDirectory(c.engine)
    outcome = directory.event(event)
    assert outcome.summary == "Automation account replaced"
    assert c.key.version.secret_reference not in outcome.model_dump_json()
    assert c.subject.user_ocid not in outcome.model_dump_json()
    for corrupted in (
        {**event, "actor_subject": "otm-worker:oci-onboarding"},
        {**event, "actor_snapshot": {"kind": "worker", "subject": "oci-onboarding"}},
        {**event, "data_hash": "changed"},
    ):
        with pytest.raises(ValueError, match="INVALID_OPERATION_EVIDENCE"):
            directory.event(corrupted)
