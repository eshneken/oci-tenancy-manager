"""Worker deliveries stop at human boundaries and preserve accepted receipts on read errors."""

import json
from datetime import timedelta
from functools import partial
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from test_bootstrap_oci import bootstrap_case
from test_creation_dispatch import result

from otm.operations.contracts import canonical_hash
from otm.storage.organization import OrganizationConflict
from otm.tenancies.creation_dispatch import OciCreationDispatch
from otm.tenancies.creation_worker_oci import OciCreationWorker
from otm.tenancies.onboarding_contracts import OnboardingEvidence, OnboardingHandoff
from otm.tenancies.onboarding_oci import OciOnboarding


# Keep the actual SQL transaction boundary while replacing every network-capable dependency.
def worker_case():
    c = bootstrap_case()
    c.row.update(
        state="waiting",
        stage="Observe OCI creation",
        wait_reason="oci_creation",
        accepted_at=c.authority.clock(),
    )
    c.controller, c.queue, c.setup = Mock(), Mock(), Mock()
    c.authority.notifications = None
    c.authority.transition = partial(OciCreationDispatch.transition, c.authority)
    c.controller._steps.return_value = {}
    c.worker = OciCreationWorker(
        c.authority, c.preparer, c.writer, c.controller, c.queue, Mock(), c.setup
    )
    c.connection.execute.side_effect = None
    c.connection.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=None))
    c.controller.setup_eligible.return_value = True
    return c


# Route parent delivery to settlement and execute each exact child through its native worker.
@pytest.mark.parametrize("role", ["parent", "termination", "shared_members", "ordinary"])
def test_offboarding_dispatch_reuses_native_workflows(role):
    c = worker_case()
    parent = uuid4()
    c.worker.offboarding = Mock()
    c.worker.termination, c.worker.shared_members = Mock(), Mock()
    c.worker.termination.handles.return_value = role == "termination"
    c.worker.shared_members.handles.return_value = role == "shared_members"
    c.worker.offboarding.locate.return_value = (
        None
        if role == "ordinary"
        else NS(
            oci_offboarding_children=() if role == "parent" else None,
            oci_offboarding_parent=None if role == "parent" else parent,
        )
    )
    c.worker.current = Mock(return_value=(c.row, None, {}))
    c.worker.run(c.identifier)
    if role == "ordinary":
        c.worker.offboarding.run.assert_not_called()
        c.worker.current.assert_called_once_with(c.identifier)
    elif role == "parent":
        c.worker.offboarding.run.assert_called_once_with(c.identifier)
        c.worker.termination.handles.assert_not_called()
        c.worker.shared_members.handles.assert_not_called()
    else:
        getattr(c.worker, role).run.assert_called_once_with(c.identifier)
        c.worker.offboarding.run.assert_called_once_with(parent)


# Accepted create replay performs only observation and never another submission or preparation.
@pytest.mark.parametrize("outcome", ["pending", "active", "error", "held"])
def test_worker_observes_accepted_child_without_resubmitting(outcome):
    c = worker_case()
    step = {"step_key": "oci:create_child"}
    c.worker.current = Mock(return_value=(c.row, c.intent, {"oci:create_child": step}))
    c.authority.step_evidence.return_value = NS(safe_code="OCI_CREATE_ACCEPTED")
    c.authority.observe_and_record.return_value = None if outcome == "pending" else NS()
    c.worker.observation = Mock()
    c.worker.read_failure = Mock()
    if outcome == "error":
        c.authority.observe_and_record.side_effect = TimeoutError()
    if outcome == "held":
        c.row["state"] = "needs_attention"
    c.worker.run(c.identifier)
    c.authority.run.assert_not_called()
    c.setup.assert_not_called()
    if outcome == "held":
        c.authority.observe_and_record.assert_not_called()
    elif outcome == "error":
        c.worker.read_failure.assert_called_once()
    elif outcome == "pending":
        c.worker.observation.assert_called_once_with(c.identifier, pending=True)
    else:
        c.worker.observation.assert_called_once_with(c.identifier, verified=True)


# Setup is unreachable before verified handoff and explicit post-handoff review approval.
@pytest.mark.parametrize("phase", ["no_handoff", "probe", "review", "setup", "setup_disabled"])
def test_worker_requires_human_handoff_and_setup_checkpoint(phase):
    c = worker_case()
    steps = {"oci:create_child": {}}
    if phase != "no_handoff":
        steps["handoff"] = {"inputs": {}, "evidence_event_id": uuid4()}
    c.worker.current = Mock(return_value=(c.row, c.intent, steps))
    c.authority.step_evidence.return_value = NS(safe_code="OCI_CREATE_VERIFIED")
    proof = NS(proof=NS(child=NS()))
    c.controller.handoff_proof.return_value = None if phase == "probe" else (Mock(), proof)
    c.worker.inspect_handoff = Mock()
    c.controller._steps.return_value = steps
    if phase == "review":
        c.row["wait_reason"] = "onboarding_review"
    elif phase in {"setup", "setup_disabled"}:
        c.row.update(
            state="queued", stage="Establish permanent OCI access", wait_reason="oci_setup"
        )
        c.controller.setup_eligible.return_value = phase == "setup"
    with patch(
        "otm.tenancies.creation_worker_oci.approved_context", return_value=(Mock(), proof.proof)
    ):
        c.worker.run(c.identifier)
    if phase == "probe":
        c.worker.inspect_handoff.assert_called_once()
    elif phase == "setup":
        c.setup.assert_called_once_with(c.identifier, proof.proof)
    else:
        c.setup.assert_not_called()


# No running/terminal foreign phase may schedule an observation after cancellation or progression.
@pytest.mark.parametrize(
    "state,stage,expected",
    [
        ("waiting", "Observe OCI creation", True),
        ("running", "Prepare OCI bootstrap credential", True),
        ("cancelled", "Observe OCI creation", False),
        ("needs_attention", "Observe OCI creation", False),
        ("queued", "Establish permanent OCI access", False),
    ],
)
def test_worker_followup_is_phase_scoped_and_native_deduplicated(state, stage, expected):
    c = worker_case()
    c.row.update(state=state, stage=stage)
    c.worker.again(c.identifier)
    assert bool(c.queue.enqueue.call_count) is expected
    if expected:
        assert c.queue.enqueue.call_args.kwargs["deduplicate"] is True


# A Vault reconciliation can wait briefly for consistency, but cannot poll indefinitely.
def test_worker_bootstrap_reconciliation_has_one_hour_bound():
    c = worker_case()
    c.row.update(state="running", stage="Prepare OCI bootstrap credential")
    c.row["accepted_at"] -= timedelta(hours=1)
    c.worker.again(c.identifier)
    c.queue.enqueue.assert_not_called()
    statements = [x.args[0] for x in c.connection.execute.call_args_list]
    assert any(
        getattr(x, "is_update", False) and x.compile().params.get("state") == "needs_attention"
        for x in statements
    )


