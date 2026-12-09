"""Focused worker tests for durable claims, immutable source and final head publication."""

from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest
from sqlalchemy.sql.selectable import Join
from test_credential_runtime_oci import credential_runtime_case
from test_recovery_replacement_oci import replacement_case

from otm.providers.onboarding_identity_oci import ChildUserCreateThrottled
from otm.providers.recovery_network_oci import console_receipt
from otm.providers.recovery_replacement_oci import (
    RecoveryReplacementPlan,
    RecoveryReplacementResult,
)
from otm.providers.recovery_user_cutover_oci import RecoveryUserCutover
from otm.providers.required_user_contracts import RequiredUserReadContext
from otm.storage.audit_directory import entry
from otm.storage.operation_directory import SqlOperationDirectory
from otm.storage.organization import OrganizationConflict
from otm.tenancies import recovery_network as admission
from otm.tenancies import recovery_replacement_worker as module
from otm.tenancies.presence_contracts import PresenceSnapshot
from otm.tenancies.presence_source import load_oci_network_source, load_oci_presence_source
from otm.tenancies.recovery_network_contracts import RecoveryNetworkIntent, RecoveryNetworkRequest
from otm.tenancies.recovery_password_rotation_oci import OciRecoveryRotation
from otm.tenancies.recovery_replacement_records import read_recovery_replacement
from otm.tenancies.recovery_replacement_steps import RecoveryReplacementSteps


# Reuse registered synthetic records, with one separately accepted replacement intent.
def worker_case(monkeypatch, *, condition="console"):
    c = credential_runtime_case(monkeypatch)
    c.sample = replacement_case()
    c.desired = c.sample.console.desired
    c.repair_id = uuid4()
    c.row = {
        "id": c.repair_id,
        "workspace_id": c.runtime.workspace,
        "state": "queued",
        "revision": 1,
        "effect_knowledge": "none",
        "current_intent_revision": 1,
        "current_intent_event_id": uuid4(),
    }
    c.tables["otm_operation"].append(c.row)
    c.tables["otm_tenancy"][0]["operation_id"] = c.repair_id
    c.snapshot = PresenceSnapshot(
        provider_mode="oci",
        tenancy_id=c.genesis.tenancy_id,
        tenancy_name="synthetic",
        tenancy_revision=1,
        connection_id=c.genesis.connection_id,
        connection_revision=1,
        policy_hash="1" * 64,
        recovery_console_fingerprint=c.desired.fingerprint,
        subjects=(c.target, c.location.target),
    )
    c.intent = RecoveryNetworkIntent(
        workspace_id=c.runtime.workspace,
        administrator_id=uuid4(),
        authorization_revision=uuid4(),
        snapshot=c.snapshot,
        source_check_id=uuid4(),
        source_hash="2" * 64,
        desired_fingerprint=c.desired.fingerprint,
        observed_fingerprint="3" * 64,
        preview_hash="4" * 64,
        expires_at=c.runtime.clock(),
        full_replacement=True,
        replacement_condition=condition,
        target={"tenancy_ocid": c.target.tenancy_ocid, "display_name": "synthetic"},
    )
    c.source = NS(
        recovery_console=NS(plan=NS(inputs=NS(recovery=c.genesis.recovery.subject)), receipt=None)
    )
    c.repair = module.OciRecoveryReplacementWorker(
        c.engine,
        c.runtime.workspace,
        c.runtime.clock,
        c.runtime.policy,
        lambda: c.desired,
        Mock(),
        runtime=c.runtime,
    )
    c.repair.locked = Mock(return_value=(c.row, NS(intent=c.intent), c.tables["otm_tenancy"][0]))
    c.repair.current = Mock(return_value=(c.source, c.desired))
    monkeypatch.setattr(module, "current_head", Mock(return_value=c.tables["otm_credential"][0]))
    scope = c.genesis.recovery.subject.scope
    request = c.genesis.recovery_input.request.model_copy(update={"operation_id": c.repair_id})
    c.plan = RecoveryReplacementPlan(
        registration_id=c.genesis.operation_id,
        request=request,
        previous=c.genesis.recovery.reference,
        cutover=RecoveryUserCutover(
            subject=c.genesis.recovery.subject,
            revision=None if condition == "user_absent" else "test-rev",
        ),
        policy=c.sample.plan.policy.model_copy(
            update={"scope": scope, "rules": c.sample.plan.policy.rules[-2:]}
        ),
        retiring_rules=("a" * 32, "b" * 32),
        desired_hash=c.desired.fingerprint,
    )
    replacement = c.sample.subject.model_copy(
        update={"scope": scope, "external_id": request.marker}
    )
    candidate = c.plan.previous
    c.result = RecoveryReplacementResult(
        subject=replacement,
        group=c.sample.group.model_copy(
            update={"subject": replacement, "targets": c.genesis.signer.group.targets}
        ),
        role=c.sample.role.model_copy(
            update={"subject": replacement, "targets": c.genesis.signer.role.targets}
        ),
        console=c.sample.console_result.model_copy(update={"scope": scope}),
        console_objects=tuple(
            item.model_copy(update={"scope": scope}) for item in c.sample.new_console
        ),
        installation=c.sample.installed.model_copy(
            update={
                "subject": replacement,
                "reference": candidate,
                "checked_at": c.runtime.clock(),
                "password_set_at": c.runtime.clock(),
            }
        ),
        authentication=c.sample.auth.model_copy(
            update={
                "subject": replacement,
                "reference": candidate,
                "checked_at": c.runtime.clock(),
                "password_set_at": c.runtime.clock(),
            }
        ),
        current=candidate,
    )
    c.provider = Mock(prepare=Mock(return_value=c.plan))
    monkeypatch.setattr(module, "OciRecoveryReplacement", Mock(return_value=c.provider))
    c.reader = Mock()
    c.reader.assignment.return_value = "missing"
    c.reader.recovery.return_value = NS(result=NS(state="drift"))
    monkeypatch.setattr(module, "OciPresenceDetails", Mock(return_value=c.reader))
    monkeypatch.setattr(module, "current_owner_access", Mock(return_value=(Mock(), Mock(), Mock())))
    monkeypatch.setattr(module, "oci_presence_details", Mock(return_value=({}, None)))
    c.runtime.verified_identity = Mock(return_value=(Mock(), c.genesis, Mock()))
    execute = c.connection.execute.side_effect

    # Retain the real registered fixture while projecting only the exact audit join used here.
    def select_with_publication(statement):
        if hasattr(statement, "get_final_froms") and isinstance(
            statement.get_final_froms()[0], Join
        ):
            event = next(
                row
                for row in c.tables["audit_event"]
                if row["contract_version"] == "oci-recovery-replacement-1"
            )
            return Mock(mappings=Mock(return_value=Mock(one=Mock(return_value=event))))
        return execute(statement)

    c.connection.execute.side_effect = select_with_publication
    return c


