"""Claim-once creation, authority rechecks, immutable receipts and late-result fencing."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from test_baseline_authoring import row as baseline_row
from test_baseline_publication import published_row

from otm.configuration.service import draft_view
from otm.email_policy import EmailContacts, MailPolicy
from otm.operations.contracts import ActorIdentity, IntentEventData, canonical_hash
from otm.providers.creation_contracts import ChildCreationRequest, ChildCreationSubmission
from otm.providers.creation_oci import ChildCreationBlocked, ChildCreationNameTaken
from otm.tenancies.contracts import LifecycleTarget, OrganizationIntent
from otm.tenancies.creation_contracts import OciCreationEvidence
from otm.tenancies.creation_dispatch import OciCreationDispatch


# Construct closed OCI intent and isolated transaction doubles; no OCI or local application is used.
def creation_case():
    identifier, event_id = UUID(int=1), UUID(int=2)
    actor = ActorIdentity(
        issuer="urn:synthetic", subject="operator", display_name="Synthetic operator"
    )
    baseline = draft_view(
        published_row(baseline_row(), SimpleNamespace(actor=actor), publication_mode="oci")
    )
    mail = MailPolicy(environment="local", email_override="capture@example.test")
    contacts = EmailContacts(
        activation=mail.route("operator@example.test"), owner=mail.route("owner@example.test")
    )
    request = ChildCreationRequest(
        request_key=identifier,
        name="otmsynthetic",
        home_region="us-ashburn-1",
        activation=contacts.activation,
    )
    intent = OrganizationIntent(
        workspace_id="synthetic",
        policy_revision=UUID(int=3),
        organization_id="synthetic-org",
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
        administrator_id=UUID(int=4),
        authorization_revision=UUID(int=5),
        action="create_tenancy",
        target=LifecycleTarget(person_id=UUID(int=6), display_name="Synthetic owner"),
        person_was_absent=False,
        person_was_manager=False,
        pending_tenancy_id=UUID(int=7),
        pending_association_id=UUID(int=8),
        onboarding_version=5,
        oci_billing_currency="USD",
        oci_resource_environment="development",
        oci_creation_request=request,
        baseline=baseline,
        email_contacts=contacts,
        name=request.name,
        home_region=request.home_region,
    )
    frozen = IntentEventData(intent=intent, actor=actor)
    row = {
        "id": identifier,
        "workspace_id": "synthetic",
        "state": "queued",
        "stage": "Queued",
        "revision": 1,
        "effect_knowledge": "none",
        "current_intent_revision": 1,
        "current_intent_event_id": event_id,
        "initiating_actor_subject": actor.key,
        "responsible_actor_subject": actor.key,
    }
    event = {
        "data": frozen.model_dump(mode="json"),
        "data_hash": canonical_hash(frozen.model_dump(mode="json")),
    }
    grant = {
        "status": "active",
        "authorization_revision": intent.authorization_revision,
        "issuer": actor.issuer,
        "subject": actor.subject,
    }
    c = SimpleNamespace(
        identifier=identifier,
        intent=intent,
        row=row,
        event=event,
        grant=grant,
        actor=actor,
        in_transaction=False,
    )
    c.connection = Mock()
    c.engine = Mock()

    # A provider call may inspect this flag to prove every database context has exited.
    @contextmanager
    def transaction():
        assert not c.in_transaction
        c.in_transaction = True
        try:
            yield c.connection
        finally:
            c.in_transaction = False

    c.engine.begin.side_effect = transaction
    c.policy = Mock()
    c.facade, c.discovery, c.requests = Mock(), Mock(), Mock()
    c.worker = OciCreationDispatch(
        c.engine,
        "synthetic",
        lambda: datetime(2026, 11, 30, tzinfo=UTC),
        c.policy,
        c.facade,
        c.discovery,
        c.requests,
    )
    return c


# SQL result doubles keep the actual select/update statements inspectable in every unit scenario.
def result(value):
    return Mock(
        mappings=Mock(
            return_value=Mock(one=Mock(return_value=value), one_or_none=Mock(return_value=value))
        )
    )


# Recover the actual inserted step/evidence payload rather than duplicating its producer logic.
def claimed_case():
    c = creation_case()
    c.connection.execute.return_value = result(None)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "_intent", return_value=c.intent),
        patch.object(c.worker, "_bootstrap_ready"),
    ):
        c.claim = c.worker.claim(c.identifier)
    statements = [call.args[0] for call in c.connection.execute.call_args_list]
    c.step = next(
        statement.compile().params
        for statement in statements
        if statement.is_insert and statement.table.name == "otm_operation_step"
    )
    c.row.update(state="running", stage="Create OCI tenancy", revision=2)
    c.evidence = OciCreationEvidence.model_validate_json(json.dumps(c.step["last_outcome"]))
    return c


# Only the exact original actor/grant and published pin can authorize this OCI protocol.
@pytest.mark.parametrize("damage", [None, "hash", "scope", "request", "grant", "pin"])
def test_frozen_intent_authority(damage):
    c = creation_case()
    if damage == "hash":
        c.event["data_hash"] = "0" * 64
    elif damage == "scope":
        c.row["initiating_actor_subject"] = "foreign"
    elif damage == "request":
        c.event["data"]["intent"]["oci_creation_request"]["request_key"] = str(UUID(int=9))
        c.event["data_hash"] = canonical_hash(c.event["data"])
    elif damage == "grant":
        c.grant["status"] = "revoked"
    c.connection.execute.side_effect = [result(c.event), result(c.grant)]
    with (
        patch(
            "otm.tenancies.creation_dispatch.execution_authority",
            return_value=(c.intent.administrator_id, c.intent.authorization_revision, c.actor),
        ),
        patch(
            "otm.configuration.service.published_baseline",
            return_value=None if damage == "pin" else c.intent.baseline,
        ),
    ):
        if damage is None:
            assert c.worker._intent(c.connection, c.row) == c.intent
            c.policy.assert_called_once_with(c.connection, c.intent, writing=True)
        else:
            with pytest.raises(ChildCreationBlocked):
                c.worker._intent(c.connection, c.row)
            c.policy.assert_not_called()


# Claiming writes Unknown before any SDK call and never scopes the duplicate fence to one revision.
def test_claim_once_and_no_create_inside_transaction():
    c = claimed_case()
    assert c.claim.operation_revision == 2 and c.step["effect_knowledge"] == "unknown"
    assert c.step["inputs"] == {"request_key": str(c.identifier)}
    assert c.evidence.safe_code == "OCI_CREATE_DISPATCHED"
    c.facade.submit.assert_not_called()
    c.connection.execute.reset_mock()
    c.connection.execute.return_value = result(c.step)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "_intent", return_value=c.intent),
    ):
        assert c.worker.claim(c.identifier) is None
    lookup = c.connection.execute.call_args.args[0]
    assert "intent_revision =" not in str(lookup)
    c.row["state"] = "cancelled"
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "_intent", return_value=c.intent),
    ):
        assert c.worker.claim(c.identifier) is None


# Retain late receipts without reviving cancelled or independently advanced work.
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("outcome", ["accepted", "unknown", "not_sent", "name_taken"])
def test_receipt_projection_fence(late, outcome):
    c = claimed_case()
    if late:
        c.row.update(state="cancelled", revision=3)
    submission = (
        ChildCreationSubmission(request_key=c.identifier, work_request_id="synthetic-work")
        if outcome == "accepted"
        else None
    )
    c.connection.execute.reset_mock()
    c.connection.execute.return_value = result(c.step)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "step_evidence", return_value=c.evidence),
        patch.object(c.worker, "release_rejected_name") as release,
        patch(
            "otm.tenancies.creation_dispatch.load_intent",
            return_value=SimpleNamespace(intent=c.intent),
        ),
    ):
        c.worker.publish(
            c.claim, submission, not_sent=outcome == "not_sent", name_taken=outcome == "name_taken"
        )
        assert release.call_count == int(outcome == "name_taken" and not late)
    statements = [call.args[0] for call in c.connection.execute.call_args_list]
    assert sum(s.is_insert and s.table.name == "audit_event" for s in statements) == 1
    assert sum(s.is_update and s.table.name == "otm_operation" for s in statements) == (
        0 if late else 1
    )
    update = next(
        s.compile().params
        for s in statements
        if s.is_update and s.table.name == "otm_operation_step"
    )
    assert update["effect_knowledge"] == (
        "none" if outcome in {"not_sent", "name_taken"} else "unknown"
    )


# Reject changed attempts, state and receipts before publishing a projection.
@pytest.mark.parametrize("damage", ["missing", "attempt", "state", "key", "pair"])
def test_foreign_publish_is_rejected(damage):
    c = claimed_case()
    submission = ChildCreationSubmission(
        request_key=UUID(int=9) if damage == "key" else c.identifier,
        work_request_id="synthetic-work",
    )
    if damage == "attempt":
        c.step["current_attempt_id"] = UUID(int=9)
    elif damage == "state":
        c.step["state"] = "verified"
    c.connection.execute.return_value = result(None if damage == "missing" else c.step)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "step_evidence", return_value=c.evidence),
    ):
        with pytest.raises(ChildCreationBlocked):
            c.worker.publish(c.claim, submission, not_sent=damage == "pair")


# Recheck authority after preflight and refuse changed targets or intervening state.
@pytest.mark.parametrize(
    "damage", [None, "revision", "attempt", "parent", "organization", "projection"]
)
def test_before_send_rechecks_claim(damage):
    c = claimed_case()
    snapshot = SimpleNamespace(
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid, organization_id=c.intent.organization_id
    )
    if damage == "revision":
        c.row["revision"] = 3
    elif damage == "attempt":
        c.step["current_attempt_id"] = UUID(int=9)
    elif damage == "parent":
        snapshot.parent_tenancy_ocid = "foreign"
    elif damage == "organization":
        snapshot.organization_id = "foreign"
    elif damage == "projection":
        c.step["effect_knowledge"] = "none"
    c.connection.execute.return_value = result(c.step)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "_intent", return_value=c.intent),
        patch.object(c.worker, "step_evidence", return_value=c.evidence),
    ):
        if damage is None:
            c.worker.before_send(c.claim, snapshot)
        else:
            with pytest.raises(ChildCreationBlocked):
                c.worker.before_send(c.claim, snapshot)
    assert not c.in_transaction


# Dispatch outside transactions and distinguish preflight failure from uncertain effects.
@pytest.mark.parametrize(
    "outcome", ["accepted", "preflight", "unknown", "duplicate", "name_taken", "preflight_name"]
)
def test_run_egress_and_failure_order(outcome):
    c = claimed_case()
    submission = ChildCreationSubmission(request_key=c.identifier, work_request_id="synthetic-work")

    # Simulate external SDK egress only after the caller's durable claim has committed.
    def submit(request, *, before_send):
        assert not c.in_transaction
        before_send(SimpleNamespace())
        if outcome == "preflight":
            raise ChildCreationBlocked("CHILD_CREATION_PREFLIGHT_FAILED")
        if outcome == "unknown":
            raise TimeoutError("private-provider-details")
        if outcome in {"name_taken", "preflight_name"}:
            raise ChildCreationNameTaken(not_sent=outcome == "preflight_name")
        return submission

    c.facade.submit.side_effect = submit
    with (
        patch.object(c.worker, "claim", return_value=None if outcome == "duplicate" else c.claim),
        patch.object(c.worker, "before_send") as gate,
        patch.object(c.worker, "publish") as publish,
    ):
        c.worker.run(c.identifier)
        if outcome == "duplicate":
            c.facade.submit.assert_not_called()
            publish.assert_not_called()
        else:
            gate.assert_called_once()
            if outcome == "preflight":
                publish.assert_called_once_with(c.claim, None, not_sent=True)
            elif outcome == "unknown":
                publish.assert_called_once_with(c.claim, None)
            elif outcome in {"name_taken", "preflight_name"}:
                publish.assert_called_once_with(
                    c.claim, None, not_sent=outcome == "preflight_name", name_taken=True
                )
            else:
                publish.assert_called_once_with(c.claim, submission)


# Read-only reconciliation cannot send a create and carries the original immutable parent binding.
def test_observe_uses_retained_receipt_only():
    c = claimed_case()
    accepted = OciCreationEvidence(
        safe_code="OCI_CREATE_ACCEPTED",
        request_key=c.identifier,
        attempt_id=c.claim.attempt_id,
        submission=ChildCreationSubmission(
            request_key=c.identifier, work_request_id="synthetic-work"
        ),
    )
    c.connection.execute.return_value = result(c.step)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "_intent", return_value=c.intent) as authority,
        patch.object(c.worker, "step_evidence", return_value=accepted),
        patch(
            "otm.tenancies.creation_dispatch.observe_created_child", return_value="bound"
        ) as observe,
    ):
        assert c.worker.observe(c.identifier) == "bound"
        authority.assert_called_once_with(c.connection, c.row, writing=False)
        assert observe.call_args.kwargs == {
            "expected_parent": c.intent.parent_tenancy_ocid,
            "expected_organization": c.intent.organization_id,
        }
        assert not c.in_transaction
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "_intent", return_value=c.intent),
        patch.object(c.worker, "step_evidence", return_value=c.evidence),
    ):
        with pytest.raises(ChildCreationBlocked):
            c.worker.observe(c.identifier)
    c.facade.submit.assert_not_called()


# Database lock acquisition follows the revocation anchor, workspace and exact operation order.
@pytest.mark.parametrize("anchor", [False, True])
def test_locked_scope_order(anchor):
    c = creation_case()
    c.connection.scalar.return_value = UUID(int=9) if anchor else None
    c.connection.execute.side_effect = [Mock(one=Mock(return_value=("synthetic",))), result(c.row)]
    with patch("otm.tenancies.creation_dispatch.require_transaction") as transaction:
        if anchor:
            assert c.worker._locked(c.connection, c.identifier) == c.row
        else:
            with pytest.raises(ChildCreationBlocked):
                c.worker._locked(c.connection, c.identifier)
        transaction.assert_called_once_with(c.connection)
    if anchor:
        assert all(
            "FOR UPDATE" in str(call.args[0]) for call in c.connection.execute.call_args_list
        )
    else:
        c.connection.execute.assert_not_called()


# Mutable step outcomes cannot replace their exact immutable evidence or worker identity.
@pytest.mark.parametrize("damage", [None, "hash", "data", "actor", "contract", "inputs", "attempt"])
def test_step_evidence_scope(damage):
    c = claimed_case()
    record = {
        "data": dict(c.step["last_outcome"]),
        "data_hash": canonical_hash(c.step["last_outcome"]),
        "actor_subject": "otm-worker:oci-onboarding",
        "actor_snapshot": {"kind": "worker", "subject": "oci-onboarding"},
    }
    if damage == "hash":
        record["data_hash"] = "0" * 64
    elif damage == "data":
        c.step["last_outcome"] = {}
    elif damage == "actor":
        record["actor_subject"] = "foreign"
    elif damage == "contract":
        c.step["contract_version"] = "other"
    elif damage == "inputs":
        c.step["inputs"] = {"request_key": str(UUID(int=9))}
    elif damage == "attempt":
        c.step["current_attempt_id"] = UUID(int=9)
    c.connection.execute.return_value = result(record)
    if damage is None:
        assert c.worker.step_evidence(c.connection, c.step) == c.evidence
    else:
        with pytest.raises(ChildCreationBlocked):
            c.worker.step_evidence(c.connection, c.step)


# Replayed result publication is an idempotent read of the original receipt, never a second outcome.
def test_duplicate_receipt_publication():
    c = claimed_case()
    accepted = OciCreationEvidence(
        safe_code="OCI_CREATE_ACCEPTED",
        request_key=c.identifier,
        attempt_id=c.claim.attempt_id,
        submission=ChildCreationSubmission(
            request_key=c.identifier, work_request_id="synthetic-work"
        ),
    )
    c.connection.execute.return_value = result(c.step)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "step_evidence", return_value=accepted),
        patch.object(c.worker, "_audit") as audit,
    ):
        c.worker.publish(c.claim, accepted.submission)
        audit.assert_not_called()


# Separate OCI intent validation cannot be opted into by old simulated contracts or missing pins.
@pytest.mark.parametrize("damage", ["request", "baseline", "target", "marker"])
def test_oci_intent_opt_in_is_closed(damage):
    c = creation_case()
    values = c.intent.model_dump()
    if damage == "request":
        values["oci_creation_request"] = None
    elif damage == "baseline":
        values["baseline"] = None
    elif damage == "target":
        values["target"] = {
            **c.intent.target.model_dump(),
            "tenancy_ocid": c.intent.parent_tenancy_ocid,
        }
    else:
        values["onboarding_version"] = None
    with pytest.raises(ValueError):
        OrganizationIntent.model_validate(values)


# Creation cannot claim unresolved, absent or forged custody even when the operation is active.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "absent",
        "pending",
        "state",
        "effect",
        "hash",
        "actor",
        "inputs",
        "attempt",
        "protocol",
    ],
)
def test_creation_requires_authenticated_bootstrap_custody(damage):
    from test_bootstrap_oci import bootstrap_case

    c = bootstrap_case()
    c.preparer.run(c.identifier)
    if damage == "absent":
        c.step = None
    elif damage == "pending":
        c.step["last_outcome"]["safe_code"] = "OCI_BOOTSTRAP_READBACK_PENDING"
    elif damage == "state":
        c.step["state"] = "running"
    elif damage == "effect":
        c.step["effect_knowledge"] = "unknown"
    elif damage == "hash":
        c.events[c.step["evidence_event_id"]]["data_hash"] = "wrong"
    elif damage == "actor":
        c.events[c.step["evidence_event_id"]]["actor_subject"] = "foreign"
    elif damage == "inputs":
        c.step["inputs"] = {}
    elif damage == "attempt":
        c.step["current_attempt_id"] = UUID(int=55)
    elif damage == "protocol":
        c.step["contract_version"] = "foreign"
    if damage is None:
        c.worker._bootstrap_ready(c.connection, c.identifier)
    else:
        with pytest.raises((ChildCreationBlocked, ValueError)):
            c.worker._bootstrap_ready(c.connection, c.identifier)
    c.facade.submit.assert_not_called()


# Failing the prerequisite before insertion leaves no child dispatch or external request behind.
def test_claim_checks_bootstrap_before_persisting_child():
    c = creation_case()
    c.connection.execute.return_value = result(None)
    with (
        patch.object(c.worker, "_locked", return_value=c.row),
        patch.object(c.worker, "_intent", return_value=c.intent),
    ):
        with pytest.raises(ChildCreationBlocked, match="OCI_BOOTSTRAP_NOT_VERIFIED"):
            c.worker.claim(c.identifier)
    assert not any(call.args[0].is_insert for call in c.connection.execute.call_args_list)
    c.facade.submit.assert_not_called()


# Reservation release cannot affect another request, a registered child or an unrelated review.
@pytest.mark.parametrize("damage", [None, "child", "reservation"])
def test_name_rejection_releases_only_bound_person_and_reviews(damage):
    c = claimed_case()
    c.connection.execute.reset_mock()
    c.connection.scalar.return_value = UUID(int=90) if damage == "child" else None
    c.connection.execute.return_value = SimpleNamespace(
        rowcount=0 if damage == "reservation" else 1
    )
    person = c.intent.target.person_id
    reviews = [
        {
            "id": UUID(int=91),
            "operation_id": c.identifier,
            "category": "actionable",
            "kind": "TENANCY_SETUP_REVIEW",
            "person_id": person,
        },
        {
            "id": UUID(int=92),
            "operation_id": c.identifier,
            "category": "actionable",
            "kind": "OTHER",
            "person_id": UUID(int=93),
        },
        {"id": UUID(int=94), "operation_id": UUID(int=95), "category": "actionable"},
    ]
    state = SimpleNamespace(
        reviews=reviews,
        people={person: SimpleNamespace(email="owner@example.test")},
        supplied={"owner@example.test"},
    )
    with (
        patch(
            "otm.tenancies.creation_dispatch.load_intent",
            return_value=SimpleNamespace(intent=c.intent),
        ),
        patch("otm.tenancies.creation_dispatch.registry_state", return_value=state),
    ):
        if damage:
            with pytest.raises(
                ChildCreationBlocked,
                match="RESULT_CHANGED" if damage == "child" else "RESERVATION_CHANGED",
            ):
                c.worker.release_rejected_name(c.connection, c.row)
        else:
            c.worker.release_rejected_name(c.connection, c.row)
    statements = [call.args[0] for call in c.connection.execute.call_args_list]
    if damage == "child":
        assert not statements
    elif damage is None:
        assert [s.table.name for s in statements] == [
            "org_person",
            "org_recommendation",
            "org_workspace",
        ]
        assert statements[0].compile().params["setup_required"] is True
        assert statements[1].compile().params["operation_id"] is None


# Rejection flags never alter old serialization or permit contradictory result bindings.
@pytest.mark.parametrize(
    "code,flag,valid",
    [
        ("OCI_CREATE_NAME_TAKEN", False, True),
        ("OCI_CREATE_NAME_TAKEN", True, True),
        ("OCI_CREATE_NAME_TAKEN", None, False),
        ("OCI_CREATE_UNCERTAIN", False, False),
        ("OCI_CREATE_UNCERTAIN", None, True),
    ],
)
def test_creation_name_disposition_contract(code, flag, valid):
    payload = dict(
        safe_code=code, request_key=UUID(int=1), attempt_id=UUID(int=2), rejection_not_sent=flag
    )
    if not valid:
        with pytest.raises(ValueError):
            OciCreationEvidence(**payload)
    else:
        evidence = OciCreationEvidence(**payload).model_dump(mode="json")
        assert ("rejection_not_sent" in evidence) == (flag is not None)