# The bounded poll counter and native follow-up enqueue use the exact same result transaction.
@pytest.mark.parametrize(
    "previous,pending,verified,follow_up",
    [
        (None, True, False, True),
        (58, True, False, True),
        (59, True, False, False),
        (None, False, False, False),
        (10, False, True, False),
    ],
)
def test_worker_observation_budget_and_failure_order(previous, pending, verified, follow_up):
    c = worker_case()
    c.connection.execute.return_value.scalar_one_or_none.return_value = previous
    c.worker.observation(c.identifier, pending=pending, verified=verified)
    assert bool(c.queue.enqueue.call_count) is follow_up
    inserts = [
        x.args[0]
        for x in c.connection.execute.call_args_list
        if getattr(x.args[0], "is_insert", False)
    ]
    assert len(inserts) == 1
    assert inserts[0].compile().params["step_key"] == "oci:observe_child"
    event = next(iter(c.events.values()))
    assert event["data"]["http_status"] is None
    if follow_up:
        assert c.queue.enqueue.call_args.args[0] is c.connection


# SDK exception bodies, URLs and credential-bearing messages never enter sanitized diagnostics.
def test_worker_sanitizes_observation_error_chain():
    c = worker_case()
    c.worker.observation = Mock()
    failure = RuntimeError("PRIVATE_PROVIDER_BODY")
    cause = RuntimeError("PRIVATE_HEADERS")
    cause.status = 403
    cause.operation_name = "get_work_request"
    failure.__cause__ = cause
    cause.__context__ = failure
    c.worker.read_failure(c.identifier, failure)
    c.worker.observation.assert_called_once_with(
        c.identifier, pending=False, operation_name="get_work_request", status=403
    )


# Human selection evidence is independently authenticated before a child signer sees account IDs.
def handoff_submission_case():
    c = worker_case()
    c.service = OciOnboarding(Mock(), c.authority, c.preparer, c.queue, Mock())
    handoff = OnboardingHandoff(
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        bootstrap_user_ocid="ocid1.user.oc1..bootstrap",
        activation_user_ocid="ocid1.user.oc1..activation",
    )
    payload = OnboardingEvidence(
        step="handoff",
        outcome="accepted",
        safe_code="ONBOARDING_ACCEPTED",
        client_request_key=uuid4(),
        request_hash="a" * 64,
        handoff=handoff,
    )
    data = payload.model_dump(mode="json")
    c.event = dict(
        data=data,
        data_hash=canonical_hash(data),
        actor_snapshot=c.actor.model_dump(mode="json"),
        actor_subject=c.actor.key,
    )
    c.step = dict(
        step_key="handoff",
        contract_version="onboarding-1",
        command_kind="onboarding",
        intent_event_id=c.row["current_intent_event_id"],
        intent_revision=1,
        last_outcome=data,
        inputs={"handoff": handoff.model_dump(mode="json")},
        evidence_event_id=uuid4(),
    )
    c.connection.execute.return_value = result(c.event)
    return c


# Corrupting either projection or immutable actor/hash/intent linkage blocks before any OCI read.
@pytest.mark.parametrize(
    "damage",
    [None, "hash", "actor", "projection", "intent", "protocol", "kind", "revision", "input"],
)
def test_handoff_submission_authenticates_all_immutable_bindings(damage):
    c = handoff_submission_case()
    if damage == "hash":
        c.event["data_hash"] = "0" * 64
    elif damage == "actor":
        c.event["actor_subject"] = "actor:unrelated"
    elif damage == "projection":
        c.step["last_outcome"] = {}
    elif damage == "intent":
        c.step["intent_event_id"] = uuid4()
    elif damage == "protocol":
        c.step["contract_version"] = "oci-handoff-1"
    elif damage == "kind":
        c.step["command_kind"] = "oci_onboarding"
    elif damage == "revision":
        c.step["intent_revision"] = 2
    elif damage == "input":
        c.step["inputs"] = {"handoff": {}}
    if damage:
        with pytest.raises(OrganizationConflict):
            c.service.submitted_handoff(c.connection, c.row, c.step)
    else:
        actual = c.service.submitted_handoff(c.connection, c.row, c.step)
        assert actual.model_dump(mode="json") == c.step["inputs"]["handoff"]
    c.authority.facade.submit.assert_not_called()


# Real public contracts distinguish pending OCI requests, explicit read retry, and actual child
# handoff.
@pytest.mark.parametrize(
    "phase", ["preparing", "accepted", "blocked", "retry", "child", "cancelled", "complete"]
)
@pytest.mark.parametrize("retired_authentication", [False, True])
def test_onboarding_view_preserves_real_provider_boundary(
    monkeypatch, phase, retired_authentication
):
    from otm.providers.creation_contracts import ChildCreationSubmission, CreatedChildBinding
    from otm.tenancies.creation_contracts import OciCreationEvidence

    c = handoff_submission_case()
    monkeypatch.setattr("otm.tenancies.finalization_oci.completed_finalization", Mock())
    c.service.handoff_proof = Mock(return_value=None)
    c.service._steps = Mock(return_value={})
    monkeypatch.setattr(
        "otm.tenancies.onboarding_oci.load_intent", Mock(return_value=NS(intent=c.intent))
    )
    steps = {}
    if retired_authentication:
        steps["oci:verify_recovery"] = {
            "state": "needs_attention",
            "last_outcome": {"safe_code": "OCI_SETUP_NOT_REQUIRED"},
        }
    c.service._steps.return_value = steps
    if phase != "preparing":
        proof = OciCreationEvidence(
            safe_code="OCI_CREATE_ACCEPTED",
            request_key=c.identifier,
            attempt_id=uuid4(),
            submission=ChildCreationSubmission(
                request_key=c.identifier, work_request_id="synthetic-request"
            ),
        )
        steps["oci:create_child"] = {"state": "verified"}
        if phase in {"child", "complete"}:
            child = CreatedChildBinding(
                request_key=c.identifier,
                parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
                organization_id=c.intent.organization_id,
                work_request_id="synthetic-request",
                tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
                observed_name=c.intent.name,
                requested_home_region=c.intent.home_region,
            )
            proof = proof.model_copy(update={"safe_code": "OCI_CREATE_VERIFIED", "child": child})
        c.authority.step_evidence.return_value = proof
    else:
        c.row.update(state="queued", stage="Prepare OCI bootstrap credential")
    if phase in {"blocked", "retry"}:
        steps["oci:observe_child"] = {
            "state": "needs_attention",
            "last_outcome": {"safe_code": "OCI_CREATION_OBSERVATION_UNAVAILABLE"},
        }
        c.row["state"] = "needs_attention" if phase == "blocked" else "waiting"
    if phase == "cancelled":
        c.row["state"] = "cancelled"
    if phase == "complete":
        c.row["state"] = "succeeded"
    view = c.service.view(c.connection, c.row, NS(actor=c.actor))
    assert view.provider_mode == "oci" and view.suggested_handoff is None
    assert view.machine_wait is (phase in {"accepted", "retry"})
    assert ("retry_oci" in view.available_actions) is (phase == "blocked")
    assert ("verify_handoff" in view.available_actions) is (phase == "child")
    assert (view.created_tenancy_ocid is not None) is (phase in {"child", "complete"})
    if phase == "retry":
        assert view.issue_code is None
    if phase == "blocked":
        assert view.issue_code == "OCI_CREATION_OBSERVATION_UNAVAILABLE"


