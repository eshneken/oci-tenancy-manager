"""Real onboarding, original exposure windows, scoped SQL guards and one-shot rotations."""

import csv
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from test_operation_responsibility_postgres import colleague
from test_organization_storage_postgres import factors, login_case, organization_case
from test_organization_workflows_postgres import action, complete_setup, workflow_case
from test_recovery_console_checks_postgres import POLICY, refresh

from otm.audit.contracts import AuditExportQuery, AuditQuery
from otm.auth.service import SessionFailure
from otm.email_policy import MailPolicy
from otm.notifications.service import LifecycleNotifier
from otm.notifications.worker import NotificationEnqueuer
from otm.providers.administrator_access_simulator import simulated_administrator_inspection
from otm.providers.presence_simulator import simulated_presence_inspection
from otm.providers.read_backoff_oci import SigningPropagationPending
from otm.providers.recovery_console_simulator import simulated_console_inspection
from otm.providers.recovery_password import PasswordChange, PasswordMaterial
from otm.providers.recovery_password_simulator import SimulatedRecoveryPasswords
from otm.storage.administrators import SqlAdministratorStore
from otm.storage.audit_directory import SqlAuditDirectory
from otm.storage.audit_export import SqlAuditExport
from otm.storage.enqueue import (
    PRESENCE_TASK,
    RECOVERY_PASSWORD_TASK,
    InspectionEnqueuer,
    workspace_queue,
)
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import (
    admin_session,
    administrator,
    audit_event,
    notification_outbox,
    operation,
    operation_step,
    tenancy,
)
from otm.storage.tables import (
    recovery_credential as heads,
)
from otm.storage.tables import (
    recovery_grant as grants,
)
from otm.storage.tables import (
    recovery_version as versions,
)
from otm.tenancies.presence import PresenceChecks
from otm.tenancies.presence_worker import UserPresenceWorker
from otm.tenancies.recovery_password import RecoveryPasswordAccess
from otm.tenancies.recovery_password_contracts import RecoveryPasswordRequest
from otm.tenancies.recovery_password_records import location_of
from otm.tenancies.recovery_password_rotation_oci import OciRecoveryRotation
from otm.tenancies.recovery_password_setup import RecoveryPasswordSetup
from otm.tenancies.recovery_password_worker import RecoveryPasswordWorker
from otm.tenancies.views import TenancyQuery

pytestmark = pytest.mark.postgres
__all__ = ["factors", "login_case", "organization_case", "workflow_case"]


# Read exact scoped records independently of mutable request/service objects.
def records(c, table):
    with c.engine.connect() as connection:
        return list(
            connection.execute(
                select(table).where(
                    table.c.workspace_id == c.policy.workspace_id,
                )
            ).mappings()
        )


# Compose actual version4 admission, durable native deferral and separately owned private custody.
@pytest.fixture
def password_pg(workflow_case, tmp_path):
    c = workflow_case
    directory = tmp_path / "passwords"
    directory.mkdir(mode=0o700)
    c.vault = SimulatedRecoveryPasswords(directory)
    queue = workspace_queue(c.policy.workspace_id)
    enqueue = InspectionEnqueuer(queue, task=RECOVERY_PASSWORD_TASK)
    setup = RecoveryPasswordSetup(enqueue)
    c.workflow.recovery_password_setup = setup
    c.workflow.recovery_console = POLICY
    c.provider.recovery_console = POLICY
    c.worker.recovery_setup = setup
    c.notifier = LifecycleNotifier(
        MailPolicy(environment="staging", email_override="capture@example.test"),
        NotificationEnqueuer(queue),
    )
    c.rotation = RecoveryPasswordWorker(
        c.engine,
        c.policy.workspace_id,
        c.clock,
        c.loader,
        c.vault,
        c.vault,
        enqueue,
        c.workflow.enqueuer,
        notifier=c.notifier,
    )
    person = next(p for p in c.store.head(c.principal).people if p.email == "engineer@example.test")
    _, receipt = action(c, person.id, "create_tenancy")
    complete_setup(c, receipt.operation_id, expected_phase="configuring")
    (head,) = records(c, heads)
    assert head["state"] == "staging" and head["location"]["secret_reference"] is None
    view = c.workflow.onboarding(c.principal, receipt.operation_id)
    assert (
        view.available_actions == ()
        and next(s for s in view.checks if s.key == "retire_temporary").state != "verified"
    )
    c.setup_id = head["rotation_operation_id"]
    c.rotation.run(c.setup_id)
    c.worker.run(receipt.operation_id)
    assert c.workflow.onboarding(c.principal, receipt.operation_id).phase == "complete"
    c.child = c.workflow.tenancies(c.principal, TenancyQuery()).items[0]
    c.person = person
    c.service = PresenceChecks(
        c.store,
        policy=c.workflow.policy,
        policy_loader=c.loader,
        enqueuer=InspectionEnqueuer(queue, task=PRESENCE_TASK),
        recovery_console_loader=lambda: POLICY,
    )
    c.reader = UserPresenceWorker(
        c.engine,
        c.policy.workspace_id,
        c.clock,
        c.loader,
        c.workflow.policy,
        simulated_presence_inspection,
        recovery_console_loader=lambda: POLICY,
        recovery_inspection_factory=simulated_console_inspection,
        administrator_inspection_factory=simulated_administrator_inspection,
    )
    c.access = RecoveryPasswordAccess(c.service, c.vault, enqueue, notifier=c.notifier)
    c.workflow.presence_checks = c.service
    c.workflow.recovery_passwords = c.access
    refresh(c)
    return c


