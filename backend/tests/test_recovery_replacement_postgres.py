"""Exercise the worker's PostgreSQL publication and exact custody under restricted grants."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from oci.exceptions import ServiceError
from sqlalchemy import select, text, update
from test_recovery_replacement_oci import replacement_case

from otm.providers.oci_write_transport import OciWriteThrottled
from otm.providers.onboarding_identity_oci import ChildUserCreateThrottled
from otm.providers.recovery_password import PasswordVersion
from otm.providers.recovery_replacement_oci import (
    RecoveryReplacementPlan,
    RecoveryReplacementResult,
)
from otm.providers.recovery_user_cutover_oci import RecoveryUserCutover
from otm.storage.enqueue import (
    RECOVERY_NETWORK_TASK,
    RECOVERY_PASSWORD_TASK,
    InspectionEnqueuer,
    workspace_queue,
)
from otm.storage.operation_directory import SqlOperationDirectory
from otm.storage.tables import (
    managed_object_binding,
    operation,
    operation_step,
    signing_credential,
    tenancy,
)
from otm.tenancies.recovery_network import RecoveryNetworkRepairs
from otm.tenancies.recovery_network_contracts import RecoveryNetworkRequest
from otm.tenancies.recovery_password import RecoveryPasswordAccess, current_head
from otm.tenancies.recovery_password_records import location_of, version_of
from otm.tenancies.recovery_password_worker import RecoveryPasswordWorker
from otm.tenancies.recovery_replacement_records import (
    publish_recovery_replacement,
    read_recovery_replacement,
)
from otm.tenancies.recovery_replacement_steps import RecoveryReplacementSteps
from otm.tenancies.recovery_replacement_worker import OciRecoveryReplacementWorker


# Prove both the rejected attempt and its delayed successor survive a committed worker transaction.
def exercise_write_throttle(engine, workspace, queue, job, clock, lock, journal, phase):
    retry_worker = OciRecoveryReplacementWorker(
        engine,
        workspace,
        clock,
        Mock(),
        Mock(),
        Mock(),
        runtime=Mock(),
        retry_enqueuer=InspectionEnqueuer(queue, task=RECOVERY_NETWORK_TASK),
    )
    retry_worker.current = Mock(return_value=object())
    frozen = SimpleNamespace(intent=SimpleNamespace(expires_at=clock() + timedelta(minutes=1)))

    # Close a sent write on an explicit throttling response at the real PostgreSQL fence.
    def throttled(fence, capture):
        assert fence()
        error = (
            ChildUserCreateThrottled("OCI_CHILD_USER_CREATE_THROTTLED")
            if phase == "create"
            else OciWriteThrottled(phase, "f" * 64)
        )
        raise error from ServiceError(
            429,
            "TooManyRequests",
            {"Retry-After": "7"},
            "synthetic OCI throttle",
        )

    with pytest.raises((ChildUserCreateThrottled, OciWriteThrottled)) as rejected:
        journal.run(phase, throttled, Mock())
    with engine.begin() as connection:
        row = lock(connection)
        predecessor = retry_worker.write_step(connection, row, phase)
        assert retry_worker.defer_throttled_write(
            connection, row, frozen, Mock(), rejected.value, phase
        )
    with engine.begin() as connection:
        row = lock(connection)
        successor = retry_worker.write_step(connection, row, phase)
        assert row["state"] == "queued"
        assert successor["attempt_number"] == 2
        assert successor["current_attempt_id"] != predecessor["current_attempt_id"]
        assert successor["effect_knowledge"] == "none"
        prefix = "create" if phase == "create" else "write"
        assert successor["inputs"][prefix + "_throttles"] == [
            {"attempt_id": str(predecessor["current_attempt_id"]), "status": 429}
        ]
        assert (
            successor["inputs"][prefix + "_retry_at"]
            == (clock() + timedelta(seconds=7)).isoformat()
        )
        if phase != "create":
            assert retry_worker.pending_write_retry(connection, row) == successor
            assert successor["inputs"]["write_retry_fingerprint"] == "f" * 64
        assert (
            connection.scalar(
                text(
                    "SELECT count(*) FROM procrastinate_jobs WHERE task_name = :task "
                    "AND args::text LIKE :operation AND scheduled_at IS NOT NULL"
                ),
                {"task": RECOVERY_NETWORK_TASK, "operation": f"%{job}%"},
            )
            == 1
        )
        # The persistence test now hands the operation back to the later verified phases.
        connection.execute(update(operation).where(operation.c.id == job).values(state="running"))


# Use deterministic provider responses, real admission fences, and the worker's deployed role.
def exercise_replacement(management_worker, original, service, capture, *, exposed=False):
    c = management_worker.x.c
    genesis = original.genesis
    workspace, identifier = c.policy.workspace_id, genesis.tenancy_id
    queue = workspace_queue(workspace)
    password_queue = InspectionEnqueuer(queue, task=RECOVERY_PASSWORD_TASK)
    password_access = RecoveryPasswordAccess(service, Mock(), password_queue, notifier=Mock())
    window = None
    if exposed:
        # Model a password disclosed before the drift was detected, using normal durable admission.
        with service.store._write(c.principal) as (connection, workspace, at):
            child = (
                connection.execute(
                    select(tenancy).where(tenancy.c.id == identifier).with_for_update()
                )
                .mappings()
                .one()
            )
            window = password_access.accept(
                connection,
                workspace,
                child,
                current_head(connection, workspace, identifier, lock=True),
                c.principal,
                Mock(client_request_key=uuid4()),
                "a" * 64,
                at,
            )
    source = Mock(
        return_value=genesis.required_users.model_copy(update={"recovery_console": capture})
    )
    repairs = RecoveryNetworkRepairs(
        service,
        Mock(),
        InspectionEnqueuer(queue, task=RECOVERY_NETWORK_TASK),
        source_loader=source,
    )
    repairs.full_replacement = True
    preview = repairs.preview(c.principal, identifier)
    assert preview.full_replacement and preview.current_network_count is None
    ticket = repairs.start(
        c.principal,
        identifier,
        RecoveryNetworkRequest(
            client_request_key=uuid4(),
            preview_hash=preview.preview_hash,
            acknowledged=True,
            acknowledge_replacement=True,
        ),
    )
    job = ticket.operation_id
    if window is not None:
        # An overlapping disclosure that already started a Vault read cannot hold the cutover.
        password_access.hold(workspace, window["credential_id"], 1)
        with management_worker.engine.connect() as connection:
            assert (
                connection.scalar(
                    select(operation.c.state).where(
                        operation.c.id == window["accepted_operation_id"]
                    )
                )
                == "waiting"
            )
            assert not password_access.project(
                connection, workspace, identifier, c.clock()
            ).available
    scope = genesis.recovery.subject.scope
    sample = replacement_case()
    request = genesis.recovery_input.request.model_copy(update={"operation_id": job})
    prior = genesis.recovery.reference
    candidate = prior
    subject = genesis.recovery.subject.model_copy(
        update={
            "scim_id": "f" * 32,
            "user_ocid": "ocid1.user.oc1..syntheticreplacement",
            "external_id": request.marker,
        }
    )
    console_objects = tuple(item.model_copy(update={"scope": scope}) for item in sample.new_console)
    console = sample.console_result.model_copy(update={"scope": scope})
    plan = RecoveryReplacementPlan(
        registration_id=genesis.operation_id,
        request=request,
        previous=prior,
        cutover=RecoveryUserCutover(subject=genesis.recovery.subject, revision="old-revision"),
        policy=sample.plan.policy.model_copy(
            update={
                "scope": scope,
                "rules": tuple(
                    rule
                    for rule in sample.plan.policy.rules
                    if rule.value not in sample.plan.retiring_rules
                ),
            }
        ),
        retiring_rules=("a" * 32, "b" * 32),
        desired_hash=service.console_policy().fingerprint,
    )
    group = sample.group.model_copy(
        update={"subject": subject, "targets": genesis.signer.group.targets}
    )
    role = sample.role.model_copy(
        update={"subject": subject, "targets": genesis.signer.role.targets}
    )
    installed = sample.installed.model_copy(
        update={
            "subject": subject,
            "reference": candidate,
            "checked_at": c.clock(),
            "previous_password_set_at": c.clock() - timedelta(seconds=1),
            "password_set_at": c.clock(),
        }
    )
    result = RecoveryReplacementResult(
        subject=subject,
        group=group,
        role=role,
        console_objects=console_objects,
        console=console,
        current=candidate,
        installation=installed,
    )

    # Simulate the same exact claim while inspecting real row and evidence transitions.
    def lock(connection):
        return (
            connection.execute(select(operation).where(operation.c.id == job).with_for_update())
            .mappings()
            .one()
        )

    journal = RecoveryReplacementSteps(management_worker.engine, workspace, job, lock, c.clock)
    with management_worker.engine.begin() as connection:
        before = (
            connection.execute(
                select(signing_credential).where(signing_credential.c.tenancy_id == identifier)
            )
            .mappings()
            .one()
        )
        connection.execute(update(operation).where(operation.c.id == job).values(state="running"))
    exercise_write_throttle(
        management_worker.engine,
        workspace,
        queue,
        job,
        c.clock,
        lock,
        journal,
        "console_allow" if exposed else "create",
    )
    phases = dict(
        create=subject,
        grant_group=group,
        grant_role=role,
        install=installed,
        console_policy=console,
    )
    if exposed:
        phases["console_allow"] = next(
            item for item in console_objects if item.logical_key == "allow"
        )
    for step, expected in phases.items():
        sender = Mock()

        # A fake provider still has to reach the real committed send boundary before returning.
        def send(fence, capture, expected=expected, sender=sender):
            assert fence()
            sender()
            capture(expected)

        assert journal.run(step, send, lambda receipt: receipt) == expected
        assert journal.run(step, send, lambda receipt: receipt) == expected
        sender.assert_called_once()

    # A scoped inventory can verify absence with no send, and redelivery uses that receipt.
    observed = Mock(return_value="e" * 32)
    sender = Mock()
    for _ in range(2):
        assert journal.run("retired_group_member", sender, Mock(), observe=observed) == "e" * 32
    sender.assert_not_called()
    observed.assert_called_once()

    # The worker role can record and read the three dangling-condition cleanup phase types.
    for phase, receipt in {
        "cleanup_ref_allow_conditions": "not_needed",
        "cleanup_link_deny_conditions": "a" * 32,
        "retired_temp_deny_conditions": "b" * 32,
        "named_group": next(item for item in console_objects if item.logical_key == "group"),
    }.items():
        assert journal.run(phase, sender, Mock(), observe=Mock(return_value=receipt)) == receipt
    sender.assert_not_called()

    # A lost response survives a journal rebuild and only the independent inventory runs again.
    retired_group = "f" * 32
    inspect = Mock(side_effect=ValueError("synthetic observation unavailable"))
    sends = Mock()

    # Record possible egress before simulating loss of the provider's response.
    def lost_reply(fence, capture):
        assert fence()
        sends()
        raise ValueError("synthetic response lost")

    with pytest.raises(ValueError, match="synthetic observation unavailable"):
        journal.run("retired_group", lost_reply, inspect, reconcile=True)
    resumed = RecoveryReplacementSteps(management_worker.engine, workspace, job, lock, c.clock)
    independent = Mock(return_value=retired_group)
    assert resumed.run("retired_group", lost_reply, independent, reconcile=True) == retired_group
    sends.assert_called_once()
    independent.assert_called_once_with(None)

    with management_worker.engine.begin() as connection:
        row = lock(connection)
        head = current_head(connection, workspace, identifier, lock=True)
        prior_update = connection.scalar(
            select(managed_object_binding.c.updated_at).where(
                managed_object_binding.c.id == head["principal_binding_id"]
            )
        )
        at = max(c.clock(), prior_update, head["updated_at"]) + timedelta(seconds=1)
        proof = publish_recovery_replacement(connection, head, plan, result, at)
        connection.execute(
            update(operation)
            .where(operation.c.id == job)
            .values(
                state="succeeded",
                completed_at=at,
                revision=row["revision"] + 1,
            )
        )
        connection.execute(
            update(tenancy).where(tenancy.c.id == identifier).values(operation_id=None)
        )
    with management_worker.engine.connect() as connection:
        head = current_head(connection, workspace, identifier)
        assert location_of(head) == proof.next.location
        assert version_of(connection, head, head["current_version_id"]) == proof.next
        assert read_recovery_replacement(connection, proof.next.location.target) == proof
        assert proof.prior.version == proof.next.version
        if window is None:
            assert head["first_disclosure_at"] is None
            assert head["rotation_due_at"] is None
            assert head["active_window_grant_id"] is None
        else:
            assert head["first_disclosure_at"] == window["first_disclosure_attempt_at"]
            assert head["rotation_due_at"] == window["due_at"]
            assert head["active_window_grant_id"] == window["window_root_grant_id"]
            assert head["exposure_generation"] == window["exposure_generation"]
            assert head["rotation_operation_id"] == window["accepted_operation_id"]
            assert (
                connection.scalar(
                    select(operation.c.state).where(
                        operation.c.id == window["accepted_operation_id"]
                    )
                )
                == "waiting"
            )
        assert (
            connection.execute(
                select(signing_credential).where(signing_credential.c.tenancy_id == identifier)
            )
            .mappings()
            .one()
            == before
        )
        assert (
            connection.scalar(
                select(managed_object_binding.c.state).where(
                    managed_object_binding.c.id == proof.prior.location.target.subject_binding_id,
                )
            )
            == "retired"
        )
        assert set(
            connection.scalars(
                select(operation_step.c.state).where(operation_step.c.operation_id == job)
            )
        ) == {"verified"}
    detail = SqlOperationDirectory(management_worker.engine).detail(workspace, job)
    assert detail.operation.state == "succeeded"
    assert detail.operation.title == "Repair recovery access"
    directory = management_worker.x.service.required_users(c.principal, identifier)
    automation, recovery = directory.users
    assert automation.identity.source_operation_id == genesis.operation_id
    assert recovery.identity.source_operation_id == job
    assert recovery.identity.scim_resource_id == proof.next.location.target.scim_resource_id
    assert recovery.identity_state == "recorded"
    assert directory.check_available
    if window is not None:
        # The original due rotation resolves the rebound account without changing the deadline.
        vault, target = Mock(), Mock()
        rotation = RecoveryPasswordWorker(
            management_worker.engine,
            workspace,
            lambda: window["due_at"],
            Mock(return_value=SimpleNamespace(policy=original.policy, execution_paused=False)),
            vault,
            target,
            password_queue,
            Mock(),
            provider_mode="oci",
        )
        with management_worker.engine.begin() as connection:
            _, frozen, _, _ = rotation.locked(connection, window["accepted_operation_id"])
            assert frozen.intent.location == proof.next.location
            assert frozen.intent.expected_current == proof.prior.version
            assert frozen.intent.due_at == window["due_at"]
        intent, attempt, context = rotation.begin(window["accepted_operation_id"])
        assert intent.location == proof.next.location
        assert context.operation_id == window["accepted_operation_id"]
        candidate = PasswordVersion(
            location=intent.location,
            version=str(int(intent.expected_current) + 1),
            operation_id=context.operation_id,
        )
        assert rotation.stage(context.operation_id, intent, attempt, candidate)
        with management_worker.engine.begin() as connection:
            locked = rotation.locked(connection, context.operation_id)
            rotation.finish(connection, locked, "verified", candidate, window["due_at"])
            head = current_head(connection, workspace, identifier)
            assert head["rotation_due_at"] is None
            assert version_of(connection, head, head["current_version_id"]) == candidate
            assert (
                connection.scalar(select(tenancy.c.operation_id).where(tenancy.c.id == identifier))
                is None
            )
        assert not vault.mock_calls and not target.mock_calls
