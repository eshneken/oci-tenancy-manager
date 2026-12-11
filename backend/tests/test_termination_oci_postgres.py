"""Qualify exact OCI termination transitions using restricted roles and a fake provider."""

import ast
from copy import copy
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest
from psycopg import sql
from sqlalchemy import create_engine, literal, select, text, update
from sqlalchemy.exc import DBAPIError
from test_management_guards_oci_postgres import activate_guarded, management_worker
from test_oci_creation_admission_postgres import oci_admission
from test_organization_storage_postgres import factors, intake, login_case, organization_case

from otm.operations.contracts import canonical_hash
from otm.providers.termination_oci import OciChildTermination
from otm.storage.audit_directory import entry
from otm.storage.enqueue import RECOVERY_PASSWORD_TASK, InspectionEnqueuer, workspace_queue
from otm.storage.operation_directory import SqlOperationDirectory
from otm.storage.organization import OrganizationConflict, SqlOrganizationStore
from otm.storage.tables import (
    audit_event,
    managed_object_binding,
    operation,
    operation_step,
    org_person,
    recovery_credential,
    recovery_version,
    signing_credential,
    tenancy,
    tenancy_membership,
    user_presence_connection,
)
from otm.tenancies.deletion import TenancyDeletionCommand
from otm.tenancies.offboarding_oci import OciOffboardingWorker
from otm.tenancies.recovery_password import RecoveryPasswordAccess, current_head
from otm.tenancies.recovery_password_contracts import (
    RecoveryPasswordEvidence,
    RecoveryPasswordRequest,
)
from otm.tenancies.recovery_password_records import record_event
from otm.tenancies.termination_oci import READBACK_DELAYS, SLOW_READBACK_CAP, OciTenancyTermination
from otm.tenancies.workflows_oci import OciOrganizationWorkflows

pytestmark = pytest.mark.postgres
__all__ = ["factors", "login_case", "management_worker", "oci_admission", "organization_case"]