# Request new intentional access using exactly the safe readiness preview a browser receives.
def request(c):
    view = c.access.view(c.principal, c.child.id)
    assert view.available
    command = RecoveryPasswordRequest(
        client_request_key=uuid4(), preview_hash=view.preview_hash, acknowledged=True
    )
    return command, c.access.disclose(c.principal, c.child.id, command)


# Advance the real PostgreSQL deadline and native continuations while modeling delayed OCI reads.
def test_oci_rotation_continues_without_repeating_writes(password_pg):
    c = password_pg
    vault, provider = Mock(), Mock()
    pointer, staged, mutations = 1, {}, []
    provider.vault = vault

    # Decode the fixture's genesis reference and the following numeric OCI stand-ins.
    def reference(version):
        return SimpleNamespace(
            binding="bound",
            secret_ocid=version.location.secret_reference,
            version_number=int(version.version) if version.version.isdecimal() else 1,
        )

    # Acknowledge one stage but expose its token only from a later worker run.
    def stage(previous, value, key, *, read_guard, before_send, defer_visibility):
        assert defer_visibility and previous.version_number == pointer
        read_guard()
        before_send()
        mutations.append("stage")
        staged[key] = pointer + 1
        raise SigningPropagationPending()

    # Acknowledge one conditional pointer move and leave its verification to the next run.
    def promote(current, previous, key, digest, *, read_guard, before_send, **options):
        nonlocal pointer
        assert options == {"defer_visibility": True, "confirmed_version": True}
        read_guard()
        before_send()
        assert previous.version_number == pointer
        pointer = current.version_number
        mutations.append("promote")
        raise SigningPropagationPending()

    # Only the second successful promotion may make the genesis version deprecated.
    def cleanup(retired, previous, current, *, read_guard, before_send):
        assert (retired.version_number, previous.version_number, current.version_number) == (
            1,
            2,
            3,
        )
        read_guard()
        if before_send is not None:
            before_send()
            mutations.append("cleanup")
            raise SigningPropagationPending()

    # Preserve the exact candidate and dispatch history across queue redelivery.
    def change(material, context, *, claim, read_guard, prepared):
        read_guard()
        claim()
        assert material.reference.operation_id == context.operation_id
        mutations.append("password")
        return PasswordChange(effect="known")

    # Disclosure continues using the exact durable reference for each newly opened window.
    def current(location):
        from otm.tenancies.recovery_password_records import version_of

        (head,) = records(c, heads)
        with c.engine.connect() as connection:
            version = version_of(connection, head, head["current_version_id"])
        assert version.location == location and reference(version).version_number == pointer
        return PasswordMaterial(reference=version, password=SecretStr("Synthetic1!" * 4))

    provider.reference.side_effect = reference
    provider.candidate.side_effect = lambda version, **kwargs: SimpleNamespace(reference=version)
    provider.change.side_effect = change
    vault.stage_version.side_effect = stage
    vault.find_version.side_effect = lambda binding, secret, key, **kwargs: SimpleNamespace(
        binding=binding, secret_ocid=secret, version_number=staged[key]
    )
    vault.promote.side_effect = promote
    vault.reference.side_effect = lambda binding, secret, **kwargs: SimpleNamespace(
        binding=binding, secret_ocid=secret, version_number=pointer
    )
    vault.schedule_retired_version.side_effect = cleanup
    c.access.vault = Mock(current=current)
    c.rotation.oci_rotation = OciRecoveryRotation(c.rotation, provider)

    for generation in (2, 3):
        _, disclosure = request(c)
        identifier = UUID(disclosure["operation_id"])
        (head,) = records(c, heads)
        assert head["rotation_due_at"] - head["first_disclosure_at"] == timedelta(hours=4)
        before = list(mutations)
        c.rotation.run(identifier)
        assert mutations == before
        c.clock.return_value = head["rotation_due_at"]
        c.rotation.run(identifier)
        assert mutations == before + ["stage"]
        c.rotation.run(identifier)
        assert mutations == before + ["stage"]
        for _ in range(5):
            c.clock.return_value += timedelta(seconds=65)
            c.rotation.run(identifier)
        after = records(c, heads)[0]
        assert after["generation"] == generation and after["state"] == "usable"
        assert next(row for row in records(c, operation) if row["id"] == identifier)["state"] == (
            "succeeded"
        )
        expected = ["stage", "password", "promote"] + (["cleanup"] if generation == 3 else [])
        assert mutations == before + expected
        c.clock.return_value += timedelta(minutes=1)


