"""Observed OCI children register atomically; API roles cannot forge worker provenance."""

from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from psycopg import sql
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError
from test_creation_dispatch_postgres import prepare_bootstrap
from test_oci_creation_admission_postgres import oci_admission
from test_organization_storage_postgres import factors, login_case, organization_case

from otm.providers.creation_contracts import ChildCreationSubmission, CreatedChildBinding
from otm.storage.tables import (
    audit_event,
    operation,
    org_person,
    org_workspace,
    tenancy,
    tenancy_membership,
)
from otm.tenancies.contracts import OrganizationAction
from otm.tenancies.creation_dispatch import OciCreationDispatch
from otm.tenancies.registry_oci import OciPendingRegistry

pytestmark = pytest.mark.postgres
__all__ = ["oci_admission", "organization_case", "login_case", "factors"]


# Admit through the real service, then replace only provider calls with exact synthetic results.
def observed_case(x, *, kind="individual"):
    c = x.c
    preview = x.service.preview(c.principal, x.person.id)
    accepted = x.service.act(
        c.principal,
        OrganizationAction(
            client_request_key=uuid4(),
            context=preview.context,
            person_id=x.person.id,
            action="create_tenancy",
            name="syntheticpilot",
            home_region="us-ashburn-1",
            tenancy_kind=kind,
        ),
    )
    worker = OciCreationDispatch(
        c.engine,
        c.policy.workspace_id,
        c.clock,
        Mock(),
        Mock(),
        x.provider,
        Mock(),
        verified_follow_up=Mock(),
    )
    y = NS(c=c, worker=worker, identifier=accepted.operation_id)
    prepare_bootstrap(y)
    claim = worker.claim(y.identifier)
    worker.publish(
        claim,
        ChildCreationSubmission(
            request_key=y.identifier,
            work_request_id="synthetic-work-request",
        ),
    )
    y.child = CreatedChildBinding(
        request_key=y.identifier,
        parent_tenancy_ocid=x.settings.oci.tenancy_ocid,
        organization_id=x.settings.oci_creation.organization_id,
        work_request_id="synthetic-work-request",
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        observed_name="syntheticpilot",
        requested_home_region="us-ashburn-1",
    )
    worker.observe = Mock(return_value=y.child)
    worker.observe_and_record(y.identifier)
    worker.verified_follow_up.assert_called_once()
    y.registry = OciPendingRegistry(worker)
    return y


# A verified real child gets one pending owner, exact native ID and one immutable audit on replay.
def test_observed_child_pending_registration_and_replay(oci_admission):
    x = oci_admission
    y = observed_case(x)
    with x.c.engine.connect() as connection:
        before = connection.scalar(
            select(org_workspace.c.registry_revision).where(
                org_workspace.c.id == x.c.policy.workspace_id,
            )
        )
    identifier = y.registry.run(y.identifier)
    assert y.registry.run(y.identifier) == identifier
    with x.c.engine.connect() as connection:
        child = (
            connection.execute(select(tenancy).where(tenancy.c.id == identifier)).mappings().one()
        )
        owner = (
            connection.execute(
                select(tenancy_membership).where(
                    tenancy_membership.c.tenancy_id == identifier,
                )
            )
            .mappings()
            .one()
        )
        assert (child["provider_mode"], child["status"], child["tenancy_ocid"]) == (
            "oci",
            "pending",
            y.child.tenancy_ocid,
        )
        assert owner["person_id"] == x.person.id
        assert owner["status"] == "pending" and owner["user_ocid"] is None
        assert (
            connection.scalar(
                select(org_workspace.c.registry_revision).where(
                    org_workspace.c.id == x.c.policy.workspace_id,
                )
            )
            == before + 1
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(audit_event)
                .where(
                    audit_event.c.operation_id == y.identifier,
                    audit_event.c.contract_version == "oci-registry-pending-1",
                )
            )
            == 1
        )