# Exercise the deployed API and worker role grants instead of a database-owner substitute.
@pytest.fixture
def termination_case(management_worker, monkeypatch, request):
    origin = getattr(request, "param", None)
    fixture = activate_guarded(
        management_worker, monkeypatch, kind=origin or "individual", imported=origin is not None
    )
    x = management_worker.x
    c = x.c
    role = "otm_termination_api_" + uuid4().hex[:12]
    with c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for node in ast.walk(ast.parse(Path("src/otm/local_development.py").read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                grant, _, grantees = node.value.rpartition(" TO ")
                if grant.startswith("GRANT ") and "otm_local_api" in grantees.split(","):
                    driver.execute(grant + " TO " + role)
    engine = create_engine(c.engine.url, connect_args={"options": "-c role=" + role})
    try:
        store = SqlOrganizationStore(engine, c.sessions, c.clock)
        service = OciOrganizationWorkflows(
            store, lambda: x.settings, lambda: x.provider, x.enqueuer, Mock()
        )
        authority = copy(fixture.y.worker)
        authority.engine = management_worker.engine
        authority.clock = Mock(return_value=authority.clock())
        client, writer = Mock(), Mock()
        provider = OciChildTermination(client, transport_guard=Mock())
        ending = OciTenancyTermination(
            authority,
            NS(
                policy=lambda: NS(policy=fixture.policy, execution_paused=False),
                termination_client=Mock(return_value=(writer, Mock())),
            ),
            provider,
            x.enqueuer,
        )
        service.termination = ending
        assert fixture.genesis.tenancy_id is not None
        child = NS(
            tenancy_id=fixture.y.child.tenancy_ocid,
            role="CHILD",
            lifecycle_state="ACTIVE",
            is_approved_for_transfer=False,
        )
        client.list_organizations.return_value = NS(
            data=oci.tenant_manager_control_plane.models.OrganizationCollection(
                items=[
                    NS(
                        id=fixture.policy.organization_id,
                        compartment_id=fixture.policy.parent_tenancy_ocid,
                        lifecycle_state="ACTIVE",
                    )
                ],
            ),
            headers={},
        )
        client.get_organization_tenancy.return_value = NS(data=child, headers={"etag": "fixture"})
        writer.delete_organization_tenancy.return_value = NS(
            status=204,
            data=None,
            headers={"opc-request-id": "synthetic-ack"},
        )
        yield NS(
            c=c,
            engine=engine,
            service=service,
            ending=ending,
            client=client,
            writer=writer,
            child=child,
            child_id=fixture.genesis.tenancy_id,
            person=x.person,
            enqueue=x.enqueuer,
        )
    finally:
        engine.dispose()
        with c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# The browser-shaped request cannot pick a user, a provider OCID, or the source operation.
def command(case):
    preview = case.service.deletion_preview(case.c.principal, case.child_id)
    return TenancyDeletionCommand(
        tenancy_id=case.child_id,
        context=preview.context,
        client_request_key=uuid4(),
        confirm_deletion=True,
        confirm_manager=preview.manager_warning,
        confirm_shared=preview.shared_warning,
    )


# A definitive failed child leaves the absence review open for a new exact plan.
# A successful retry uses the normal termination worker and then closes the person decision.
def test_offboarding_reuses_termination_after_known_failure(termination_case):
    from test_local_auth_postgres import command as login_command
    from test_organization_fixtures import example_records

    from otm.tenancies.contracts import AssociationChoice, OrganizationAction
    from otm.tenancies.directory import registry_state
    from otm.tenancies.onboarding import load_intent

    r = termination_case
    r.c.clock.return_value = max(r.c.clock(), r.ending.clock()) + timedelta(seconds=30)
    r.ending.clock.return_value = r.c.clock()
    issued = r.c.service.sign_in(login_command(r.c))
    r.c.principal = r.c.sessions.authenticate(issued.handle.get_secret_value())
    r.c.store.ingest(
        r.c.principal,
        intake(
            r.c,
            "offboarding",
            rows=tuple(row for row in example_records() if row.email != r.person.email),
        ),
    )
    worker = OciOffboardingWorker(r.ending.authority, r.service)

    # Keep action admission aligned with the current reviewed association and operation snapshot.
    def submit():
        view = r.service.preview(r.c.principal, r.person.id)
        assert "offboard_person" in view.actions
        return r.service.act(
            r.c.principal,
            OrganizationAction(
                action="offboard_person",
                person_id=r.person.id,
                context=view.context,
                client_request_key=uuid4(),
                confirm_destructive=True,
                plan=(AssociationChoice(association_id=view.associations[0].id, action="delete"),),
            ),
        )

    # Query the joined request to operate on the exact admitted child.
    def native_id(receipt):
        with r.c.engine.connect() as connection:
            record = (
                connection.execute(select(operation).where(operation.c.id == receipt.operation_id))
                .mappings()
                .one()
            )
            (child,) = load_intent(
                connection, record, onboarding_only=False
            ).intent.oci_offboarding_children
            return child

    first = submit()
    first_child = native_id(first)
    r.client.list_organizations.return_value.data.items[0].lifecycle_state = "INACTIVE"
    r.ending.run(first_child)
    worker.run(first.operation_id)
    with r.c.engine.connect() as connection:
        assert (
            connection.scalar(select(operation.c.state).where(operation.c.id == first.operation_id))
            == "failed"
        )
        state = registry_state(connection, r.ending.workspace)
        assert state.controls[r.person.id]["pending_operation_id"] is None
        assert state.controls[r.person.id]["directory_status"] == "included"
    r.writer.delete_organization_tenancy.assert_not_called()

    second = submit()
    child = native_id(second)
    assert child != first_child
    r.client.list_organizations.return_value.data.items[0].lifecycle_state = "ACTIVE"
    r.ending.run(child)
    worker.run(second.operation_id)
    with r.c.engine.connect() as connection:
        wait = connection.scalar(
            select(operation_step.c.inputs).where(operation_step.c.operation_id == child)
        )
    r.child.lifecycle_state = "DELETING"
    r.ending.clock.return_value = datetime.fromisoformat(wait["readback_at"])
    r.ending.run(child)
    worker.run(second.operation_id)
    worker.run(second.operation_id)
    r.writer.delete_organization_tenancy.assert_called_once()
    assert r.service.preview(r.c.principal, r.person.id).directory_status == "offboarded"


# Only a verified initiation can close reservations. Redelivery never repeats DELETE.
@pytest.mark.parametrize("mode", ["success", "denied_preflight", "uncertain"])
def test_oci_termination_uses_worker_evidence(termination_case, mode):
    r = termination_case
    request = command(r)
    before_calls = r.enqueue.enqueue.call_count
    accepted = r.service.delete_tenancy(r.c.principal, request)
    assert accepted.provider_mode == "oci" and accepted.state == "queued"
    assert r.service.delete_tenancy(r.c.principal, request) == accepted
    assert r.enqueue.enqueue.call_count == before_calls + 1
    assert not r.client.mock_calls
    if mode == "denied_preflight":
        r.client.list_organizations.return_value.data.items[0].lifecycle_state = "INACTIVE"
    if mode == "uncertain":
        r.writer.delete_organization_tenancy.side_effect = oci.exceptions.ServiceError(
            500,
            "InternalError",
            {},
            "synthetic uncertain request",
        )
    with pytest.raises(DBAPIError):
        with r.engine.begin() as connection:
            connection.execute(
                update(tenancy)
                .where(tenancy.c.id == r.child_id)
                .values(
                    status="terminated",
                    operation_id=None,
                )
            )
    r.ending.run(accepted.operation_id)
    if mode == "success":
        r.ending.run(accepted.operation_id)
        assert r.client.get_organization_tenancy.call_count == 2
        for delay in READBACK_DELAYS:
            r.ending.clock.return_value += timedelta(seconds=delay)
            r.ending.run(accepted.operation_id)
        options = r.enqueue.enqueue.call_args.kwargs
        assert options["deduplicate"] is True
        assert SLOW_READBACK_CAP // 2 <= options["delay_seconds"] <= SLOW_READBACK_CAP
        waiting = SqlOperationDirectory(r.engine).detail(r.ending.workspace, accepted.operation_id)
        assert waiting is not None and waiting.operation.state == "waiting"
        r.child.lifecycle_state = "DELETING"
        with r.c.engine.connect() as connection:
            wait = connection.scalar(
                select(operation_step.c.inputs).where(
                    operation_step.c.operation_id == accepted.operation_id,
                )
            )
        r.ending.clock.return_value = datetime.fromisoformat(wait["readback_at"])
    r.ending.run(accepted.operation_id)
    if mode == "success":
        assert r.client.get_organization_tenancy.call_count == len(READBACK_DELAYS) + 3
    with r.c.engine.connect() as connection:
        assert (
            connection.scalar(
                select(operation.c.state).where(
                    operation.c.id == accepted.operation_id,
                )
            )
            == {
                "success": "succeeded",
                "denied_preflight": "failed",
                "uncertain": "needs_attention",
            }[mode]
        )
        assert (
            connection.scalar(select(tenancy.c.status).where(tenancy.c.id == r.child_id))
            == {
                "success": "terminated",
                "denied_preflight": "active",
                "uncertain": "terminating",
            }[mode]
        )
        assert (
            connection.scalar(
                select(tenancy_membership.c.status).where(
                    tenancy_membership.c.tenancy_id == r.child_id,
                )
            )
            == {"success": "removed", "denied_preflight": "active", "uncertain": "removing"}[mode]
        )
        assert (
            connection.scalar(
                select(org_person.c.directory_status).where(
                    org_person.c.id == r.person.id,
                )
            )
            == "included"
        )
        for table in (
            recovery_credential,
            signing_credential,
            managed_object_binding,
            user_presence_connection,
        ):
            states = (
                connection.execute(
                    select(table.c.state).where(
                        table.c.tenancy_id == r.child_id,
                    )
                )
                .scalars()
                .all()
            )
            assert states and all((state == "retired") == (mode == "success") for state in states)
    assert r.writer.delete_organization_tenancy.call_count == int(mode != "denied_preflight")
    r.client.delete_organization_tenancy.assert_not_called()
    detail = SqlOperationDirectory(r.engine).detail(r.ending.workspace, accepted.operation_id)
    assert detail is not None and detail.operation.target_tenancy_ocid == r.child.tenancy_id
    assert detail.steps[0].step_key == "oci:terminate_tenancy"
    if mode == "success":
        assert detail.steps[0].safe_code == "OCI_TERMINATION_INITIATED"
        assert {event.safe_code for event in detail.events} >= {
            "OCI_TERMINATION_ACKNOWLEDGED",
            "OCI_TERMINATION_INITIATED",
        }
        with r.engine.connect() as connection:
            events = (
                connection.execute(
                    select(audit_event, literal(None).label("administrator_name")).where(
                        audit_event.c.workspace_id == r.ending.workspace,
                        audit_event.c.operation_id == accepted.operation_id,
                        audit_event.c.kind == "onboarding_outcome",
                    )
                )
                .mappings()
                .all()
            )
        assert {entry(event).safe_code for event in events} == {
            "OCI_TERMINATION_ACKNOWLEDGED",
            "OCI_TERMINATION_INITIATED",
        }


# Stage a real disclosed window and native delivery without reading any password material.
def queue_recovery(case):
    workspace = case.ending.workspace
    queue = workspace_queue(workspace)
    case.enqueue.queue = queue
    recovery = RecoveryPasswordAccess(
        NS(store=None, provider_mode="oci"),
        Mock(),
        InspectionEnqueuer(queue, task=RECOVERY_PASSWORD_TASK),
        notifier=Mock(),
    )
    with case.engine.begin() as connection:
        head = current_head(connection, workspace, case.child_id, lock=True)
        child = (
            connection.execute(select(tenancy).where(tenancy.c.id == case.child_id))
            .mappings()
            .one()
        )
        return recovery.accept(
            connection,
            workspace,
            child,
            head,
            case.c.principal,
            RecoveryPasswordRequest(
                client_request_key=uuid4(), preview_hash="a" * 64, acknowledged=True
            ),
            "b" * 64,
            case.ending.clock(),
        )


# Read only the native deliveries for this exact test operation.
def recovery_jobs(case, rotation):
    with case.c.engine.connect() as connection:
        return connection.execute(
            text("""
                SELECT id, status, scheduled_at FROM public.procrastinate_jobs
                WHERE task_name = :task AND args ->> 'operation_id' = :id ORDER BY id
            """),
            {"task": RECOVERY_PASSWORD_TASK, "id": str(rotation)},
        ).all()


# Cancel the job before the provider can even receive DELETE. Only a definitive refusal
# permits the same rotation, with its original deadline, to leave the hold.
@pytest.mark.parametrize("result", ["confirmed", "rejected", "unknown", "preflight_failed"])
def test_oci_termination_cancels_only_the_queued_rotation(termination_case, result):
    r = termination_case
    grant = queue_recovery(r)
    rotation = grant["accepted_operation_id"]
    (original_job,) = recovery_jobs(r, rotation)
    assert original_job.status == "todo"
    accepted = r.service.delete_tenancy(r.c.principal, command(r))
    assert recovery_jobs(r, rotation) == [original_job]

    # Inspect the committed cancellation at the exact point the provider receives the call.
    def delete(*args, **kwargs):
        assert [j.status for j in recovery_jobs(r, rotation)] == ["cancelled"]
        if result == "rejected":
            raise oci.exceptions.ServiceError(
                403, "NotAuthorized", {"opc-request-id": "synthetic-refusal"}, "Denied"
            )
        if result == "unknown":
            raise oci.exceptions.ServiceError(
                404,
                "NotAuthorizedOrNotFound",
                {"opc-request-id": "synthetic-ambiguous"},
                "Outcome unknown",
            )
        r.child.lifecycle_state = "DELETING"
        return NS(status=204, data=None, headers={"opc-request-id": "synthetic-ack"})

    r.writer.delete_organization_tenancy.side_effect = delete
    if result == "preflight_failed":
        r.client.list_organizations.return_value.data.items[0].lifecycle_state = "INACTIVE"
    r.ending.run(accepted.operation_id)
    r.ending.run(accepted.operation_id)
    with r.c.engine.connect() as connection:
        ending = (
            connection.execute(select(operation).where(operation.c.id == accepted.operation_id))
            .mappings()
            .one()
        )
        state = connection.scalar(select(operation.c.state).where(operation.c.id == rotation))
        head = (
            connection.execute(
                select(recovery_credential).where(
                    recovery_credential.c.id == grant["credential_id"]
                )
            )
            .mappings()
            .one()
        )
        assert head["rotation_due_at"] == grant["due_at"]
        assert (
            ending["state"]
            == {
                "confirmed": "succeeded",
                "rejected": "failed",
                "unknown": "needs_attention",
                "preflight_failed": "failed",
            }[result]
        )
        assert state == ("cancelled" if result == "confirmed" else "waiting")
        assert head["state"] == ("retired" if result == "confirmed" else "usable")
    assert r.writer.delete_organization_tenancy.call_count == (result != "preflight_failed")
    jobs = recovery_jobs(r, rotation)
    assert [j.status for j in jobs] == {
        "confirmed": ["cancelled"],
        "rejected": ["cancelled", "todo"],
        "unknown": ["cancelled"],
        "preflight_failed": ["todo"],
    }[result]
    if result == "rejected":
        assert abs(jobs[-1].scheduled_at - original_job.scheduled_at) < timedelta(seconds=5)
        detail = SqlOperationDirectory(r.engine).detail(r.ending.workspace, accepted.operation_id)
        assert detail is not None and detail.steps[0].safe_code == "OCI_TERMINATION_REJECTED"
        assert detail.steps[0].state == "failed"
    elif result == "unknown":
        with r.c.engine.connect() as connection:
            outcome = connection.scalar(
                select(operation_step.c.last_outcome).where(
                    operation_step.c.operation_id == accepted.operation_id
                )
            )
        assert outcome == {
            "safe_code": "OCI_TERMINATION_OUTCOME_UNVERIFIED",
            "status": 404,
            "provider_code": "NotAuthorizedOrNotFound",
            "request_id": "synthetic-ambiguous",
        }
        detail = SqlOperationDirectory(r.engine).detail(r.ending.workspace, accepted.operation_id)
        assert detail is not None and detail.steps[0].safe_code == outcome["safe_code"]
        assert detail.steps[0].state == "needs_attention"


# An already-started rotation must be reconciled before Atlas can send termination.
def test_oci_termination_respects_inflight_recovery_rotation(termination_case):
    r = termination_case
    grant = queue_recovery(r)
    with r.c.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == grant["accepted_operation_id"])
            .values(state="running", wait_reason=None)
        )
    request = command(r)
    before = r.enqueue.enqueue.call_count
    with pytest.raises(OrganizationConflict, match="RECOVERY_PASSWORD_ROTATION_REQUIRED"):
        r.service.delete_tenancy(r.c.principal, request)
    assert r.enqueue.enqueue.call_count == before
    r.writer.delete_organization_tenancy.assert_not_called()