# Setup and request replay never allocate again; later deliberate requests keep the same deadline.
def test_original_window_rotation_and_retained_history(password_pg):
    c = password_pg
    command, first = request(c)
    (before,) = records(c, heads)
    assert before["rotation_due_at"] - before["first_disclosure_at"] == timedelta(hours=4)
    assert c.access.disclose(c.principal, c.child.id, command)["request_id"] == first["request_id"]
    assert len(records(c, grants)) == 1
    c.clock.return_value += timedelta(minutes=1)
    _, second = request(c)
    assert second["rotation_due_at"] == first["rotation_due_at"]
    assert second["password"] == first["password"]
    assert len(records(c, grants)) == 2
    from otm.storage.operation_directory import SqlOperationDirectory

    directory = SqlOperationDirectory(c.engine)
    setup = directory.detail(c.policy.workspace_id, c.setup_id).recovery_password
    assert setup.phase == "setup" and setup.request_count == 0
    progress = directory.detail(
        c.policy.workspace_id, before["rotation_operation_id"]
    ).recovery_password
    assert progress.request_count == 2
    assert progress.first_request_at == before["first_disclosure_at"]
    assert progress.rotation_due_at == before["rotation_due_at"]
    assert progress.tenancy_id == c.child.id
    with c.engine.connect() as connection:
        assert (
            connection.scalar(select(tenancy.c.operation_id).where(tenancy.c.id == c.child.id))
            is None
        )
        jobs = (
            connection.exec_driver_sql(
                "SELECT args FROM public.procrastinate_jobs WHERE task_name='otm.recovery_password'"
            )
            .scalars()
            .all()
        )
        assert jobs and all(set(j) == {"operation_id"} for j in jobs)
    audit = SqlAuditDirectory(c.engine)
    recovery = audit.directory(c.policy.workspace_id, AuditQuery(category="recovery_access"))
    assert recovery.total == 2
    assert all(
        item.kind == "recovery_password_disclosed"
        and item.actor_name == c.principal.actor.display_name
        and item.operation_id == before["rotation_operation_id"]
        and any(resource.id == c.child.id for resource in item.resources)
        for item in recovery.items
    )
    content = SqlAuditExport(c.engine, c.clock).export(
        c.principal, AuditExportQuery(category="recovery_access")
    )
    exported = list(csv.DictReader(StringIO(content.decode("utf-8-sig"))))
    assert [row["id"] for row in exported] == [str(item.id) for item in recovery.items]
    assert {row["category"] for row in exported} == {"recovery_access"}
    c.rotation.run(before["rotation_operation_id"])
    assert records(c, heads)[0] == before
    c.clock.return_value = before["rotation_due_at"]
    c.rotation.run(before["rotation_operation_id"])
    c.rotation.run(before["rotation_operation_id"])
    (after,) = records(c, heads)
    assert after["state"] == "usable" and after["generation"] == 2
    assert after["first_disclosure_at"] is None and after["rotation_due_at"] is None
    assert len(records(c, versions)) == 2 and len(records(c, grants)) == 2
    operations = audit.directory(c.policy.workspace_id, AuditQuery(category="operations"))
    assert any(item.kind == "recovery_password_outcome" for item in operations.items)
    assert all(item.kind != "recovery_password_disclosed" for item in operations.items)
    assert c.vault.current(location_of(after)).password.get_secret_value() != first["password"]

    assert all(
        first["password"] not in str(row)
        for table in (heads, versions, grants, audit_event, operation_step, notification_outbox)
        for row in records(c, table)
    )
    with pytest.raises(OrganizationConflict, match="REQUEST_CLOSED"):
        c.access.disclose(c.principal, c.child.id, command)
    c.clock.return_value += timedelta(minutes=1)
    _, next_window = request(c)
    retained = directory.detail(
        c.policy.workspace_id, before["rotation_operation_id"]
    ).recovery_password
    assert retained == progress
    newer = directory.detail(
        c.policy.workspace_id, UUID(next_window["operation_id"])
    ).recovery_password
    assert newer.request_count == 1 and newer.first_request_at > progress.first_request_at