# Owner reservation drift leaves the real-child receipt intact but cannot register another owner.
def test_registry_conflict_preserves_cloud_proof(oci_admission):
    x = oci_admission
    y = observed_case(x)
    with x.c.engine.begin() as connection:
        connection.execute(
            update(org_person)
            .where(org_person.c.id == x.person.id)
            .values(
                pending_operation_id=None,
            )
        )
    with pytest.raises(ValueError, match="OCI_REGISTRY_OWNER_RESERVATION_CHANGED"):
        y.registry.run(y.identifier)
    with x.c.engine.connect() as connection:
        assert (
            connection.scalar(
                select(func.count())
                .select_from(tenancy)
                .where(
                    tenancy.c.workspace_id == x.c.policy.workspace_id,
                )
            )
            == 0
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(audit_event)
                .where(
                    audit_event.c.operation_id == y.identifier,
                    audit_event.c.data["safe_code"].astext == "OCI_CREATE_VERIFIED",
                )
            )
            == 1
        )


# Current API grants may append human audit, but cannot manufacture OCI worker outcome evidence.
def test_restricted_api_cannot_forge_oci_evidence(oci_admission):
    x = oci_admission
    y = observed_case(x)
    c, role = x.c, "otm_worker_fence_" + uuid4().hex[:12]
    with c.engine.connect() as connection:
        transaction = connection.begin()
        try:
            original = (
                connection.execute(
                    select(audit_event)
                    .where(
                        audit_event.c.operation_id == y.identifier,
                        audit_event.c.contract_version == "oci-creation-1",
                    )
                    .limit(1)
                )
                .mappings()
                .one()
            )
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            driver.execute(
                sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role))
            )
            driver.execute(
                sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(
                    sql.Identifier(role),
                )
            )
            driver.execute(
                sql.SQL("GRANT INSERT ON public.audit_event TO {}").format(
                    sql.Identifier(role),
                )
            )
            driver.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
            values = dict(original, id=uuid4())
            with pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"), connection.begin_nested():
                connection.execute(audit_event.insert().values(**values))
            # An existing human intent remains readable; no broader API outage is introduced.
            assert connection.scalar(select(operation.c.id).where(operation.c.id == y.identifier))
        finally:
            transaction.rollback()