# All qualifying recovery findings reach the same journaled replacement and single publication.
@pytest.mark.parametrize("condition", ["console", "grants", "user_absent"])
def test_worker_publishes_exact_recovery_binding_and_custody(monkeypatch, condition):
    c = worker_case(monkeypatch, condition=condition)

    # The provider's positive result is returned only after its real durable stage has verified.
    def provider_run(plan, step, *, create_throttled=False):
        assert plan == c.plan

        # A provider acknowledgement follows rather than precedes the committed send fence.
        def stage(fence, capture):
            assert fence()
            capture(c.result.current)

        assert step("stage", stage, lambda receipt: receipt) == c.result.current
        return c.result

    c.provider.run.side_effect = provider_run
    c.repair.replace(c.repair_id)
    assert c.row["state"] == "succeeded"
    assert c.tables["otm_tenancy"][0]["operation_id"] is None
    replacement = c.tables["otm_managed_object_binding"][-1]
    assert replacement["provider_ocid"] == c.result.subject.user_ocid
    new_head = c.tables["otm_credential"][0]
    assert new_head["principal_binding_id"] == replacement["id"]
    from otm.tenancies.recovery_password_records import location_of

    target = location_of(new_head).target
    proof = read_recovery_replacement(c.connection, target)
    assert proof.result == c.result
    # The normal source loader selects the distinct currently verified account and stable secret.
    assert c.runtime.password_genesis(location_of(new_head))[0].version == str(
        c.result.current.version_number
    )
    assert c.runtime.password_registration(location_of(new_head)) == c.genesis.operation_id
    snapshot = c.snapshot.model_copy(update={"subjects": (c.target, target)})
    assert load_oci_presence_source(c.connection, snapshot) == c.genesis
    assert load_oci_network_source(c.connection, c.steps, snapshot).recovery_console == proof
    predecessor = OciRecoveryRotation(Mock(locked=Mock(return_value=None)), Mock())
    assert predecessor.retired(c.connection, new_head, proof.next) is None
    stored = next(
        step for step in c.tables["otm_operation_step"] if step["operation_id"] == c.repair_id
    )
    summary = SqlOperationDirectory(None).step(stored)
    outcome = SqlOperationDirectory(None).event(c.tables["audit_event"][-1])
    assert summary.safe_code == "OCI_RECOVERY_REPLACEMENT_STEP_VERIFIED"
    assert outcome.summary == "Recovery replacement checkpoint"
    context = RequiredUserReadContext(
        workspace_id=c.runtime.workspace,
        operation_id=c.repair_id,
        step_key="required_users:synthetic",
        attempt_id=uuid4(),
        intent_revision=1,
        execution_generation=1,
        connection_id=snapshot.connection_id,
        connection_revision=1,
    )
    monkeypatch.setattr(
        "otm.tenancies.credential_runtime_oci.read_snapshot", lambda _: nullcontext(c.connection)
    )
    inspection = c.runtime.presence_inspection(snapshot, c.genesis, context, Mock())
    observed_assignments, observed_console = inspection.detail_reader.source()
    assert observed_assignments["recovery", "group"] == c.result.group
    assert observed_assignments["recovery", "role"] == c.result.role
    assert observed_console == proof
    inputs, applied, policy_options, writer_options = console_receipt(observed_console)
    assert inputs.recovery == c.result.subject and applied == c.result.console
    assert policy_options["retiring_rules"] == c.plan.retiring_rules
    assert writer_options["replacement_operation"] == c.repair_id
    audit_event = c.tables["audit_event"][-1]
    item = entry(dict(audit_event, administrator_name=None))
    assert item.actor_name == "OCI recovery replacement worker"
    _, active_recovery = c.runtime.password_users(target, context)
    assert active_recovery == c.result.subject
    now = c.runtime.clock()
    rotation_id = uuid4()
    new_head.update(
        rotation_operation_id=rotation_id,
        exposure_generation=1,
        rotation_due_at=now + timedelta(hours=4),
    )
    active_child = c.tables["otm_tenancy"][0]
    active_child.update(status="active", provider_mode="oci")
    rotation = NS(
        phase="rotation",
        location=location_of(new_head),
        generation=new_head["generation"],
        onboarding_operation_id=c.genesis.operation_id,
        exposure_generation=1,
        due_at=new_head["rotation_due_at"],
    )
    assert c.runtime.password_worker.current(
        c.connection, {"id": rotation_id}, rotation, active_child, new_head
    )
    c.runtime._configuration_signer = Mock(return_value=c.target)
    monkeypatch.setattr("otm.tenancies.recovery_password.current_head", Mock(return_value=new_head))
    monkeypatch.setattr(oci.identity, "IdentityClient", Mock())
    configuration = NS(
        tenancy_id=target.tenancy_id, tenancy_ocid=target.tenancy_ocid, home_region="us-ashburn-1"
    )
    native = NS(
        base_client=NS(
            config={
                "tenancy": target.tenancy_ocid,
                "region": "us-ashburn-1",
                "user": c.target.provider_ocid,
            },
            signer=object(),
        )
    )
    termination = c.runtime.termination_users(configuration, lambda: (native, Mock()))
    assert (
        target.domain_ocid,
        target.scim_resource_id,
        target.provider_ocid,
    ) in termination.preserved
    assert (
        c.target.domain_ocid,
        c.target.scim_resource_id,
        c.target.provider_ocid,
    ) in termination.preserved
    audit_event["data_hash"] = "0" * 64
    assert not c.runtime.password_worker.current(
        c.connection, {"id": rotation_id}, rotation, active_child, new_head
    )
    c.repair.run(c.repair_id)
    c.provider.run.assert_called_once()


