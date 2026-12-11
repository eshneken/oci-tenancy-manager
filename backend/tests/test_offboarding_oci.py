"""Check OCI batch admission and review settlement independently of provider transport."""

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest

from otm.operations.contracts import ActorIdentity
from otm.storage.organization import OrganizationConflict
from otm.tenancies import offboarding_oci as offboard
from otm.tenancies.contracts import OrganizationAction, OrganizationContext

NOW = datetime(2026, 12, 11, tzinfo=UTC)
PARENT = "ocid1.tenancy.oc1..syntheticparent"


# Use stable synthetic identities and split registry state from provider and SQL test doubles.
@pytest.fixture
def case(monkeypatch):
    person = NS(id=uuid4(), email="a@example.test", full_name="Employee", known_manager=False)
    control = {"pending_operation_id": None, "directory_status": "included"}
    child_id, link_id = uuid4(), uuid4()
    link = {"id": link_id, "tenancy_id": child_id, "status": "active"}
    child = {
        "id": child_id,
        "status": "active",
        "operation_id": None,
        "provider_mode": "oci",
        "kind": "individual",
        "parent_tenancy_ocid": PARENT,
        "organization_id": "test",
        "tenancy_ocid": "ocid1.tenancy.oc1..syntheticchild",
    }
    state = NS(
        people={person.id: person},
        controls={person.id: control},
        workspace="test",
        supplied=set(),
        config=NS(policy=NS(root_email="root@example.test")),
        associations=Mock(return_value=(link,)),
        tenancies={child_id: child},
        head=NS(source_captured_at=NOW),
    )
    profile = NS(policy_revision=uuid4(), organization_id="test")
    workflow = Mock()
    workflow.profile.return_value = NS(oci=NS(tenancy_ocid=PARENT)), profile
    workflow._deletion_plan.return_value = (NS(person_was_manager=False),)
    connection, engine = Mock(), Mock()
    connection.execute.return_value.one.return_value = NS(
        id=uuid4(), authorization_revision=uuid4()
    )
    engine.begin.return_value = engine.connect.return_value = nullcontext(connection)
    authority = NS(engine=engine, clock=lambda: NOW, _locked=Mock(), workspace="test")
    principal = NS(actor=ActorIdentity(issuer="test", subject="admin"))
    monkeypatch.setattr(offboard, "require_published_baseline", Mock())
    monkeypatch.setattr(
        offboard, "association_view", Mock(return_value=NS(actions=("keep", "delete")))
    )
    monkeypatch.setattr(offboard, "registry_state", Mock(return_value=state))
    return NS(**locals())


# A stale or forged plan must fail without queueing any child action.
@pytest.mark.parametrize(
    "fault", ["absent_consent", "stale", "wrong_child", "missing_purge", "manager", "shared"]
)
def test_rejects_unreviewed_association(case, fault):
    if fault == "wrong_child":
        case.child["parent_tenancy_ocid"] = case.child["tenancy_ocid"]
    if fault == "manager":
        case.workflow._deletion_plan.return_value[0].person_was_manager = True
    if fault == "shared":
        case.child["kind"] = "shared"
    request = OrganizationAction(
        action="offboard_person",
        person_id=case.person.id,
        client_request_key=uuid4(),
        context=OrganizationContext(
            applied_version_id=uuid4(),
            proposed_version_id=uuid4(),
            configuration_id=uuid4(),
            registry_revision=1,
        ),
        plan=() if fault == "stale" else ({"association_id": case.link_id, "action": "delete"},),
        confirm_destructive=fault != "absent_consent",
        confirm_oci_user_purge=None if fault == "missing_purge" else True,
    )
    with pytest.raises(OrganizationConflict):
        offboard.admit_offboarding(
            case.workflow, case.connection, case.state, request, case.person, case.principal, NOW
        )
    case.workflow.enqueuer.enqueue.assert_not_called()
    case.workflow._admit.assert_not_called()


# The original exact child request and the parent share admission and queue ownership.
@pytest.mark.parametrize("choice", ["keep", "delete", "transfer"])
def test_offboarding_admission(case, choice):
    case.monkeypatch.setattr(
        offboard, "association_view", Mock(return_value=NS(actions=("keep", "delete", "transfer")))
    )
    transfer = (
        {"recipient_person_id": uuid4(), "former_owner_disposition": "keep_member"}
        if choice == "transfer"
        else {}
    )
    request = OrganizationAction(
        action="offboard_person",
        person_id=case.person.id,
        client_request_key=uuid4(),
        context=OrganizationContext(
            applied_version_id=uuid4(),
            proposed_version_id=uuid4(),
            configuration_id=uuid4(),
            registry_revision=1,
        ),
        plan=({"association_id": case.link_id, "action": choice, **transfer},),
        confirm_destructive=True,
        confirm_oci_user_purge=True,
    )
    accepted = offboard.admit_offboarding(
        case.workflow, case.connection, case.state, request, case.person, case.principal, NOW
    )
    case.workflow.enqueuer.enqueue.assert_called_once_with(case.connection, accepted.operation_id)
    if choice == "keep":
        case.workflow._admit.assert_not_called()
    else:
        assert case.workflow._admit.call_args.kwargs["offboarding_parent"] == accepted.operation_id
        assert case.workflow._admit.call_args.args[2].action == (
            "transfer_owner" if transfer else "delete_tenancy"
        )
    assert accepted.provider_mode == "oci"