# A verified first-child hold rechecks the same identities before a new, setup-only approval.
def test_existing_child_requalifies_without_creation_or_cleanup(oci_admission, monkeypatch):
    from test_vault_writer_oci import writer_case

    from otm.operations.contracts import ActorIdentity
    from otm.providers.onboarding_access_oci import ChildAdministratorTargets
    from otm.providers.onboarding_bootstrap_oci import ChildBootstrapProof
    from otm.providers.onboarding_identity_oci import ChildIdentityScope
    from otm.storage.tables import operation_step
    from otm.tenancies.bootstrap_oci import OciBootstrapPreparation
    from otm.tenancies.creation_worker_oci import OciCreationWorker
    from otm.tenancies.onboarding_contracts import OnboardingCommand, OnboardingHandoff
    from otm.tenancies.onboarding_oci import OciOnboarding

    x = oci_admission
    y = observed_case(x)
    y.registry.run(y.identifier)
    vault = Mock(scope=writer_case().scope)
    prep = OciBootstrapPreparation(y.worker, vault)
    controller = OciOnboarding(x.c.store, y.worker, prep, x.enqueuer, lambda: x.settings)
    job = OciCreationWorker(y.worker, prep, vault, controller, x.enqueuer, Mock(), Mock())
    job.observation(y.identifier, verified=True)
    with x.c.engine.begin() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == y.identifier))
            .mappings()
            .one()
        )
        principal = NS(actor=ActorIdentity.model_validate(row["initiating_actor_snapshot"]))
        public = prep._evidence(
            connection, prep._step(connection, y.identifier)
        ).preparation.public_key.public_pem
    # Use the authenticated existing administrator context; no real provider calls occur.
    principal = x.c.principal
    scope = ChildIdentityScope(
        parent_tenancy_ocid=y.child.parent_tenancy_ocid,
        tenancy_ocid=y.child.tenancy_ocid,
        domain_ocid="ocid1.domain.oc1..syntheticchild",
    )
    proof = ChildBootstrapProof(
        child=y.child,
        scope=scope,
        home_region="us-ashburn-1",
        bootstrap_user_ocid="ocid1.user.oc1..syntheticbootstrap",
        bootstrap_scim_id="a" * 32,
        activation_user_ocid="ocid1.user.oc1..syntheticactivation",
        activation_scim_id="b" * 32,
        public_key=public,
        administrator_targets=ChildAdministratorTargets(
            scope=scope,
            group_id="c" * 32,
            group_ocid="ocid1.group.oc1..syntheticadmins",
            role_id="d" * 32,
        ),
    )
    inspect = Mock(return_value=(proof, Mock()))
    monkeypatch.setattr("otm.tenancies.creation_worker_oci.inspect_child_bootstrap", inspect)
    handoff = OnboardingHandoff(
        tenancy_ocid=scope.tenancy_ocid,
        bootstrap_user_ocid=proof.bootstrap_user_ocid,
        activation_user_ocid=proof.activation_user_ocid,
    )
    view = controller.get(principal, y.identifier)
    controller.act(
        principal,
        y.identifier,
        OnboardingCommand(
            client_request_key=uuid4(),
            revision=view.revision,
            action="verify_handoff",
            handoff=handoff,
        ),
    )
    job.run(y.identifier)
    again = controller.get(principal, y.identifier)
    assert again.issue_code is None
    assert again.phase == "review" and again.available_actions == ("start_setup",)
    # Historical qualification holds still require the operator's fresh authenticated probe.
    with x.c.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == y.identifier)
            .values(
                wait_reason="oci_qualification",
                stage="Child setup paused for qualification",
                revision=operation.c.revision + 1,
            )
        )
    again = controller.get(principal, y.identifier)
    assert again.phase == "handoff" and again.available_actions == ("verify_handoff",)

    from otm.storage.organization import OrganizationConflict

    for field in ("bootstrap_user_ocid", "activation_user_ocid"):
        changed = handoff.model_copy(update={field: "ocid1.user.oc1..other"})
        with pytest.raises(OrganizationConflict, match="ONBOARDING_TARGET_CHANGED"):
            controller.act(
                principal,
                y.identifier,
                OnboardingCommand(
                    client_request_key=uuid4(),
                    revision=again.revision,
                    action="verify_handoff",
                    handoff=changed,
                ),
            )
        assert controller.get(principal, y.identifier).revision == again.revision
        assert controller.get(principal, y.identifier).available_actions == ("verify_handoff",)
    controller.act(
        principal,
        y.identifier,
        OnboardingCommand(
            client_request_key=uuid4(),
            revision=again.revision,
            action="verify_handoff",
            handoff=handoff,
        ),
    )
    job.run(y.identifier)
    reviewed = controller.get(principal, y.identifier)
    assert reviewed.phase == "review" and reviewed.available_actions == ("start_setup",)
    assert inspect.call_count == 2
    controller.act(
        principal,
        y.identifier,
        OnboardingCommand(
            client_request_key=uuid4(),
            revision=reviewed.revision,
            action="start_setup",
            confirm_cleanup=True,
        ),
    )
    with x.c.engine.connect() as connection:
        approvals = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.operation_id == y.identifier,
                    audit_event.c.contract_version == "oci-approval-1",
                )
            )
            .mappings()
            .all()
        )
        child_steps = (
            connection.execute(
                select(operation_step.c.step_key).where(
                    operation_step.c.operation_id == y.identifier
                )
            )
            .scalars()
            .all()
        )
        assert len(approvals) == 1
        assert approvals[0]["data"]["cleanup_confirmed"] is True
        assert set(child_steps) == {
            "oci:prepare_bootstrap",
            "oci:create_child",
            "oci:observe_child",
            "handoff",
            "oci:verify_handoff",
        }
    job.setup_runner.assert_not_called()
    y.worker.facade.create.assert_not_called()
    vault.create.assert_not_called()
    vault.delete.assert_not_called()
    # A setup read can time out before a write claim. Reuse the existing action and approval.
    job.setup_runner.side_effect = TimeoutError("synthetic setup preflight timeout")
    job.run(y.identifier)
    held = controller.get(principal, y.identifier)
    assert held.available_actions == ("retry_oci",)
    retried = controller.act(
        principal,
        y.identifier,
        OnboardingCommand(client_request_key=uuid4(), revision=held.revision, action="retry_oci"),
    )
    assert retried.operation_id == y.identifier and retried.state == "queued"
    # Persist only bounded error facts under the existing approved child; failure cannot resend.
    import oci

    from otm.operations.contracts import canonical_hash
    from otm.tenancies.setup_oci import OciChildSetupSteps
    from otm.tenancies.setup_oci_contracts import ChildSetupPlan
    from otm.tenancies.setup_oci_policy import user_input

    with x.c.engine.begin() as connection:
        row = y.worker._locked(connection, y.identifier)
        intent = y.worker._intent(connection, row, writing=False)
    frozen = user_input(intent, y.identifier, "automation")
    plan = ChildSetupPlan(
        step_key="oci:user:automation",
        scope=scope,
        inputs=frozen,
        input_hash=canonical_hash(frozen.model_dump(mode="json")),
    )
    kernel = OciChildSetupSteps(y.worker, recovery_policy=lambda: x.settings.recovery_console)

    # The synthetic SDK rejects after final authority checks and before any receipt exists.
    def reject(inputs, *, before_send, capture_receipt):
        before_send()
        raise oci.exceptions.ServiceError(
            400,
            "InvalidParameter",
            {"opc-request-id": "synthetic-private-request"},
            "synthetic-private-response",
        )

    mutate = Mock(side_effect=reject)
    assert kernel.run(y.identifier, plan, mutate=mutate, verify=Mock()) is None
    assert kernel.run(y.identifier, plan, mutate=mutate, verify=Mock()) is None
    mutate.assert_called_once()
    with x.c.engine.connect() as connection:
        retained = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == y.identifier,
                    operation_step.c.step_key == plan.step_key,
                )
            )
            .mappings()
            .one()
        )
        assert retained["effect_knowledge"] == "unknown"
        assert retained["last_outcome"]["http_status"] == 400
        assert len(retained["last_outcome"]["request_id_digest"]) == 64
        assert "synthetic-private-response" not in str(retained["last_outcome"])
    # The new immutable maintenance outcome cannot break either human-facing read directory.
    from otm.audit.contracts import AuditQuery
    from otm.storage.audit_directory import SqlAuditDirectory
    from otm.storage.operation_directory import SqlOperationDirectory

    with x.c.engine.begin() as connection:
        row = y.worker._locked(connection, y.identifier)
        historical = {
            "contract_version": "oci-operator-recovery-1",
            "safe_code": "OCI_SETUP_SUCCESSOR_APPROVED",
        }
        y.worker._audit(
            connection,
            row,
            NS(contract_version="oci-operator-recovery-1", model_dump=lambda **kw: historical),
        )
    detail = SqlOperationDirectory(x.c.engine).detail(kernel.workspace, y.identifier)
    assert detail.operation.kind == "organization_action"
    assert any(
        e.summary == "Historical onboarding record" and e.safe_code is None for e in detail.events
    )
    audit = SqlAuditDirectory(x.c.engine).directory(kernel.workspace, AuditQuery(page_size=100))
    assert any(
        e.summary == "Historical onboarding record" and e.safe_code is None for e in audit.items
    )