# A stored send fence holds the original operation after an ambiguous provider failure.
def test_worker_holds_possible_mutation_without_recreating(monkeypatch):
    c = worker_case(monkeypatch)

    # Fail after egress without an acknowledgement to exercise effect classification.
    def send(plan, step, *, create_throttled=False):
        # Once this fence succeeds, the create is in the unknown-effect state.
        def lost(fence, capture):
            assert fence()
            raise ConnectionError("synthetic ambiguous write")

        step("create", lost, Mock())

    c.provider.run.side_effect = send
    c.repair.run(c.repair_id)
    assert c.row["state"] == "needs_attention"
    assert c.tables["otm_tenancy"][0]["operation_id"] == c.repair_id
    c.repair.run(c.repair_id)
    c.provider.run.assert_called_once()


# A retained plan is exact to the original intent on any authorized read-only redelivery.
@pytest.mark.parametrize("fault", [None, "hash", "revised"])
def test_worker_reloads_only_immutable_cutover_plan(monkeypatch, fault):
    c = worker_case(monkeypatch)
    assert c.repair.plan(c.connection, c.repair_id) is None
    assert c.repair.plan(c.connection, c.repair_id, prepared=c.plan) == c.plan
    if fault == "hash":
        c.tables["audit_event"][-1]["data_hash"] = "0" * 64
    changed = c.plan.model_copy(update={"desired_hash": "b" * 64}) if fault == "revised" else None
    if fault:
        with pytest.raises(ValueError, match="PLAN_CHANGED"):
            c.repair.plan(c.connection, c.repair_id, prepared=changed)
    else:
        assert c.repair.plan(c.connection, c.repair_id) == c.plan