# The original exact work request verifies initiation even while the parent reports Active.
def test_oci_termination_publishes_correlated_work_request(termination_case, monkeypatch):
    r = termination_case
    work_id = "synthetic-termination-work-request"
    r.writer.delete_organization_tenancy.return_value.headers["opc-work-request-id"] = work_id
    r.writer.base_client = NS(config={}, signer=Mock())
    factory = Mock()
    read = factory.return_value.get_work_request
    read.return_value = NS(
        status=200,
        data=NS(
            id=work_id,
            compartment_id=r.child.tenancy_id,
            operation_type="SOFT_TERMINATE_TENANCY",
            status="IN_PROGRESS",
            resources=[NS(identifier=r.child.tenancy_id)],
        ),
    )
    monkeypatch.setattr(oci.tenant_manager_control_plane, "WorkRequestClient", factory)
    accepted = r.service.delete_tenancy(r.c.principal, command(r))
    r.ending.run(accepted.operation_id)
    r.ending.run(accepted.operation_id)
    r.writer.delete_organization_tenancy.assert_called_once()
    r.client.get_organization_tenancy.assert_called_once()
    read.assert_called_once()
    assert r.child.lifecycle_state == "ACTIVE"
    with r.engine.connect() as connection:
        outcome = connection.scalar(
            select(operation_step.c.last_outcome).where(
                operation_step.c.operation_id == accepted.operation_id
            )
        )
    assert outcome["safe_code"] == "OCI_TERMINATION_INITIATED"
    assert outcome["work_request"]["work_request_id"] == work_id
    assert outcome["work_request"]["state"] == "IN_PROGRESS"
    detail = SqlOperationDirectory(r.engine).detail(r.ending.workspace, accepted.operation_id)
    assert detail is not None and detail.operation.state == "succeeded"