# A verified child resolves a stale observation hold on first registration or exact replay.
# Existing creation/error audit records remain immutable and no provider mutation is attempted.
@pytest.mark.parametrize("registered", [False, True])
def test_verified_child_resumes_handoff_after_observation_hold(oci_admission, registered):
    x = oci_admission
    y = observed_case(x)
    if registered:
        y.registry.run(y.identifier)
    with x.c.engine.begin() as connection:
        original = dict(
            connection.execute(
                select(audit_event.c.id, audit_event.c.data_hash).where(
                    audit_event.c.operation_id == y.identifier
                )
            ).all()
        )
        connection.execute(
            update(operation)
            .where(operation.c.id == y.identifier)
            .values(
                state="needs_attention",
                stage="OCI creation observation needs attention",
                wait_reason="oci_creation",
                effect_knowledge="unknown",
                revision=operation.c.revision + 1,
            )
        )
    result = y.registry.run(y.identifier)
    assert y.registry.run(y.identifier) == result
    with x.c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == y.identifier))
            .mappings()
            .one()
        )
        assert row["state"] == "waiting" and row["wait_reason"] == "onboarding_handoff"
        assert row["effect_knowledge"] == "known"
        assert row["stage"] == "Activate tenancy and set up bootstrap access"
        after = dict(
            connection.execute(
                select(audit_event.c.id, audit_event.c.data_hash).where(
                    audit_event.c.operation_id == y.identifier
                )
            ).all()
        )
        assert all(after.get(key) == value for key, value in original.items())
        assert (
            connection.scalar(
                select(func.count())
                .select_from(tenancy)
                .where(tenancy.c.operation_id == y.identifier)
            )
            == 1
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(tenancy_membership)
                .where(tenancy_membership.c.operation_id == y.identifier)
            )
            == 1
        )
    y.worker.facade.submit.assert_not_called()