# Reverted drift stops before writing and cannot enable a replacement under the old preview.
def test_worker_blocks_reverted_drift(monkeypatch, caplog):
    c = worker_case(monkeypatch)
    c.reader.recovery.return_value = NS(result=NS(state="verified"))
    c.repair.complete = Mock()
    c.repair.run(c.repair_id)
    c.provider.run.assert_not_called()
    assert c.repair.complete.call_args.args[-1].effect == "none"
    assert ".confirm_drift " in caplog.text
    assert "code=OCI_RECOVERY_REPLACEMENT_DRIFT_RESOLVED" in caplog.text


# The step journal can reconcile an exact sent phase but rejects a tampered receipt on replay.
def test_journal_rejects_tampered_step_after_reconciled_ack(monkeypatch):
    c = worker_case(monkeypatch)
    journal = RecoveryReplacementSteps(
        c.engine, c.runtime.workspace, c.repair_id, lambda _: c.row, c.runtime.clock
    )

    # OCI accepted the exact update even though the socket closed before a response arrived.
    def uncertain(fence, capture):
        assert fence()
        raise ConnectionError("synthetic missing ack")

    result = journal.run("promote", uncertain, lambda _: c.result.current, reconcile=True)
    assert result == c.result.current
    c.tables["audit_event"][-1]["data_hash"] = "0" * 64
    with pytest.raises(ValueError, match="RECEIPT_CHANGED"):
        journal.run("promote", uncertain, Mock(), reconcile=True)


# A concurrent or stale phase token cannot send again after the first durable claim.
def test_journal_rejects_stale_send_and_receipt_tokens(monkeypatch):
    c = worker_case(monkeypatch)
    journal = RecoveryReplacementSteps(
        c.engine, c.runtime.workspace, c.repair_id, lambda _: c.row, c.runtime.clock
    )
    attempt, _, _, _ = journal._claim("create")
    journal._read_guard()
    assert journal._send("create", attempt)
    with pytest.raises(ValueError, match="SEND_ALREADY_CLAIMED"):
        journal._send("create", attempt)
    with pytest.raises(ValueError, match="STEP_CHANGED"):
        journal._publish("create", uuid4(), c.result.subject, verified=True)
    journal._publish("create", attempt, c.result.subject, verified=False)
    with pytest.raises(ValueError, match="RECEIPT_CHANGED"):
        journal._publish("create", attempt, c.plan.cutover.subject, verified=False)
    journal._publish("create", attempt, c.result.subject, verified=True)
    with pytest.raises(ValueError, match="STEP_CHANGED"):
        journal.run("unknown", Mock(), Mock())