# Workspace equality is checked before any operation lookup or read-only data projection.
def test_onboarding_rejects_cross_workspace_before_operation_access():
    from contextlib import contextmanager

    c = handoff_submission_case()
    c.service.store._principal.return_value = "unrelated-workspace"
    with pytest.raises(OrganizationConflict):
        c.service.get(NS(actor=c.actor), c.identifier)
    c.authority._locked.reset_mock()

    # Even an identical actor in another independently authenticated workspace has no authority
    # here.
    @contextmanager
    def write(principal):
        yield c.connection, "unrelated-workspace", c.authority.clock()

    c.service.store._write.side_effect = write
    with pytest.raises(OrganizationConflict):
        c.service.act(NS(actor=c.actor), c.identifier, Mock())
    c.authority._locked.assert_not_called()
    c.queue.enqueue.assert_not_called()


# Human commands commit audit/revision/enqueue together and transport replay cannot queue twice.
@pytest.mark.parametrize(
    "action", ["retry_oci", "retry_first_setup", "verify_handoff", "start_setup"]
)
@pytest.mark.parametrize("cleanup", [False, True])
def test_onboarding_commands_are_audited_revision_fenced_and_reference_only(
    monkeypatch, action, cleanup
):
    from contextlib import contextmanager

    from otm.recovery_console import RecoveryConsoleSettings
    from otm.tenancies.onboarding_contracts import OnboardingCommand

    c = handoff_submission_case()
    first_setup_retry = action == "retry_first_setup"
    if first_setup_retry:
        action = "retry_oci"
        c.row.update(
            state="needs_attention", wait_reason="oci_setup", stage="Establish permanent OCI access"
        )
        c.service.setup_preflight_retry = Mock(return_value=True)
    desired = RecoveryConsoleSettings(allowed_cidrs=["192.0.2.0/24"])
    c.intent = c.intent.model_copy(update={"recovery_console_fingerprint": desired.fingerprint})
    c.authority._intent.return_value = c.intent
    c.service.settings_loader = Mock(return_value=NS(recovery_console=desired))
    c.connection.execute.return_value = result(None)
    c.service.view = Mock(
        return_value=NS(
            available_actions=(action,), created_tenancy_ocid="ocid1.tenancy.oc1..syntheticchild"
        )
    )
    c.service.handoff_proof = Mock(return_value=({"id": uuid4(), "data_hash": "a" * 64}, Mock()))
    if action == "verify_handoff":
        c.service.handoff_proof.return_value = None
    c.service._steps = Mock(return_value={})
    monkeypatch.setattr("otm.tenancies.onboarding_oci.require_published_baseline", Mock())

    # The existing organization store owns authentication and the enclosing transaction.
    @contextmanager
    def write(principal):
        with c.engine.begin() as connection:
            yield connection, c.authority.workspace, c.authority.clock()

    c.service.store._write.side_effect = write
    command = OnboardingCommand(
        client_request_key=uuid4(),
        revision=c.row["revision"],
        action=action,
        handoff=OnboardingHandoff.model_validate(c.step["inputs"]["handoff"])
        if action == "verify_handoff"
        else None,
        confirm_setup=action == "start_setup" and not cleanup,
        confirm_cleanup=action == "start_setup" and cleanup,
    )
    receipt = c.service.act(NS(actor=c.actor), c.identifier, command)
    assert receipt.state == (
        "waiting" if action == "retry_oci" and not first_setup_retry else "queued"
    )
    c.queue.enqueue.assert_called_once_with(c.connection, c.identifier, deduplicate=True)
    events = [
        x.args[0].compile().params
        for x in c.connection.execute.call_args_list
        if getattr(x.args[0], "is_insert", False) and x.args[0].table.name == "audit_event"
    ]
    assert len(events) == 1 and events[0]["kind"] == "onboarding_action"
    if action == "start_setup":
        assert events[0]["data"].get("cleanup_confirmed", False) is cleanup
        assert ("cleanup_confirmed" in events[0]["data"]) is cleanup
    assert events[0]["data"]["client_request_key"] == str(command.client_request_key)
    assert events[0]["data"]["request_hash"] == canonical_hash(command.model_dump(mode="json"))
    c.queue.reset_mock()
    c.connection.execute.return_value = result(
        {"data": events[0]["data"], "data_hash": events[0]["data_hash"]}
    )
    c.service.act(NS(actor=c.actor), c.identifier, command)
    c.queue.enqueue.assert_not_called()
    conflicting = command.model_copy(update={"revision": command.revision + 1})
    from otm.storage.admission import RequestConflict

    with pytest.raises(RequestConflict):
        c.service.act(NS(actor=c.actor), c.identifier, conflicting)