# Reopen only the original expired OCI rotation before staging or with an exact password ACK.
@pytest.mark.parametrize("phase", ["unsent", "stage_sent", "password_sent", "wrong_ack"])
def test_restore_expired_oci_recovery_preflight(termination_case, phase):
    r = termination_case
    grant = queue_recovery(r)
    identifier, credential = grant["accepted_operation_id"], grant["credential_id"]
    workspace = r.ending.workspace
    at = grant["due_at"] + timedelta(seconds=1)
    engine = r.ending.engine
    with engine.begin() as connection:
        intent = connection.scalar(
            select(operation.c.current_intent_event_id).where(operation.c.id == identifier)
        )
        outcome = RecoveryPasswordEvidence(
            credential_id=credential,
            tenancy_id=r.child_id,
            operation_id=identifier,
            phase="rotation",
            state="unknown",
            effect="unknown",
            safe_code="RECOVERY_PASSWORD_UNKNOWN",
            checked_at=at,
        )
        evidence = record_event(
            connection, workspace, identifier, "recovery_password_outcome", outcome, at
        )
        attempt = uuid4()
        inputs = {"machine_context": {"attempt_id": str(attempt)}, "oci_readback_count": 6}
        if phase == "stage_sent":
            inputs["oci_rotation_phase"] = "stage_sent"
        if phase in {"password_sent", "wrong_ack"}:
            head = current_head(connection, workspace, r.child_id, lock=True)
            version_id = uuid4()
            candidate = {
                "location": head["location"],
                "version": "2",
                "operation_id": str(identifier),
            }
            connection.execute(
                update(recovery_credential)
                .where(recovery_credential.c.id == credential)
                .values(state="rotating")
            )
            connection.execute(
                recovery_version.insert().values(
                    id=version_id,
                    workspace_id=workspace,
                    credential_id=credential,
                    version_number=2,
                    created_operation_id=identifier,
                    reference=candidate,
                    reference_hash=canonical_hash(candidate),
                    created_at=at,
                )
            )
            connection.execute(
                update(recovery_credential)
                .where(recovery_credential.c.id == credential)
                .values(staged_version_id=version_id)
            )
            data = {
                "context": inputs["machine_context"],
                "receipt": {},
                "version": candidate if phase == "password_sent" else {**candidate, "version": "3"},
            }
            ack = Mock(contract_version="oci-password-install-1")
            ack.model_dump.return_value = data
            ack_id = record_event(connection, workspace, identifier, "onboarding_outcome", ack, at)
            inputs.update(
                oci_rotation_phase="password_sent",
                candidate=candidate,
                installation_event_id=str(ack_id),
            )
        connection.execute(
            operation_step.insert().values(
                workspace_id=workspace,
                operation_id=identifier,
                step_key=f"recovery_password:{credential}",
                intent_revision=1,
                intent_event_id=intent,
                command_kind="recovery_password",
                contract_version=outcome.contract_version,
                inputs=inputs,
                state="needs_attention",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=attempt,
                effect_knowledge="unknown",
                last_outcome=outcome.model_dump(mode="json"),
                evidence_event_id=evidence,
            )
        )
        connection.execute(
            update(operation)
            .where(operation.c.id == identifier)
            .values(
                state="needs_attention",
                wait_reason=None,
                effect_knowledge="unknown",
                completed_at=at,
            )
        )
        connection.execute(
            update(recovery_credential)
            .where(recovery_credential.c.id == credential)
            .values(state="unknown", updated_at=at)
        )
    reopen = (
        update(recovery_credential)
        .where(recovery_credential.c.id == credential)
        .values(state="rotating", updated_at=at)
    )
    if phase in {"stage_sent", "wrong_ack"}:
        with pytest.raises(DBAPIError, match="RECOVERY_RECONCILIATION_REQUIRED"):
            with engine.begin() as connection:
                connection.execute(reopen)
    else:
        with engine.begin() as connection:
            resumed = connection.execute(reopen.returning(recovery_credential)).mappings().one()
            assert resumed["rotation_due_at"] == grant["due_at"]
            assert resumed["rotation_operation_id"] == identifier
            assert (resumed["staged_version_id"] is None) == (phase == "unsent")