# Admit fresh repair consent when an open password window has no in-flight rotation.
@pytest.mark.parametrize(
    "condition",
    ["user_absent", "console", "grants", "ack", "stale", "exposed", "in_flight", "healthy"],
)
def test_replacement_admission_seals_current_approved_preview(monkeypatch, condition):
    c = worker_case(monkeypatch)
    child = c.tables["otm_tenancy"][0]
    child.update(status="active", operation_id=None)
    at, workspace = c.runtime.clock(), c.runtime.workspace
    store = Mock(clock=c.runtime.clock)
    store._principal.return_value = workspace
    store._write.side_effect = lambda _: nullcontext((c.connection, workspace, at))
    service = NS(
        store=store,
        provider_mode="oci",
        snapshot=Mock(return_value=c.snapshot),
        console_policy=lambda: c.desired,
    )
    source = NS(
        recovery_console=c.sample.console_result, model_dump=lambda **_: {"source": "owned"}
    )
    repairs = admission.RecoveryNetworkRepairs(
        service, Mock(), Mock(), source_loader=Mock(return_value=source)
    )
    repairs.full_replacement = True
    principal = NS(actor=c.actor, session=NS(issuer=c.actor.issuer, subject=c.actor.subject))
    c.tables["otm_administrator"].append(
        {
            "id": uuid4(),
            "workspace_id": workspace,
            "issuer": c.actor.issuer,
            "subject": c.actor.subject,
            "authorization_revision": uuid4(),
        }
    )
    source_id = uuid4()
    c.tables["audit_event"].append({"id": source_id, "data": {"verified": "synthetic"}})
    c.tables["otm_user_presence_check"].append(
        {
            "workspace_id": workspace,
            "tenancy_id": child["id"],
            "state": "complete",
            "operation_id": uuid4(),
            "checked_at": at,
            "evidence_event_id": source_id,
        }
    )
    monkeypatch.setattr(admission, "require_published_baseline", Mock())
    monkeypatch.setattr(admission, "read_snapshot", lambda _: nullcontext(c.connection))
    monkeypatch.setattr(
        admission,
        "presence_views",
        Mock(
            return_value={
                "recovery": NS(
                    stale=condition == "stale",
                    state="missing" if condition == "user_absent" else "present",
                )
            }
        ),
    )
    monkeypatch.setattr(
        admission,
        "console_view",
        Mock(
            return_value=NS(
                state="verified" if condition in {"grants", "healthy"} else "drift",
            )
        ),
    )
    monkeypatch.setattr(
        admission,
        "administrator_view",
        Mock(
            return_value=NS(
                stale=False,
                group="missing" if condition == "grants" else "verified",
                domain_role="verified",
            )
        ),
    )
    head = c.tables["otm_credential"][0]
    if condition in {"exposed", "in_flight"}:
        head["first_disclosure_at"] = at
        c.connection.scalar.return_value = (
            head["rotation_operation_id"] if condition == "exposed" else None
        )
    monkeypatch.setattr("otm.tenancies.recovery_password.current_head", Mock(return_value=head))
    if condition in {"stale", "in_flight", "healthy"}:
        with pytest.raises(OrganizationConflict, match="REPAIR_BLOCKED"):
            repairs.preview(principal, child["id"])
        repairs.enqueuer.enqueue.assert_not_called()
        return
    preview = repairs.preview(principal, child["id"])
    command = RecoveryNetworkRequest(
        client_request_key=uuid4(),
        preview_hash=preview.preview_hash,
        acknowledged=True,
        acknowledge_replacement=None if condition == "ack" else True,
    )
    if condition == "ack":
        with pytest.raises(OrganizationConflict, match="CONFIRMATION_REQUIRED"):
            repairs.start(principal, child["id"], command)
        repairs.enqueuer.enqueue.assert_not_called()
        return
    ticket = repairs.start(principal, child["id"], command)
    assert ticket == repairs.start(principal, child["id"], command)
    expected = "console" if condition == "exposed" else condition
    assert c.tables["audit_event"][-1]["data"]["intent"]["replacement_condition"] == expected
    repairs.enqueuer.enqueue.assert_called_once()