# A mixed outcome never dispatches provider work again, and only a verified set closes review.
@pytest.mark.parametrize(
    ("child_state", "effect", "expected"),
    [
        ("waiting", "unknown", "waiting"),
        ("needs_attention", "unknown", "needs_attention"),
        ("failed", "none", "failed"),
        ("succeeded", "known", "succeeded"),
        ("succeeded", "none", "failed"),
    ],
)
def test_offboarding_preserves_partially_completed_children(case, child_state, effect, expected):
    parent_id, first, second = uuid4(), uuid4(), uuid4()
    parent = {
        "id": parent_id,
        "workspace_id": "test",
        "state": "queued",
        "stage": "",
        "effect_knowledge": "none",
        "revision": 1,
    }
    first_outcome = {"id": first, "state": "succeeded", "effect_knowledge": "known"}
    second_outcome = {"id": second, "state": child_state, "effect_knowledge": effect}
    case.control["pending_operation_id"] = parent_id
    case.state.associations.return_value = ()
    case.authority._locked.return_value = parent
    results = case.connection.execute.return_value.mappings.return_value
    results.all.return_value = [first_outcome, second_outcome]
    results.one_or_none.return_value = parent
    case.connection.scalar.return_value = uuid4() if effect != "none" else None
    frozen = NS(
        intent=NS(
            oci_offboarding_children=(first, second),
            oci_offboarding_retained=(),
            target=NS(person_id=case.person.id),
            action="offboard_person",
            policy_revision=case.profile.policy_revision,
            organization_id="test",
            parent_tenancy_ocid=PARENT,
        )
    )
    case.monkeypatch.setattr(
        offboard,
        "load_intent",
        lambda _db, row, **_: (
            frozen if row is parent else NS(intent=NS(oci_offboarding_parent=parent_id))
        ),
    )
    case.monkeypatch.setattr(
        offboard, "execution_authority", Mock(return_value=(uuid4(), uuid4(), case.principal.actor))
    )
    case.monkeypatch.setattr(offboard, "add_change", Mock())
    worker = offboard.OciOffboardingWorker(case.authority, case.workflow)
    assert worker.locate(parent_id) is frozen.intent
    worker.run(parent_id)
    written = case.connection.execute.call_args.args[0].compile().params
    assert written["state"] == expected
    case.workflow._admit.assert_not_called()
    assert case.workflow._close_related.call_count == int(expected == "succeeded")
    assert case.workflow.enqueuer.enqueue.call_count == int(expected == "waiting")
    if expected == "succeeded":
        parent["state"] = "succeeded"
        calls = case.connection.execute.call_count
        worker.run(parent_id)
        assert case.connection.execute.call_count == calls


# Provider dispatch stops when the parent linkage is missing or positive intake returns.
def test_dispatch_rechecks_parent_and_employee(case):
    parent, child = uuid4(), uuid4()
    case.control["pending_operation_id"] = parent
    intent = NS(oci_offboarding_parent=parent, target=NS(person_id=case.person.id))
    case.connection.scalar.return_value = parent
    offboard.require_offboarding_child(case.connection, case.state, intent, child)
    case.connection.scalar.return_value = None
    with pytest.raises(OrganizationConflict, match="OCI_OFFBOARDING_CHILD_CHANGED"):
        offboard.require_offboarding_child(case.connection, case.state, intent, child)
    case.state.supplied.add(case.person.email)
    with pytest.raises(OrganizationConflict, match="OCI_OFFBOARDING_CONTEXT_CHANGED"):
        offboard.require_offboarding_child(case.connection, case.state, intent, child)


# A forged or missing child record cannot cause directory publication or release reservations.
def test_missing_child_leaves_reservation_intact(case):
    parent = uuid4()
    case.authority._locked.return_value = {"id": parent, "state": "queued", "workspace_id": "test"}
    case.connection.execute.return_value.mappings.return_value.all.return_value = []
    case.monkeypatch.setattr(
        offboard,
        "load_intent",
        Mock(return_value=NS(intent=NS(oci_offboarding_children=(uuid4(),)))),
    )
    worker = offboard.OciOffboardingWorker(case.authority, case.workflow)
    with pytest.raises(ValueError, match="OCI_OFFBOARDING_CHILD_CHANGED"):
        worker.run(parent)
    case.workflow._close_related.assert_not_called()
    assert case.connection.execute.call_count == 1


# Configuration changes and lost authority both prevent final directory offboarding.
@pytest.mark.parametrize("revoked", [False, True])
def test_settlement_rechecks_frozen_authority(case, revoked):
    frozen = NS(
        intent=NS(
            policy_revision=uuid4(),
            organization_id="test",
            parent_tenancy_ocid=PARENT,
        )
    )
    authority = Mock(return_value=(uuid4(), uuid4(), case.principal.actor))
    if revoked:
        authority.side_effect = ValueError("revoked")
    case.monkeypatch.setattr(offboard, "execution_authority", authority)
    worker = offboard.OciOffboardingWorker(case.authority, case.workflow)
    assert not worker.allowed_to_settle(case.connection, {"workspace_id": "test"}, frozen)
    case.connection.scalar.assert_not_called()