# A child handoff result is retained only for the exact still-current accepted submission.
@pytest.mark.parametrize("verified,stale", [(True, False), (False, False), (True, True)])
@pytest.mark.parametrize("valid_child", [False, True])
def test_worker_handoff_probe_has_no_mutations_and_stale_projection_cannot_publish(
    monkeypatch, verified, stale, valid_child
):
    from test_setup_oci_policy import approval_case

    from otm.tenancies.handoff_oci_contracts import OciHandoffEvidence

    approved = approval_case(monkeypatch)
    c = worker_case()
    c.controller.setup_eligible.return_value = valid_child
    c.row.update(state="queued", stage="Verify OCI child handoff", wait_reason="oci_handoff")
    expected = dict(c.row)
    step = {
        "inputs": {"handoff": approved.handoff.handoff.model_dump(mode="json")},
        "evidence_event_id": uuid4(),
    }
    c.controller.submitted_handoff.return_value = approved.handoff.handoff
    c.controller._steps.return_value = {
        "handoff": step,
        "oci:create_child": {},
        "oci:prepare_bootstrap": {},
    }
    c.authority.step_evidence.return_value = NS(child=approved.proof.child)
    preparation = Mock()
    preparation._evidence.return_value = Mock()
    c.worker.preparation = preparation

    # The external probe sees no open SQL transaction; a later revision fences its result
    # publication.
    def inspect(*args):
        assert not c.in_transaction
        if stale:
            c.row["revision"] += 1
        if not verified:
            raise TimeoutError()
        return approved.proof, Mock()

    monkeypatch.setattr("otm.tenancies.creation_worker_oci.inspect_child_bootstrap", inspect)
    c.worker.inspect_handoff(c.identifier, expected, step)
    if stale:
        assert c.events == {}
    else:
        event = next(iter(c.events.values()))
        proof = OciHandoffEvidence.model_validate_json(json.dumps(event["data"]))
        assert proof.safe_code == ("OCI_HANDOFF_VERIFIED" if verified else "OCI_HANDOFF_BLOCKED")
        assert proof.handoff == approved.handoff.handoff
        if verified:
            assert any(
                getattr(call.args[0], "is_update", False)
                and call.args[0].compile().params.get("wait_reason")
                == ("onboarding_review" if valid_child else "oci_qualification")
                for call in c.connection.execute.call_args_list
            )
    c.authority.run.assert_not_called()
    c.setup.assert_not_called()


# A changed setup phase or missing human approval cannot reach the injected setup mutator.
def test_worker_setup_requires_current_approval_even_after_verified_handoff(monkeypatch):
    c = worker_case()
    steps = {"oci:create_child": {}, "handoff": {"inputs": {}, "evidence_event_id": uuid4()}}
    c.worker.current = Mock(return_value=(c.row, c.intent, steps))
    c.authority.step_evidence.return_value = NS(safe_code="OCI_CREATE_VERIFIED")
    c.controller._steps.return_value = steps
    c.controller.handoff_proof.return_value = (Mock(), NS(proof=Mock()))
    c.row.update(state="queued", stage="Establish permanent OCI access", wait_reason="oci_setup")
    monkeypatch.setattr(
        "otm.tenancies.creation_worker_oci.approved_context",
        Mock(side_effect=ValueError("MISSING_APPROVAL")),
    )
    with pytest.raises(ValueError, match="MISSING_APPROVAL"):
        c.worker.run(c.identifier)
    c.setup.assert_not_called()


# Current-phase inspection stops terminal work without revalidating or reconstructing mutations.
@pytest.mark.parametrize("terminal", [False, True])
def test_worker_current_reads_only_active_intent(terminal):
    c = worker_case()
    if terminal:
        c.row["state"] = "cancelled"
    row, intent, steps = c.worker.current(c.identifier)
    assert row is c.row
    if terminal:
        assert intent is None and steps == {}
        c.authority._intent.assert_not_called()
    else:
        assert intent is c.intent
        c.controller._steps.assert_called_once_with(c.connection, c.row)


# Registration conflicts preserve creation evidence and cannot reach handoff or later setup.
@pytest.mark.parametrize("failed", [False, True])
def test_worker_registers_observed_child_before_handoff(failed):
    c = worker_case()
    c.worker.current = Mock(return_value=(c.row, c.intent, {"oci:create_child": {}}))
    c.authority.step_evidence.return_value = NS(safe_code="OCI_CREATE_VERIFIED")
    c.worker.pending_registry = Mock()
    c.worker.registry_failure = Mock()
    if failed:
        c.worker.pending_registry.run.side_effect = ValueError("synthetic local conflict")
    c.worker.run(c.identifier)
    c.worker.pending_registry.run.assert_called_once_with(c.identifier)
    assert bool(c.worker.registry_failure.call_count) is failed
    c.controller.handoff_proof.assert_not_called()
    c.setup.assert_not_called()
    c.authority.run.assert_not_called()


# A local registration failure is retryable evidence, distinct from a repeated OCI create.
def test_registry_failure_has_sanitized_local_phase_and_keeps_cloud_effect():
    c = worker_case()
    c.worker.registry_failure(c.identifier)
    payload = next(iter(c.events.values()))["data"]
    assert payload["operation"] == "registry_publication"
    assert payload["safe_code"] == "OCI_REGISTRY_UNAVAILABLE"
    transitions = [
        x.args[0].compile().params
        for x in c.connection.execute.call_args_list
        if getattr(x.args[0], "is_update", False)
    ]
    assert any(
        p.get("wait_reason") == "oci_registry" and p.get("state") == "needs_attention"
        for p in transitions
    )
    c.authority.run.assert_not_called()


# A paused or uncertain bootstrap preparation can never accidentally invoke tenancy creation.
@pytest.mark.parametrize("preparation", [None, "blocked", "superseded", "invalid"])
def test_worker_bootstrap_wait_or_failure_cannot_create(preparation):
    from otm.tenancies.bootstrap_oci import BootstrapPreparationBlocked

    c = worker_case()
    c.worker.current = Mock(return_value=(c.row, c.intent, {}))
    c.preparer.run = Mock(
        return_value=(None if preparation is None else NS(safe_code="OCI_BOOTSTRAP_UNCERTAIN"))
    )
    c.worker.again = Mock()
    if preparation in {"superseded", "invalid"}:
        c.preparer.run.side_effect = BootstrapPreparationBlocked(
            "BOOTSTRAP_ATTEMPT_CHANGED" if preparation == "superseded" else "BOOTSTRAP_INVALID"
        )
    if preparation == "invalid":
        with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_INVALID"):
            c.worker.run(c.identifier)
    else:
        c.worker.run(c.identifier)
    assert bool(c.worker.again.call_count) is (preparation is None)
    c.authority.run.assert_not_called()
    c.setup.assert_not_called()


# Browser retry only permits authenticated accepted-object GETs, never an unreceipted child write.
@pytest.mark.parametrize(
    "code,allowed",
    [
        ("OCI_SETUP_RECEIPTED", True),
        ("OCI_SETUP_DISPATCHED", False),
        ("OCI_SETUP_UNCERTAIN", False),
        ("OCI_SETUP_NOT_SENT", False),
    ],
)
def test_setup_retry_requires_reconcilable_receipt(monkeypatch, code, allowed):
    c = worker_case()
    c.row.update(wait_reason="oci_setup", stage="oci:user:recovery")
    service = OciOnboarding(Mock(), c.authority, c.preparer, c.queue, Mock())
    kernel = Mock()
    kernel.evidence.return_value = NS(safe_code=code)
    monkeypatch.setattr("otm.tenancies.setup_oci.OciChildSetupSteps", Mock(return_value=kernel))
    step = {"contract_version": "oci-setup-1"}
    assert service.reconciliation_available(c.connection, c.row, {c.row["stage"]: step}) is allowed
    kernel.evidence.assert_called_once_with(c.connection, step)