# OCI error bodies and request headers can contain private data. Log only safe classifications.
def test_replacement_failure_logs_http_status_without_oci_error_body(monkeypatch, caplog):
    c = worker_case(monkeypatch)
    c.provider.run.side_effect = oci.exceptions.ServiceError(
        429, "TooManyRequests", {"opc-request-id": "synthetic-header"}, "synthetic private body"
    )
    c.repair.complete = Mock()
    c.repair.run(c.repair_id)
    assert (
        "error_type=ServiceError code=unclassified classification=http http_status=429"
        in caplog.text
    )
    assert "synthetic" not in caplog.text


# A fail-closed read guard still preserves the safely classified underlying OCI HTTP status.
def test_replacement_failure_logs_denial_wrapped_by_read_guard(monkeypatch, caplog):
    c = worker_case(monkeypatch)

    # Emulate the provider's conversion of a denied exact read to a safe local failure.
    def deny(plan, step, *, create_throttled=False):
        try:
            raise oci.exceptions.ServiceError(403, "Denied", {}, "synthetic private body")
        except oci.exceptions.ServiceError:
            raise ValueError("OCI_REFRESH_READ_UNVERIFIED") from None

    c.provider.run.side_effect = deny
    c.repair.complete = Mock()
    c.repair.run(c.repair_id)
    assert (
        "code=OCI_REFRESH_READ_UNVERIFIED classification=binding_mismatch http_status=403"
        in caplog.text
    )
    assert "synthetic" not in caplog.text


# A received throttle leaves the same repair queued. An early duplicate may not repeat the write.
def test_create_429_commits_backoff_and_resumes_the_exact_repair(monkeypatch):
    c = worker_case(monkeypatch)
    now = c.runtime.clock()
    c.repair.clock = Mock(return_value=now)
    c.repair.retry_enqueuer = Mock()
    c.intent = c.intent.model_copy(update={"expires_at": now + timedelta(minutes=5)})
    c.repair.locked.return_value = (c.row, NS(intent=c.intent), c.tables["otm_tenancy"][0])
    c.connection.scalar = Mock(return_value="verified")
    sends, retires = Mock(), Mock()

    # First attempt observes an explicit API throttle after the committed send boundary.
    def provider_run(plan, step, *, create_throttled):
        # Confirm retirement once before the provider starts account creation.
        def retire(fence, capture):
            assert fence()
            retires()
            capture(c.plan.cutover.subject.scim_id)

        # Fence each send and simulate throttling only on the original attempt.
        def create(fence, capture):
            assert fence()
            sends()
            if not create_throttled:
                raise ChildUserCreateThrottled("OCI_CHILD_USER_CREATE_THROTTLED")
            capture(c.result.subject)

        step("retire", retire, lambda receipt: receipt)
        step("create", create, lambda receipt: receipt)
        return c.result

    c.provider.run.side_effect = provider_run
    c.repair.run(c.repair_id)
    assert c.row["state"] == "queued"
    assert c.row["effect_knowledge"] == "known"
    assert len(c.tables["otm_operation_step"]) == 2
    create = c.tables["otm_operation_step"][-1]
    assert create["attempt_number"] == 2 and create["effect_knowledge"] == "none"
    assert create["inputs"]["create_throttles"][0]["status"] == 429
    assert create["inputs"]["create_throttles"][0]["attempt_id"] != str(
        create["current_attempt_id"]
    )
    c.repair.retry_enqueuer.enqueue.assert_called_once_with(
        c.connection, c.repair_id, delay_seconds=1, deduplicate=True
    )
    c.repair.run(c.repair_id)
    sends.assert_called_once()
    c.repair.clock.return_value = now + timedelta(seconds=2)
    c.repair.run(c.repair_id)
    assert c.row["state"] == "succeeded"
    assert sends.call_count == 2
    retires.assert_called_once()