# API consent and destructive workflows cannot bypass an outstanding password obligation.
def test_consent_and_termination_guard(password_pg):
    c = password_pg
    view = c.access.view(c.principal, c.child.id)
    with pytest.raises(OrganizationConflict, match="CONFIRMATION_REQUIRED"):
        c.access.disclose(
            c.principal,
            c.child.id,
            RecoveryPasswordRequest(
                client_request_key=uuid4(), preview_hash=view.preview_hash, acknowledged=False
            ),
        )
    assert records(c, grants) == []
    request(c)
    with pytest.raises(OrganizationConflict, match="ROTATION_REQUIRED"):
        action(c, c.person.id, "delete_tenancy", tenancy_id=c.child.id)
    assert c.workflow.tenancy_detail(c.principal, c.child.id).tenancy.status == "active"


# Unknown CURRENT is a hold before release; transient read failure retains a retryable root request.
@pytest.mark.parametrize("fault", ["read", "version"])
def test_read_failure_and_unexpected_current(password_pg, fault):
    c = password_pg
    if fault == "read":
        with patch.object(c.vault, "current", side_effect=OSError("private")):
            with pytest.raises(OrganizationConflict, match="READ_UNAVAILABLE"):
                request(c)
        assert records(c, heads)[0]["state"] == "usable"
    else:
        original = c.vault.current
        # Return another already-normalized immutable candidate, with no child or pointer write.

        head = records(c, heads)[0]
        ref = c.vault.stage(location_of(head), uuid4())
        with patch.object(c.vault, "current", return_value=c.vault.candidate(ref)):
            with pytest.raises(OrganizationConflict, match="UNAVAILABLE"):
                request(c)
        assert records(c, heads)[0]["state"] == "unknown"
        assert original(location_of(head)).reference != ref
    assert len(records(c, grants)) == 1


# Immutable histories, scoped versions and original deadlines are enforced by PostgreSQL itself.
def test_database_guards_preserve_original_records(password_pg):
    c = password_pg
    request(c)
    before = records(c, heads)[0]
    grant = records(c, grants)[0]
    version = records(c, versions)[0]
    statements = [
        update(heads)
        .where(heads.c.id == before["id"])
        .values(rotation_due_at=before["rotation_due_at"] + timedelta(hours=1)),
        update(heads).where(heads.c.id == before["id"]).values(location={}),
        update(grants).where(grants.c.id == grant["id"]).values(requesting_subject="foreign"),
        versions.delete().where(versions.c.id == version["id"]),
        text("TRUNCATE public.otm_human_access_grant"),
    ]
    for statement in statements:
        with pytest.raises(DBAPIError), c.engine.begin() as connection:
            connection.execute(statement)
        assert records(c, heads)[0] == before