# Initial setup can requeue only with a current approved child and no setup claim.
@pytest.mark.parametrize("defect", [None, "unknown", "claim", "approval", "foreign_child"])
def test_first_setup_retry_requires_approved_no_claim_boundary(monkeypatch, defect):
    c = worker_case()
    c.row.update(
        state="needs_attention",
        stage="Establish permanent OCI access",
        wait_reason="oci_setup",
        effect_knowledge="known",
    )
    service = OciOnboarding(Mock(), c.authority, c.preparer, c.queue, Mock())
    child = NS(
        request_key=uuid4() if defect == "foreign_child" else c.row["id"],
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
    )
    approved = Mock(return_value=(Mock(), NS(child=child)))
    if defect == "approval":
        approved.side_effect = ValueError("OCI_SETUP_APPROVAL_CHANGED")
    monkeypatch.setattr("otm.tenancies.onboarding_oci.approved_context", approved)
    steps = {
        "handoff": {
            "effect_knowledge": "unknown" if defect == "unknown" else "known",
            "contract_version": "oci-setup-1" if defect == "claim" else "oci-approval-1",
        }
    }
    assert service.reconciliation_available(c.connection, c.row, steps) is (defect is None)
    if defect in {"unknown", "claim"}:
        approved.assert_not_called()


# Vault request/commitment reconciliation remains distinct from sending another secret creation.
@pytest.mark.parametrize("purpose", ["automation", "recovery"])
@pytest.mark.parametrize(
    "code,allowed",
    [
        ("OCI_BOOTSTRAP_READBACK_PENDING", True),
        ("OCI_BOOTSTRAP_DISPATCHED", True),
        ("OCI_BOOTSTRAP_NOT_SENT", False),
    ],
)
def test_setup_vault_retry_authenticates_exact_purpose(monkeypatch, purpose, code, allowed):
    c = worker_case()
    c.row.update(wait_reason="oci_setup", stage="Prepare OCI permanent credential")
    service = OciOnboarding(Mock(), c.authority, c.preparer, c.queue, Mock())
    preparation, factory = Mock(), Mock()
    preparation._evidence.return_value = NS(safe_code=code)
    factory.return_value = preparation
    monkeypatch.setattr("otm.tenancies.bootstrap_oci.OciBootstrapPreparation", factory)
    step = {"state": "running"}
    assert (
        service.reconciliation_available(c.connection, c.row, {"oci:prepare_" + purpose: step})
        is allowed
    )
    assert factory.call_args.kwargs["purpose"] == (
        "automation-key" if purpose == "automation" else "recovery-password"
    )
    preparation._evidence.assert_called_once_with(c.connection, step)


# Other phases and a completed or absent Vault step cannot offer an OCI write retry.
@pytest.mark.parametrize("phase", ["foreign", "missing", "verified"])
def test_setup_retry_does_not_invent_recovery(phase):
    c = worker_case()
    c.row.update(
        wait_reason="other" if phase == "foreign" else "oci_setup",
        stage="Prepare OCI permanent credential",
    )
    service = OciOnboarding(Mock(), c.authority, c.preparer, c.queue, Mock())
    steps = {"oci:prepare_recovery": {"state": "verified"}} if phase == "verified" else {}
    assert service.reconciliation_available(c.connection, c.row, steps) is False


# A readback outage becomes visible instead of leaving a dead job behind a progress spinner.
@pytest.mark.parametrize("failure", [None, "superseded", "blocked"])
def test_worker_holds_incomplete_setup_for_explicit_read_retry(failure):
    from otm.tenancies.bootstrap_oci import BootstrapPreparationBlocked

    c = worker_case()
    c.row.update(state="running", stage="oci:user:recovery", wait_reason="oci_setup")
    steps = {"oci:create_child": {}, "handoff": {}}
    c.worker.current = Mock(return_value=(c.row, c.intent, steps))
    c.authority.step_evidence.return_value = NS(safe_code="OCI_CREATE_VERIFIED")
    proof = NS(proof=NS(child=NS()))
    c.controller.handoff_proof.return_value = (Mock(), proof)
    c.controller._steps.return_value = steps
    c.setup.return_value = None
    if failure is not None:
        c.setup.side_effect = BootstrapPreparationBlocked(
            "BOOTSTRAP_ATTEMPT_CHANGED" if failure == "superseded" else "BOOTSTRAP_BLOCKED"
        )
    with patch(
        "otm.tenancies.creation_worker_oci.approved_context", return_value=(Mock(), proof.proof)
    ):
        c.worker.run(c.identifier)
    transitions = [
        x.args[0].compile().params
        for x in c.connection.execute.call_args_list
        if getattr(x.args[0], "is_update", False)
    ]
    assert any(
        p.get("state") == "needs_attention"
        and p.get("stage") == "oci:user:recovery"
        and p.get("wait_reason") == "oci_setup"
        for p in transitions
    ) is (failure != "superseded")
    c.authority.run.assert_not_called()


# Successful setup cannot activate a child or destroy temporary access before the recovery pilot.
@pytest.mark.parametrize(
    "state,outcome", [("queued", "verified"), ("running", "verified"), ("queued", "error")]
)
def test_worker_holds_after_setup_or_unexpected_phase_error(state, outcome, caplog):
    c = worker_case()
    c.row.update(state=state, stage="oci:user:recovery", wait_reason="oci_setup")
    steps = {"oci:create_child": {}, "handoff": {}}
    c.worker.current = Mock(return_value=(c.row, c.intent, steps))
    c.authority.step_evidence.return_value = NS(safe_code="OCI_CREATE_VERIFIED")
    proof = NS(proof=NS(child=NS()))
    c.controller.handoff_proof.return_value = (Mock(), proof)
    c.controller._steps.return_value = steps
    if outcome == "error":
        c.setup.side_effect = RuntimeError("synthetic-private-provider-detail")
    with patch(
        "otm.tenancies.creation_worker_oci.approved_context", return_value=(Mock(), proof.proof)
    ):
        c.worker.run(c.identifier)
    updates = [
        x.args[0].compile().params
        for x in c.connection.execute.call_args_list
        if getattr(x.args[0], "is_update", False)
    ]
    held = [p for p in updates if p.get("state") == "needs_attention"]
    assert held and held[-1]["wait_reason"] == (
        "oci_pilot" if outcome == "verified" else "oci_setup"
    )
    assert not any(p.get("state") == "succeeded" for p in updates)
    assert "synthetic-private-provider-detail" not in str(updates)
    if outcome == "error":
        assert "exception_type=RuntimeError" in caplog.text
        assert "synthetic-private-provider-detail" not in caplog.text
    c.authority.run.assert_not_called()