# A later phase's delay still applies after a successfully retried account create.
def test_later_write_throttle_waits_after_verified_create(monkeypatch):
    c = worker_case(monkeypatch)
    now = c.runtime.clock()
    c.repair.clock = Mock(return_value=now)
    c.repair.retry_enqueuer = Mock()
    c.repair.create_step = Mock(
        return_value={
            "state": "verified",
            "effect_knowledge": "known",
            "inputs": {"create_retry_at": (now - timedelta(seconds=1)).isoformat()},
        }
    )
    c.repair.pending_write_retry = Mock(
        return_value={
            "inputs": {"write_retry_at": (now + timedelta(seconds=5)).isoformat()},
        }
    )
    c.repair.replace = Mock()
    c.repair.run(c.repair_id)
    c.repair.replace.assert_not_called()
    c.repair.retry_enqueuer.enqueue.assert_called_once_with(
        c.connection, c.repair_id, delay_seconds=5, deduplicate=True
    )
    c.repair.clock.return_value = now + timedelta(seconds=5)
    c.repair.run(c.repair_id)
    c.repair.replace.assert_called_once_with(c.repair_id)


# Exercise one Console POST at the signed SDK boundary and resume through the real worker journal.
def test_console_write_throttle_resumes_under_its_own_token(monkeypatch):
    from test_oci_write_transport import real_client

    c = worker_case(monkeypatch)
    now = c.runtime.clock()
    c.repair.clock = Mock(return_value=now)
    c.repair.retry_enqueuer = Mock()
    c.intent = c.intent.model_copy(update={"expires_at": now + timedelta(minutes=5)})
    c.repair.locked.return_value = (c.row, NS(intent=c.intent), c.tables["otm_tenancy"][0])
    c.connection.scalar = Mock(return_value="verified")
    client, transport = real_client(monkeypatch, "throttled")
    send_results = Mock()
    receipt = next(item for item in c.result.console_objects if item.logical_key == "allow")
    phase = "console_allow"

    # The SQL-backed pending selector is tested separately in the disposable PostgreSQL suite.
    def pending(connection, operation):
        return next(
            (
                row
                for row in c.tables["otm_operation_step"]
                if row["effect_knowledge"] == "none" and "write_retry_at" in row["inputs"]
            ),
            None,
        )

    c.repair.pending_write_retry = pending

    # The test provider uses the same explicit-gate/raw-SCIM combination as Console repair.
    def provider_run(plan, step, *, create_throttled, retry_phase=None):
        send_results(retry_phase)

        # Commit the phase before making one request, then publish the accepted receipt.
        def mutate(fence, capture):
            assert fence()
            client.base_client.call_api("/admin/v1/Rules", "POST", body="{}")
            capture(receipt)

        assert step(phase, mutate, lambda value: value) == receipt
        return c.result

    c.provider.run.side_effect = provider_run
    c.repair.run(c.repair_id)
    assert c.row["state"] == "queued" and len(transport.sent) == 1
    claimed = pending(None, None)
    assert claimed["inputs"]["write_retry_fingerprint"]
    c.repair.run(c.repair_id)
    assert len(transport.sent) == 1
    send_results.assert_called_once_with(None)
    c.repair.clock.return_value = now + timedelta(seconds=3)
    transport.mode = "success"
    c.repair.run(c.repair_id)
    assert c.row["state"] == "succeeded" and len(transport.sent) == 2
    assert send_results.call_args.args == (phase,)


# Exhaustion, lost authority, or an accepted receipt must never open a new write attempt.
@pytest.mark.parametrize("reason", ["exhausted", "expired", "no_authority", "receipt"])
def test_create_throttle_cannot_defer_outside_exact_admission(monkeypatch, reason):
    c = worker_case(monkeypatch)
    c.repair.retry_enqueuer = Mock()
    c.intent = c.intent.model_copy(
        update={
            "expires_at": c.runtime.clock() + timedelta(seconds=0 if reason == "expired" else 60)
        }
    )
    if reason == "no_authority":
        c.repair.current.return_value = None
    c.repair.create_step = Mock(
        return_value={
            "state": "running",
            "effect_knowledge": "unknown",
            "evidence_event_id": uuid4() if reason == "receipt" else None,
            "inputs": {"create_throttles": [None] * len(module.READ_DELAYS)}
            if reason == "exhausted"
            else {},
        }
    )
    assert not c.repair.defer_throttled_create(
        c.connection,
        c.row,
        NS(intent=c.intent),
        c.tables["otm_tenancy"][0],
        ChildUserCreateThrottled("OCI_CHILD_USER_CREATE_THROTTLED"),
    )
    c.repair.retry_enqueuer.enqueue.assert_not_called()