# Value: protects=original due closure survives actual requester grant/session revocation;
# fails_when=rotation incorrectly depends on a currently authorized requester;
# why_new=the existing busy/deadline scenario never revoked its requesting administrator;
# seam=none; no_claim=live OCI/Vault rotation (real PostgreSQL with simulated custody/provider).
# Revoke a separate corporate requester while preserving the protected recovery anchor and due job.
def test_due_busy_notice_and_rotation_survives_requester_session(password_pg):
    c = password_pg
    requester = colleague(c, "Password requester")
    presence = PresenceChecks(
        requester.store,
        policy=c.workflow.policy,
        policy_loader=c.loader,
        enqueuer=c.service.enqueuer,
        recovery_console_loader=lambda: POLICY,
    )
    access = RecoveryPasswordAccess(presence, c.vault, c.access.enqueuer, notifier=c.notifier)
    preview = access.view(requester.principal, c.child.id)
    command = RecoveryPasswordRequest(
        client_request_key=uuid4(), preview_hash=preview.preview_hash, acknowledged=True
    )
    access.disclose(requester.principal, c.child.id, command)
    head = records(c, heads)[0]
    original_reference = c.vault.current(location_of(head)).reference
    SqlAdministratorStore(
        c.engine,
        c.clock,
        local_issuer=c.policy.issuer,
        trusted_issuers=frozenset({c.policy.issuer, requester.grant.issuer}),
    ).revoke(c.principal, requester.grant.id, requester.grant.authorization_revision)
    with c.engine.connect() as connection:
        assert (
            connection.scalar(
                select(administrator.c.status).where(administrator.c.id == requester.grant.id)
            )
            == "revoked"
        )
        assert (
            connection.scalar(
                select(admin_session.c.revoked_at).where(
                    admin_session.c.id == requester.principal.session.id
                )
            )
            is not None
        )
        assert (
            connection.scalar(
                select(administrator.c.status).where(
                    administrator.c.workspace_id == c.policy.workspace_id,
                    administrator.c.identity_kind == "local_recovery",
                )
            )
            == "active"
        )
    with pytest.raises(SessionFailure):
        access.disclose(requester.principal, c.child.id, command)
    c.clock.return_value = head["rotation_due_at"]
    with c.engine.begin() as connection:
        connection.execute(
            update(tenancy)
            .where(tenancy.c.id == c.child.id)
            .values(operation_id=head["source_operation_id"])
        )
    c.rotation.run(head["rotation_operation_id"])
    notice_count = len(records(c, notification_outbox))
    c.rotation.run(head["rotation_operation_id"])
    assert len(records(c, notification_outbox)) == notice_count
    assert records(c, heads)[0]["rotation_due_at"] == head["rotation_due_at"]
    with c.engine.begin() as connection:
        connection.execute(
            update(tenancy).where(tenancy.c.id == c.child.id).values(operation_id=None)
        )
    c.rotation.run(head["rotation_operation_id"])
    closed = records(c, heads)[0]
    assert closed["state"] == "usable" and closed["generation"] == head["generation"] + 1
    assert closed["first_disclosure_at"] is None and closed["rotation_due_at"] is None
    assert c.vault.current(location_of(closed)).reference != original_reference
    assert records(c, grants)[0]["requesting_subject"] == requester.principal.actor.key
    with pytest.raises(SessionFailure):
        access.disclose(requester.principal, c.child.id, command)


# Concurrent browser retries share one admission/window/job without duplicating exposure history.
@pytest.mark.parametrize("same_key", [False, True])
def test_concurrent_disclosures_are_serialized(password_pg, same_key):
    from concurrent.futures import ThreadPoolExecutor

    c = password_pg
    preview = c.access.view(c.principal, c.child.id)
    command = RecoveryPasswordRequest(
        client_request_key=uuid4(), preview_hash=preview.preview_hash, acknowledged=True
    )
    commands = (
        command,
        command if same_key else command.model_copy(update={"client_request_key": uuid4()}),
    )

    # Return only a nonsecret request ID or fixed conflict, never password material from threads.
    def submit(item):
        try:
            return c.access.disclose(c.principal, c.child.id, item)["request_id"]
        except OrganizationConflict:
            return "preview_changed"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, commands))
    assert len(records(c, grants)) == 1
    if same_key:
        assert results[0] == results[1]
    else:
        assert results.count("preview_changed") == 1
    assert records(c, heads)[0]["exposure_generation"] == 1


# Email uses the real delivery worker/context guards; only the existing transport is stubbed.
def test_disclosure_email_is_frozen_secret_free_and_not_retargeted(password_pg):
    from otm.notifications.contracts import DeliveryResult
    from otm.notifications.worker import NotificationDeliveryWorker, NotificationEnqueuer

    c = password_pg
    _, response = request(c)
    transport = Mock(profile_hash=None)
    transport.send.return_value = DeliveryResult(state="accepted", safe_code="SMTP_ACCEPTED")
    worker = NotificationDeliveryWorker(
        c.engine,
        c.policy.workspace_id,
        c.clock,
        lambda: c.notifier.policy,
        transport,
        NotificationEnqueuer(workspace_queue(c.policy.workspace_id)),
    )
    notices = records(c, notification_outbox)
    assert notices
    for notice in notices:
        worker.run(notice["id"])
    assert transport.send.call_count
    for call in transport.send.call_args_list:
        envelope = call.args[0]
        assert envelope.recipient == "capture@example.test"
        assert response["password"] not in envelope.body
        assert f"Tenancy: {c.child.name}\nPrimary owner: {c.child.owner_name}" in envelope.body
    sent = transport.send.call_count
    for notice in notices:
        worker.run(notice["id"])
    assert transport.send.call_count == sent