# A late registry failure cannot replace setup/recovery holds or a newer screen revision.
@pytest.mark.parametrize(
    "reason,revision", [("oci_pilot", 1), ("oci_setup", 1), ("oci_registry", 2)]
)
def test_registry_failure_is_fenced_to_current_unresolved_phase(reason, revision):
    c = worker_case()
    expected = {**c.row, "revision": 1}
    c.row.update(wait_reason=reason, revision=revision)
    c.worker.registry_failure(c.identifier, expected=expected)
    c.authority._audit.assert_not_called()
    assert not any(
        getattr(x.args[0], "is_update", False) for x in c.connection.execute.call_args_list
    )


# An existing child row cannot bypass a registry integrity hold on its owner/reservation/evidence.
@pytest.mark.parametrize("registered", [False, True])
def test_registry_integrity_hold_never_exposes_handoff(monkeypatch, registered):
    from otm.providers.creation_contracts import CreatedChildBinding

    c = handoff_submission_case()
    c.row.update(state="needs_attention", wait_reason="oci_registry")
    child = CreatedChildBinding(
        request_key=c.identifier,
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        organization_id=c.intent.organization_id,
        work_request_id="synthetic-request",
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        observed_name=c.intent.name,
        requested_home_region=c.intent.home_region,
    )
    c.authority.step_evidence.return_value = NS(child=child, safe_code="OCI_CREATE_VERIFIED")
    c.service.handoff_proof = Mock(return_value=None)
    c.service._steps = Mock(return_value={"oci:create_child": {"state": "verified"}})
    c.connection.scalar.return_value = c.intent.pending_tenancy_id if registered else None
    monkeypatch.setattr(
        "otm.tenancies.onboarding_oci.load_intent", Mock(return_value=NS(intent=c.intent))
    )
    view = c.service.view(c.connection, c.row, NS(actor=c.actor))
    assert view.available_actions == ("retry_oci",)


# Verified operation-bound handoff exposes setup without per-child laptop configuration.
@pytest.mark.parametrize("imported", ["complete", "incomplete", "legacy", None])
def test_verified_child_review_exposes_setup_without_qualification(monkeypatch, imported):
    from test_onboarding_password_oci import password_case

    c = handoff_submission_case()
    p = password_case()
    c.row.update(state="waiting", wait_reason="onboarding_review")
    child = NS(
        request_key=c.identifier,
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        tenancy_ocid=p.scope.tenancy_ocid,
        observed_name="syntheticchild",
        organization_id=c.intent.organization_id,
    )
    proof = NS(
        scope=p.scope,
        child=child,
        home_region="us-ashburn-1",
        bootstrap_user_ocid="ocid1.user.oc1..syntheticbootstrap",
        bootstrap_scim_id="a" * 32,
        activation_user_ocid="ocid1.user.oc1..syntheticactivation",
        activation_scim_id="b" * 32,
    )
    c.authority.step_evidence.return_value = NS(child=child, safe_code="OCI_CREATE_VERIFIED")
    c.service.handoff_proof = Mock(return_value=(Mock(), NS(proof=proof)))
    c.service._steps = Mock(return_value={"oci:create_child": {"state": "verified"}})
    c.connection.scalar.return_value = c.intent.pending_tenancy_id
    monkeypatch.setattr(
        "otm.tenancies.onboarding_oci.load_intent", Mock(return_value=NS(intent=c.intent))
    )
    if imported is not None:
        from otm.tenancies.import_contracts import ExistingAccessInventory, ImportReview

        inventory = ExistingAccessInventory(
            tenancy_ocid=p.scope.tenancy_ocid,
            domain_ocid=p.scope.domain_ocid,
            complete=True,
            users=(),
        )
        c.intent = c.intent.model_copy(
            update={
                "oci_import_child": child,
                "import_adoption_contract": None if imported == "legacy" else "import-adoption-1",
            }
        )
        proof.activation_user_ocid = proof.activation_scim_id = None
        monkeypatch.setattr(
            "otm.tenancies.onboarding_oci.load_intent", Mock(return_value=NS(intent=c.intent))
        )
        c.service.handoff_proof.return_value = (
            Mock(),
            NS(
                proof=proof,
                import_inventory=inventory if imported == "complete" else None,
                import_account_names={},
            ),
        )
        c.service._steps.return_value = {}
        review = ImportReview(
            inventory=inventory,
            inventory_hash="a" * 64,
            owner_person_id=c.intent.target.person_id,
            people=(),
        )
        monkeypatch.setattr("otm.tenancies.onboarding_oci.registry_state", Mock())
        monkeypatch.setattr(
            "otm.tenancies.onboarding_oci.import_adoption.review", Mock(return_value=review)
        )
        if imported == "incomplete":
            with pytest.raises(OrganizationConflict, match="IMPORT_INVENTORY_UNVERIFIED"):
                c.service.view(c.connection, c.row, NS(actor=c.actor))
            return
    view = c.service.view(c.connection, c.row, NS(actor=c.actor))
    assert view.phase == "review"
    assert ("start_setup" in view.available_actions) is True
    assert view.issue_code is None
    keys = {check.key for check in view.checks}
    assert ("oci:access:owner:role" in keys) is (imported != "complete")
    if imported is not None:
        assert view.origin == "import"
        assert view.import_review == (review if imported == "complete" else None)
        assert ("refresh_import_inventory" in view.available_actions) is (imported == "complete")
        assert "oci:retire:activation_user" not in keys


# Only a verified never-dispatched creation may be projected from stale Queued to a durable hold.
@pytest.mark.parametrize(
    "damage", [None, "version", "action", "state", "stage", "unknown", "known", "step"]
)
def test_preflight_failure_never_reclassifies_external_effects(monkeypatch, damage):
    c = worker_case()
    c.row.update(state="queued", stage="Prepare OCI bootstrap credential", effect_knowledge="none")
    intent = c.intent
    if damage == "version":
        intent = intent.model_copy(update={"onboarding_version": 4})
    elif damage == "action":
        intent = intent.model_copy(update={"action": "delete_tenancy"})
    elif damage == "state":
        c.row["state"] = "running"
    elif damage == "stage":
        c.row["stage"] = "Create OCI tenancy"
    elif damage in {"unknown", "known"}:
        c.row["effect_knowledge"] = damage
    c.connection.scalar.return_value = c.identifier if damage == "step" else None
    monkeypatch.setattr(
        "otm.tenancies.creation_worker_oci.load_intent", Mock(return_value=NS(intent=intent))
    )
    assert c.worker.preflight_failure(c.identifier) is (damage is None)
    assert bool(c.authority._audit.call_count) is (damage is None)
    c.writer.create.assert_not_called()
    c.authority.run.assert_not_called()
    c.queue.enqueue.assert_not_called()
    if damage is None:
        assert c.authority._audit.call_args.args[2].safe_code == "OCI_CREATION_PREFLIGHT_BLOCKED"
        assert any(
            getattr(call.args[0], "is_update", False)
            and call.args[0].compile().params.get("wait_reason") == "oci_preflight"
            for call in c.connection.execute.call_args_list
        )