# Only OCI acceptance authorizes per-user deletion, and only verified absence queues Vault cleanup.
@pytest.mark.parametrize(
    "result", ["success", "lost_user_write", "accepted_no_consent", "preflight_denied"]
)
def test_termination_removes_exact_users_before_vault_followup(termination_case, result):
    exercise_termination_cleanup(termination_case, result)


# Exercise the complete case with either verified onboarding lineage.
def exercise_termination_cleanup(termination_case, result):
    from otm.providers.read_backoff_oci import SigningPropagationPending
    from otm.providers.termination_users_oci import TerminationUser
    from otm.secrets.vault_writer_oci import VaultMutationUncertain
    from otm.tenancies.termination_cleanup_oci import (
        DELETED,
        QUEUED,
        SCHEDULE_POLL,
        SCHEDULED,
        SENT,
        TENANCY_RETENTION,
        OciTerminationCleanup,
    )

    r = termination_case
    r.ending.users_enabled = True
    vault, users = Mock(), Mock()
    r.ending.runtime.termination_users = Mock(return_value=users)
    r.ending.cleanup = OciTerminationCleanup(r.ending, vault)
    cleanup = r.ending.cleanup
    request = command(r)
    if result == "accepted_no_consent":
        with pytest.raises(OrganizationConflict, match="TENANCY_DELETION_CONFIRMATION_REQUIRED"):
            r.service.delete_tenancy(r.c.principal, request)
        r.writer.delete_organization_tenancy.assert_not_called()
        return
    accepted = r.service.delete_tenancy(
        r.c.principal, request.model_copy(update={"confirm_oci_user_purge": True})
    )
    identifier = accepted.operation_id
    if result == "preflight_denied":
        users.inventory.side_effect = ValueError("OCI_TERMINATION_FEDERATION_ACTIVE")
        r.ending.run(identifier)
        r.writer.delete_organization_tenancy.assert_not_called()
        users.delete.assert_not_called()
        with r.ending.engine.begin() as connection:
            assert not cleanup.events(connection, identifier)
            assert (
                connection.scalar(select(tenancy.c.status).where(tenancy.c.id == r.child_id))
                == "active"
            )
        return
    item = TerminationUser(
        tenancy_ocid=r.child.tenancy_id,
        domain_ocid="ocid1.domain.oc1..synthetic",
        scim_id="1" * 32,
        user_ocid="ocid1.user.oc1..unregistered",
        etag="synthetic-v1",
    )
    users.inventory.side_effect = [{item.key: item}, {item.key: item}, {}]
    r.ending.run(identifier)
    users.inventory.assert_called_once()
    users.delete.assert_not_called()
    r.child.lifecycle_state = "DELETING"
    r.ending.clock.return_value += timedelta(seconds=3)

    # A lost response may already have taken effect and cannot permit another delete.
    def delete(target, fence):
        assert target == item
        fence()
        if result == "lost_user_write":
            raise SigningPropagationPending()

    users.delete.side_effect = delete
    r.ending.run(identifier)
    if result == "lost_user_write":
        vault.terminated_secret.assert_not_called()
        r.ending.run(identifier)
        assert users.inventory.call_count == 2
        with r.ending.engine.begin() as connection:
            progress = connection.scalar(
                select(operation_step.c.inputs).where(operation_step.c.operation_id == identifier)
            )
        r.ending.clock.return_value = datetime.fromisoformat(progress["readback_at"])
        r.ending.run(identifier)
    users.delete.assert_called_once()
    r.writer.delete_organization_tenancy.assert_called_once()
    due = r.ending.clock() + TENANCY_RETENTION
    options = r.enqueue.enqueue.call_args.kwargs
    assert (
        options["delay_seconds"] == int(TENANCY_RETENTION.total_seconds())
        and options["deduplicate"]
    )
    r.ending.run(identifier)
    vault.terminated_secret.assert_not_called()
    r.ending.clock.return_value = due
    scheduled = {}

    # Readback uses the same worker role and transaction checks as the deployed Vault adapter.
    def metadata(reference, *, after_due, read_guard):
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

    # Force independent reconciliation of a possible schedule response loss.
    def schedule(reference, response, deletion_at, *, before_send):
        before_send()
        scheduled[reference] = deletion_at
        raise VaultMutationUncertain("synthetic transport loss")

    vault.terminated_secret.side_effect = metadata
    vault.schedule_terminated_secret.side_effect = schedule
    r.ending.run(identifier)
    r.ending.run(identifier)
    assert vault.terminated_secret.call_count == 1
    r.ending.clock.return_value += SCHEDULE_POLL
    r.ending.run(identifier)
    r.ending.run(identifier)
    r.ending.clock.return_value += SCHEDULE_POLL
    r.ending.run(identifier)
    r.ending.run(identifier)
    assert vault.terminated_secret.call_count == 4
    assert {reference.binding.purpose for reference in scheduled} == {
        "automation-key",
        "recovery-password",
    }
    r.ending.clock.return_value = max(scheduled.values())
    r.ending.run(identifier)
    r.ending.run(identifier)
    r.ending.run(identifier)
    assert vault.terminated_secret.call_count == 6
    assert vault.schedule_terminated_secret.call_count == 2
    with r.ending.engine.begin() as connection:
        journal = cleanup.events(connection, identifier)
        for reference in scheduled:
            assert all((code, reference) in journal for code in (SENT, SCHEDULED, DELETED))
        assert journal[QUEUED, None].due == due