# An early exception is visible without key generation; an unsafe projection still fails the job.
@pytest.mark.parametrize("recorded", [False, True])
def test_worker_initial_failure_is_projected_without_dispatch(recorded):
    c = worker_case()
    c.worker.current = Mock(side_effect=ValueError("synthetic invalid recipe"))
    c.worker.preflight_failure = Mock(return_value=recorded)
    if recorded:
        c.worker.run(c.identifier)
    else:
        with pytest.raises(ValueError):
            c.worker.run(c.identifier)
    c.worker.preflight_failure.assert_called_once_with(c.identifier)
    c.writer.create.assert_not_called()
    c.authority.run.assert_not_called()


# The retry offers one original request only from authentic worker evidence and absent write claims.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "unknown",
        "step",
        "missing",
        "hash",
        "actor",
        "snapshot",
        "operation",
        "code",
        "kind",
        "invalid",
        "authority",
        "paused",
    ],
)
def test_preflight_retry_requires_worker_proof_and_current_qualification(damage):
    from otm.providers.creation_oci import ChildCreationBlocked
    from otm.tenancies.read_oci_contracts import OciReadEvidence

    c = worker_case()
    c.row.update(state="needs_attention", wait_reason="oci_preflight", effect_knowledge="none")
    service = OciOnboarding(
        Mock(),
        c.authority,
        c.preparer,
        c.queue,
        Mock(return_value=NS(oci_creation=NS(enabled=damage != "paused"))),
    )
    payload = OciReadEvidence(
        operation_id=c.identifier,
        operation="dispatch_preflight",
        safe_code="OCI_CREATION_PREFLIGHT_BLOCKED",
    ).model_dump(mode="json")
    if damage == "operation":
        payload["operation_id"] = str(uuid4())
    elif damage == "code":
        payload["safe_code"] = "OCI_REGISTRY_UNAVAILABLE"
    elif damage == "kind":
        payload["operation"] = "registry_publication"
    event = dict(
        data=payload,
        data_hash=canonical_hash(payload),
        actor_subject="otm-worker:oci-onboarding",
        actor_snapshot={"kind": "worker", "subject": "oci-onboarding"},
    )
    if damage == "hash":
        event["data_hash"] = "a" * 64
    elif damage == "actor":
        event["actor_subject"] = "other"
    elif damage == "snapshot":
        event["actor_snapshot"] = {"kind": "worker", "subject": "other"}
    elif damage == "invalid":
        c.authority._intent.side_effect = ValueError("unsupported")
    elif damage == "authority":
        c.authority._intent.side_effect = ChildCreationBlocked("changed")
    elif damage == "unknown":
        c.row["effect_knowledge"] = "unknown"
    c.connection.execute.return_value = result(None if damage == "missing" else event)
    assert service.reconciliation_available(
        c.connection, c.row, {"oci:create_child": {}} if damage == "step" else {}
    ) is (damage is None)
    c.queue.enqueue.assert_not_called()


# A native redelivery of a held preflight failure cannot bypass the explicit operator command.
def test_preflight_hold_redelivery_never_prepares_or_submits():
    c = worker_case()
    c.row.update(state="needs_attention", wait_reason="oci_preflight", effect_knowledge="none")
    c.worker.current = Mock(return_value=(c.row, c.intent, {}))
    c.worker.run(c.identifier)
    c.writer.create.assert_not_called()
    c.factory.assert_not_called()
    c.authority.run.assert_not_called()
    c.queue.enqueue.assert_not_called()


# A configured ID alone cannot produce a work badge: the page and directory share original consent,
# exact pending registration, qualified child and unknown-effect requirements in a read-only lookup.
@pytest.mark.parametrize(
    "damage",
    [None, "disabled", "missing", "workspace", "child", "pending", "unknown", "consent"],
)
def test_finalization_directory_and_page_share_actual_readiness(monkeypatch, damage):
    from otm.providers.creation_contracts import CreatedChildBinding

    c = handoff_submission_case()
    child = CreatedChildBinding(
        request_key=c.identifier,
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        organization_id=c.intent.organization_id,
        work_request_id="synthetic-request",
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        observed_name="syntheticchild",
        requested_home_region="us-ashburn-1",
    )
    c.service.finalization_enabled = True
    c.row.update(state="needs_attention", wait_reason="oci_pilot")
    c.connection.execute.return_value.mappings.return_value.all.return_value = [c.row]
    c.connection.scalar.return_value = uuid4()
    c.service._steps = Mock(
        return_value={"oci:create_child": {"state": "verified", "effect_knowledge": "known"}}
    )
    c.authority.step_evidence.return_value = NS(child=child)
    monkeypatch.setattr(
        "otm.tenancies.onboarding_oci.load_intent", Mock(return_value=NS(intent=c.intent))
    )
    approval = Mock(cleanup_confirmed=True)
    monkeypatch.setattr(
        "otm.tenancies.onboarding_oci.approved_context", Mock(return_value=(approval, Mock()))
    )
    if damage == "disabled":
        c.service.finalization_enabled = False
    elif damage == "missing":
        c.connection.execute.return_value.mappings.return_value.all.return_value = []
    elif damage == "workspace":
        c.row["workspace_id"] = "other-workspace"
    elif damage == "child":
        c.authority.step_evidence.return_value = NS(
            child=child.model_copy(update={"request_key": uuid4()})
        )
    elif damage == "pending":
        c.connection.scalar.return_value = None
    elif damage == "unknown":
        c.service._steps.return_value["oci:create_child"]["effect_knowledge"] = "unknown"
    elif damage == "consent":
        approval.cleanup_confirmed = False
    assert c.service.finalization_review_operations(c.connection, c.authority.workspace) == (
        (c.identifier,) if damage is None else ()
    )