# Imports must pass the same restricted roles, user purge and Vault cleanup.
@pytest.mark.parametrize("termination_case", ["individual", "shared"], indirect=True)
def test_verified_import_uses_full_termination_workflow(termination_case):
    exercise_termination_cleanup(termination_case, "success")


# A provider refusal leaves the verified import managed and prevents user or Vault deletion.
@pytest.mark.parametrize("termination_case", ["shared"], indirect=True)
def test_import_termination_refusal_preserves_access(termination_case):
    from otm.tenancies.termination_cleanup_oci import OciTerminationCleanup

    case = termination_case
    users, vault = Mock(), Mock()
    users.inventory.return_value = {}
    case.ending.users_enabled = True
    case.ending.runtime.termination_users = Mock(return_value=users)
    case.ending.cleanup = OciTerminationCleanup(case.ending, vault)
    request = command(case).model_copy(update={"confirm_oci_user_purge": True})
    case.writer.delete_organization_tenancy.side_effect = oci.exceptions.ServiceError(
        400, "InvalidParameter", {"opc-request-id": "mock-refusal"}, "refused in test"
    )
    accepted = case.service.delete_tenancy(case.c.principal, request)
    case.ending.run(accepted.operation_id)
    case.ending.run(accepted.operation_id)
    case.writer.delete_organization_tenancy.assert_called_once()
    users.inventory.assert_called_once()
    users.delete.assert_not_called()
    assert not vault.mock_calls
    with case.ending.engine.connect() as connection:
        assert not case.ending.cleanup.events(connection, accepted.operation_id)
        assert connection.execute(
            select(tenancy.c.status, tenancy.c.operation_id).where(tenancy.c.id == case.child_id)
        ).one() == ("active", None)
        assert set(
            connection.scalars(
                select(tenancy_membership.c.status).where(
                    tenancy_membership.c.tenancy_id == case.child_id
                )
            )
        ) == {"active"}
        assert (
            connection.scalar(
                select(operation.c.state).where(operation.c.id == accepted.operation_id)
            )
            == "failed"
        )