# Transient reads stay in progress; confirmed failure/scope evidence never gains a retry.
@pytest.mark.parametrize(
    "status,reason,pending",
    [
        (None, None, True),
        (404, None, True),
        (429, None, True),
        (503, None, True),
        (400, None, False),
        (422, None, False),
        (401, None, False),
        (403, None, False),
        (None, "CREATED_CHILD_NOT_VISIBLE", True),
        (None, "CREATION_NOT_VERIFIED", False),
        (None, "CREATION_LINK_CHANGED", False),
        (None, "CREATED_CHILD_RESOURCE_REQUIRED", False),
    ],
)
def test_observation_error_retry_classification_is_read_only(status, reason, pending):
    c = worker_case()
    c.worker.observation = Mock()
    failure = RuntimeError("provider body must remain private")
    inner = ValueError(reason) if reason else TimeoutError()
    if status is not None:
        inner.status = status
    failure.__context__ = inner
    c.worker.read_failure(c.identifier, failure)
    c.worker.observation.assert_called_once_with(
        c.identifier, pending=pending, operation_name="child_observation", status=status
    )
    c.authority.run.assert_not_called()
    c.setup.assert_not_called()


# Imported delivery prepares custody and registers Pending without dispatching creation.
@pytest.mark.parametrize("prepared", [False, True])
def test_import_worker_prepares_and_registers_without_creation(prepared):
    from otm.providers.creation_contracts import ImportedChildBinding

    c = worker_case()
    child = ImportedChildBinding(
        request_key=c.identifier,
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        organization_id=c.intent.organization_id,
        tenancy_ocid="ocid1.tenancy.oc1..external",
        observed_name="external",
        requested_home_region="us-ashburn-1",
    )
    intent = c.intent.model_copy(update={"oci_import_child": child})
    initial = {
        **c.row,
        "state": "queued",
        "stage": "Prepare OCI bootstrap credential",
        "wait_reason": None,
    }
    ready = {**initial, "stage": "OCI credential custody verified"}
    c.worker.current = Mock(
        side_effect=[
            (initial, intent, {}),
            (ready, intent, {"oci:prepare_bootstrap": {}}),
        ]
    )
    c.worker.prepare_bootstrap = Mock(return_value=prepared)
    c.worker.pending_registry = Mock()
    c.worker.run(c.identifier)
    c.worker.prepare_bootstrap.assert_called_once_with(c.identifier)
    c.authority.run.assert_not_called()
    assert c.worker.pending_registry.run.call_count == int(prepared)
    c.setup.assert_not_called()


# Start setup reserves reviewed participants and persists consent in the same enqueue transaction.
@pytest.mark.parametrize("changed", [False, True])
def test_live_shared_import_approval_is_atomic_and_fenced(monkeypatch, changed):
    from contextlib import contextmanager

    from otm.recovery_console import RecoveryConsoleSettings
    from otm.tenancies.import_contracts import (
        AdoptedIdentity,
        AdoptedMember,
        ExistingAccessInventory,
        ExistingIdentity,
        ExistingScope,
        ImportAdoption,
        ImportManifest,
        ImportMemberChoice,
        import_hash,
    )
    from otm.tenancies.onboarding_contracts import OnboardingCommand

    c = handoff_submission_case()
    desired = RecoveryConsoleSettings(allowed_cidrs=["192.0.2.0/24"])
    target = "ocid1.tenancy.oc1..syntheticchild"
    domain = "ocid1.domain.oc1..syntheticdefault"
    c.intent = c.intent.model_copy(
        update={
            "recovery_console_fingerprint": desired.fingerprint,
            "import_adoption_contract": "import-adoption-1",
        }
    )
    identity = ExistingIdentity(
        user_ocid="ocid1.user.oc1..syntheticowner",
        scim_id="f" * 32,
        user_name="owner",
        email=None,
        administrator=True,
        policy_hash="a" * 64,
        scopes=(ExistingScope(ocid=target, name="Root", kind="root"),),
    )
    inventory = ExistingAccessInventory(
        tenancy_ocid=target, domain_ocid=domain, complete=True, users=(identity,)
    )
    manifest = ImportManifest(
        inventory=inventory,
        members=(
            AdoptedMember(
                association_id=c.intent.pending_association_id,
                person_id=c.intent.target.person_id,
                access=AdoptedIdentity(domain_ocid=domain, identity=identity),
            ),
        ),
    )
    c.authority._intent.return_value = c.intent
    c.service.settings_loader.return_value = NS(recovery_console=desired)
    c.connection.execute.return_value = result(None)
    c.service.view = Mock(return_value=NS(available_actions=("start_setup",)))
    c.service.handoff_proof = Mock(
        return_value=(
            {"id": uuid4(), "data_hash": "a" * 64},
            NS(import_inventory=inventory),
        )
    )
    c.service._steps = Mock(return_value={})
    monkeypatch.setattr("otm.tenancies.onboarding_oci.require_published_baseline", Mock())
    monkeypatch.setattr("otm.tenancies.onboarding_oci.registry_state", Mock())
    plan = Mock(
        return_value=manifest,
        side_effect=OrganizationConflict("IMPORT_MANIFEST_REVIEW_REQUIRED") if changed else None,
    )
    reserve = Mock()
    monkeypatch.setattr("otm.tenancies.onboarding_oci.import_adoption.plan", plan)
    monkeypatch.setattr("otm.tenancies.onboarding_oci.import_adoption.reserve", reserve)

    # Keep the store transaction boundary while provider credentials remain unconstructed.
    @contextmanager
    def write(principal):
        with c.engine.begin() as connection:
            yield connection, c.authority.workspace, c.authority.clock()

    c.service.store._write.side_effect = write
    command = OnboardingCommand(
        action="start_setup",
        client_request_key=uuid4(),
        revision=c.row["revision"],
        confirm_cleanup=True,
        import_adoption=ImportAdoption(
            inventory_hash=import_hash(inventory),
            lifecycle_confirmed=True,
            members=(
                ImportMemberChoice(
                    person_id=c.intent.target.person_id, user_ocid=identity.user_ocid
                ),
            ),
        ),
    )
    if changed:
        with pytest.raises(OrganizationConflict, match="IMPORT_MANIFEST_REVIEW_REQUIRED"):
            c.service.act(NS(actor=c.actor), c.identifier, command)
        c.queue.enqueue.assert_not_called()
        reserve.assert_not_called()
        return
    assert c.service.act(NS(actor=c.actor), c.identifier, command).state == "queued"
    assert reserve.call_args.args[0] is c.connection
    assert reserve.call_args.args[-2] is manifest
    c.queue.enqueue.assert_called_once_with(c.connection, c.identifier, deduplicate=True)
    rows = [
        call.args[0].compile().params
        for call in c.connection.execute.call_args_list
        if getattr(call.args[0], "is_insert", False)
    ]
    assert rows[0]["data"]["import_manifest"] == manifest.model_dump(mode="json")
