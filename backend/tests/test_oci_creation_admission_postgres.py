"""OCI admission is atomic and registry-free until an actual child is independently bound."""

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_baseline_authoring import content
from test_local_auth_postgres import command as login_command
from test_organization_storage_postgres import factors, intake, login_case, organization_case

from otm.app import create_app
from otm.auth.http import COOKIE_NAME, BrowserSettings
from otm.configuration.contracts import PublishBaseline, SaveBaselineDraft
from otm.configuration.http import baseline_router
from otm.configuration.service import BaselineAuthoring
from otm.email_policy import MailPolicy
from otm.local_server import development_organization
from otm.organization.web import organization_router
from otm.providers.baseline_oci import OciBaselineQualifier
from otm.providers.discovery_oci import DiscoverySnapshot
from otm.recovery_console import RecoveryConsoleSettings
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import (
    audit_event,
    operation,
    operation_step,
    org_person,
    org_recommendation,
    org_workspace,
    tenancy,
    tenancy_membership,
)
from otm.tenancies.contracts import ImportInvitationRequest, OrganizationAction
from otm.tenancies.views import CreationRegion
from otm.tenancies.workflows_oci import OciOrganizationWorkflows

pytestmark = pytest.mark.postgres
__all__ = ["factors", "login_case", "organization_case"]


# A confirmed duplicate atomically restores eligibility and keeps the original audit/custody.
@pytest.mark.parametrize("stale_reservation", [False, True])
def test_confirmed_duplicate_releases_only_exact_reservation_and_preserves_history(
    oci_admission, stale_reservation, worker_engine=None
):
    import oci
    from sqlalchemy import update
    from test_creation_dispatch_postgres import prepare_bootstrap

    from otm.providers.creation_oci import ChildCreationBlocked, OciChildCreation
    from otm.tenancies.creation_dispatch import OciCreationDispatch

    x, c = oci_admission, oci_admission.c
    view = x.service.preview(c.principal, x.person.id)
    command = OrganizationAction(
        client_request_key=uuid4(),
        context=view.context,
        person_id=x.person.id,
        action="create_tenancy",
        name="takenchild",
        home_region="us-ashburn-1",
    )
    with c.engine.connect() as connection:
        before_reviews = (
            connection.execute(
                select(org_recommendation).where(
                    org_recommendation.c.person_id == x.person.id,
                    org_recommendation.c.status == "open",
                )
            )
            .mappings()
            .all()
        )
    accepted = x.service.act(c.principal, command)
    client = Mock()
    client.create_child_tenancy.side_effect = oci.exceptions.ServiceError(
        400, "InvalidParameter", {}, "Cloud account name already exists."
    )
    facade = OciChildCreation(
        x.provider, client, x.settings.activation_mail_policy, transport_guard=Mock()
    )
    authority = OciCreationDispatch(
        worker_engine if worker_engine is not None else c.engine,
        c.policy.workspace_id,
        c.clock,
        Mock(),
        facade,
        Mock(),
        Mock(),
    )
    custody = prepare_bootstrap(NS(worker=authority, identifier=accepted.operation_id, c=c))
    with c.engine.begin() as connection:
        original = dict(
            connection.execute(select(operation).where(operation.c.id == accepted.operation_id))
            .mappings()
            .one()
        )
        event_hashes = dict(
            connection.execute(
                select(audit_event.c.id, audit_event.c.data_hash).where(
                    audit_event.c.operation_id == accepted.operation_id
                )
            ).all()
        )
        if stale_reservation:
            connection.execute(
                update(org_person)
                .where(org_person.c.id == x.person.id)
                .values(pending_operation_id=None)
            )
    if stale_reservation:
        with pytest.raises(ChildCreationBlocked, match="RESERVATION_CHANGED"):
            authority.run(accepted.operation_id)
    else:
        authority.run(accepted.operation_id)
        authority.run(accepted.operation_id)
    with c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == accepted.operation_id))
            .mappings()
            .one()
        )
        person = (
            connection.execute(select(org_person).where(org_person.c.id == x.person.id))
            .mappings()
            .one()
        )
        current = dict(
            connection.execute(
                select(audit_event.c.id, audit_event.c.data_hash).where(
                    audit_event.c.operation_id == accepted.operation_id
                )
            ).all()
        )
        assert all(current[key] == value for key, value in event_hashes.items())
        assert row["current_intent_event_id"] == original["current_intent_event_id"]
        assert person["pending_operation_id"] is None
        assert (
            connection.scalar(
                select(func.count())
                .select_from(tenancy)
                .where(tenancy.c.workspace_id == c.policy.workspace_id)
            )
            == 0
        )
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == accepted.operation_id,
                    operation_step.c.step_key == "oci:create_child",
                )
            )
            .mappings()
            .one()
        )
        if stale_reservation:
            assert step["last_outcome"]["safe_code"] == "OCI_CREATE_DISPATCHED"
        else:
            assert row["state"] == "failed" and row["effect_knowledge"] == "known"
            assert step["last_outcome"]["safe_code"] == "OCI_CREATE_NAME_TAKEN"
            assert step["effect_knowledge"] == "none"
            reopened = set(
                connection.scalars(
                    select(org_recommendation.c.id).where(
                        org_recommendation.c.status == "open",
                        org_recommendation.c.person_id == x.person.id,
                    )
                ).all()
            )
            assert all(r["id"] in reopened for r in before_reviews if r["category"] == "actionable")
    client.create_child_tenancy.assert_called_once()
    custody.retire_bootstrap.assert_not_called()
    if not stale_reservation:
        from otm.tenancies.rejected_bootstrap_oci import RejectedBootstrapCleanup

        # Only the native write gate represents a send; acknowledgement precedes metadata readback.
        def schedule(*args, **kwargs):
            kwargs["before_send"].check_read()
            kwargs["before_send"]()
            kwargs["capture_receipt"]()

        custody.retire_bootstrap.side_effect = schedule
        cleaner = RejectedBootstrapCleanup(authority, custody)
        assert cleaner.run(accepted.operation_id) is True
        assert cleaner.run(accepted.operation_id) is True
        custody.retire_bootstrap.assert_called_once()
        with c.engine.begin() as connection:
            cleanup_step = (
                connection.execute(
                    select(operation_step).where(
                        operation_step.c.operation_id == accepted.operation_id,
                        operation_step.c.step_key == "oci:create_child",
                    )
                )
                .mappings()
                .one()
            )
            cleanup_proof = authority.step_evidence(connection, cleanup_step)
            assert cleanup_proof.safe_code == "OCI_CREATE_NAME_TAKEN"
            assert cleanup_proof.retirement.phase == "verified"
        from otm.operations.views import OperationQuery
        from otm.storage.operation_directory import SqlOperationDirectory

        historical = SqlOperationDirectory(c.engine).detail(
            c.policy.workspace_id, accepted.operation_id
        )
        assert historical.operation.target_label == "takenchild"
        page = SqlOperationDirectory(c.engine).directory(
            c.policy.workspace_id, OperationQuery(query=str(accepted.operation_id))
        )
        assert [item.target_label for item in page.items] == ["takenchild"]
        assert historical.creation_correction.person_id == x.person.id
        assert historical.creation_correction.name == "takenchild"
        assert historical.creation_correction.home_region == "us-ashburn-1"
        refreshed = x.service.preview(c.principal, x.person.id)
        assert "create_tenancy" in refreshed.actions
        next_request = command.model_copy(
            update={
                "client_request_key": uuid4(),
                "name": "availablechild",
                "context": refreshed.context,
            }
        )
        assert x.service.act(c.principal, next_request).operation_id != accepted.operation_id
        assert (
            SqlOperationDirectory(c.engine)
            .detail(c.policy.workspace_id, accepted.operation_id)
            .creation_correction
            is None
        )


# OCI directory and baseline reads work together without a legacy selection pointer.
# Real session, feed, publication and SQL projections prevent a mocked route hiding contract drift.
def test_oci_organization_http_preserves_published_baseline_with_no_legacy_pointer(oci_admission):
    x, c = oci_admission, oci_admission.c
    origin = "https://127.0.0.1:8445"
    organization = development_organization(
        c.store, c.clock, c.policy.workspace_id, "capture@example.test"
    )
    organization.workflows = x.service
    recipes = BaselineAuthoring(c.store, OciBaselineQualifier(), publication_mode="oci")
    published = recipes.read(c.principal).latest
    assert published is not None and published.publication_mode == "oci"
    with c.engine.connect() as connection:
        assert (
            connection.scalar(
                select(org_workspace.c.current_baseline_id).where(
                    org_workspace.c.id == c.policy.workspace_id
                )
            )
            is None
        )
    app = create_app(c.sessions, BrowserSettings(public_origin=origin))
    app.include_router(organization_router(organization))
    app.include_router(baseline_router(recipes))
    c.clock.return_value += timedelta(seconds=30)
    issued = c.service.sign_in(login_command(c))
    with TestClient(app, base_url=origin) as client:
        assert client.get("/api/organization").status_code == 401
        client.cookies.set(COOKIE_NAME, issued.handle.get_secret_value())
        response = client.get("/api/organization")
        assert response.status_code == 200
        data = response.json()
        assert data["provider_mode"] == "oci" and data["workflows_enabled"]
        assert x.person.email in {row["email"] for row in data["items"]}
        assert client.get("/api/configuration/baselines").json()["latest"]["id"] == str(
            published.id
        )
    x.provider.discover.assert_not_called()
    x.enqueuer.enqueue.assert_not_called()
    assert recipes.read(c.principal).latest == published


# Source and baseline are real PostgreSQL records; all provider calls are read-only synthetic
# responses.
@pytest.fixture
def oci_admission(organization_case):
    c = organization_case
    c.store.ingest(c.principal, intake(c))
    recipes = BaselineAuthoring(c.store, OciBaselineQualifier(), publication_mode="oci")
    draft = recipes.save(c.principal, SaveBaselineDraft(content=content()))
    recipes.publish(c.principal, PublishBaseline(baseline_id=draft.id, expected_revision=1))
    mail = MailPolicy(environment="local", email_override="capture@example.test")
    activation = MailPolicy(environment="local", email_override="activation@example.test")
    profile = NS(
        billing_currency="USD",
        resource_environment="development",
        enabled=True,
        allow_oracle_security_notices=True,
        policy_revision=uuid4(),
        organization_id="synthetic-org",
    )
    settings = NS(
        provider_mode="oci",
        oci_creation=profile,
        oci=NS(tenancy_ocid="ocid1.tenancy.oc1..syntheticparent"),
        recovery_console=RecoveryConsoleSettings(allowed_cidrs=["198.51.100.0/24"]),
        mail_policy=lambda: mail,
        activation_mail_policy=lambda: activation,
    )
    provider = Mock()
    provider.discover.return_value = DiscoverySnapshot(
        parent_tenancy_ocid=settings.oci.tenancy_ocid,
        organization_id=profile.organization_id,
        observed_at=c.clock(),
        regions=(CreationRegion(identifier="us-ashburn-1", name="Synthetic"),),
        tenancies=(),
    )
    enqueuer = Mock()
    service = OciOrganizationWorkflows(
        c.store,
        lambda: settings,
        lambda: provider,
        enqueuer,
        Mock(),
        name_check=Mock(return_value=True),
    )
    person = next(p for p in c.store.head(c.principal).people if p.email == "engineer@example.test")
    return NS(
        c=c, service=service, settings=settings, provider=provider, enqueuer=enqueuer, person=person
    )


# A lost create response leaves one durable claim across reopen and read-only reconciliation.
def test_import_invitation_reopens_after_lost_acknowledgement(oci_admission, monkeypatch):
    x, c = oci_admission, oci_admission.c
    x.settings.oci.region = "us-ashburn-1"
    x.service.import_organizations = Mock()
    sender = x.service.import_invitations = Mock()
    monkeypatch.setattr("otm.providers.import_invitation_oci.require_write_transport", Mock())
    view = x.service.preview(c.principal, x.person.id)
    request = ImportInvitationRequest(
        context=view.context,
        tenancy_ocid="ocid1.tenancy.oc1..syntheticexternal",
        tenancy_name="syntheticexternal",
    )
    sender.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[]))
    sender.create_sender_invitation.side_effect = TimeoutError()
    assert x.service.import_invitation(c.principal, x.person.id, request).state == "pending"
    reopened = x.service.preview(c.principal, x.person.id)
    assert (
        x.service.import_invitation(
            c.principal, x.person.id, request.model_copy(update={"context": reopened.context})
        ).state
        == "pending"
    )
    invitation = NS(
        id="synthetic-sender",
        compartment_id=x.settings.oci.tenancy_ocid,
        recipient_tenancy_id=request.tenancy_ocid,
        recipient_invitation_id="synthetic-recipient",
        status="PENDING",
        lifecycle_state="ACTIVE",
    )
    sender.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[invitation]))
    sender.get_sender_invitation.return_value = NS(data=invitation)
    result = x.service.import_invitation(
        c.principal,
        x.person.id,
        request.model_copy(update={"context": reopened.context, "observe_only": True}),
    )
    assert result.state == "sent" and result.recipient_invitation_id == "synthetic-recipient"
    sender.create_sender_invitation.assert_called_once()
    sender.get_sender_invitation.assert_called_once()
    with c.engine.connect() as connection:
        assert (
            connection.scalar(
                select(func.count())
                .select_from(audit_event)
                .where(
                    audit_event.c.workspace_id == c.policy.workspace_id,
                    audit_event.c.data["action"].astext == "send_import_invitation",
                )
            )
            == 1
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(tenancy)
                .where(
                    tenancy.c.workspace_id == c.policy.workspace_id,
                    tenancy.c.tenancy_ocid == request.tenancy_ocid,
                )
            )
            == 0
        )
    x.enqueuer.enqueue.assert_not_called()


# Admission freezes intent, reservation and queue together without inventing a tenancy or
# membership.
def test_oci_create_admission_and_replay_are_atomic(oci_admission):
    x, c = oci_admission, oci_admission.c
    view = x.service.preview(c.principal, x.person.id)
    assert "create_tenancy" in view.actions and "import_tenancy" not in view.actions
    assert view.creation_regions[0].identifier == "us-ashburn-1"
    command = OrganizationAction(
        client_request_key=uuid4(),
        context=view.context,
        person_id=x.person.id,
        action="create_tenancy",
        name="syntheticpilot",
        home_region="us-ashburn-1",
    )
    receipt = x.service.act(c.principal, command)
    assert receipt.provider_mode == "oci" and receipt.state == "queued"
    x.provider.discover.side_effect = RuntimeError("synthetic unavailable after acceptance")
    assert x.service.act(c.principal, command) == receipt
    x.enqueuer.enqueue.assert_called_once()
    with c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == receipt.operation_id))
            .mappings()
            .one()
        )
        data = connection.scalar(
            select(audit_event.c.data).where(audit_event.c.id == row["current_intent_event_id"])
        )["intent"]
        assert data["onboarding_version"] == 5 and data["target"]["tenancy_ocid"] is None
        assert data["oci_creation_request"]["name"] == "syntheticpilot"
        assert data["oci_owner_profile"] == "email-1"
        assert data["email_contacts"]["owner"]["original_email"] == x.person.email
        assert data["email_contacts"]["activation"]["effective_email"] == "activation@example.test"
        assert data["email_contacts"]["owner"]["effective_email"] == "capture@example.test"
        for table in (tenancy, tenancy_membership):
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(table)
                    .where(table.c.workspace_id == c.policy.workspace_id)
                )
                == 0
            )


# Missing controls, changed parents and off-menu regions cannot queue any child mutation.
@pytest.mark.parametrize("damage", ["paused", "notices", "recovery", "parent", "region"])
def test_oci_admission_rejects_unqualified_context(oci_admission, damage):
    x, c = oci_admission, oci_admission.c
    view = x.service.preview(c.principal, x.person.id)
    command = OrganizationAction(
        client_request_key=uuid4(),
        context=view.context,
        person_id=x.person.id,
        action="create_tenancy",
        name="syntheticpilot",
        home_region="us-ashburn-1" if damage != "region" else "us-phoenix-1",
    )
    if damage == "paused":
        x.settings.oci_creation.enabled = False
    elif damage == "notices":
        x.settings.oci_creation.allow_oracle_security_notices = False
    elif damage == "recovery":
        x.settings.recovery_console = None
    elif damage == "parent":
        x.provider.discover.return_value = x.provider.discover.return_value.model_copy(
            update={"parent_tenancy_ocid": "ocid1.tenancy.oc1..other"}
        )
    with pytest.raises(OrganizationConflict):
        x.service.act(c.principal, command)
    x.enqueuer.enqueue.assert_not_called()


# A failed preclaim job is visible and resumes only the same frozen request after an operator retry.
def test_preflight_failure_holds_without_writes_and_retry_preserves_intent(oci_admission):
    from unittest.mock import patch

    from otm.storage.tables import operation_step
    from otm.tenancies.creation_dispatch import OciCreationDispatch
    from otm.tenancies.creation_worker_oci import OciCreationWorker
    from otm.tenancies.onboarding_contracts import OnboardingCommand
    from otm.tenancies.onboarding_oci import OciOnboarding

    x, c = oci_admission, oci_admission.c
    view = x.service.preview(c.principal, x.person.id)
    command = OrganizationAction(
        client_request_key=uuid4(),
        context=view.context,
        person_id=x.person.id,
        action="create_tenancy",
        name="syntheticpilot",
        home_region="us-ashburn-1",
    )
    accepted = x.service.act(c.principal, command)
    policy, facade, preparation, queue = Mock(), Mock(), Mock(), Mock()
    authority = OciCreationDispatch(
        c.engine, c.policy.workspace_id, c.clock, policy, facade, Mock(), Mock()
    )
    control = OciOnboarding(c.store, authority, preparation, queue, lambda: x.settings)
    worker = OciCreationWorker(authority, preparation, Mock(), control, queue, Mock(), Mock())
    with c.engine.connect() as connection:
        frozen = connection.execute(
            select(operation.c.current_intent_event_id).where(
                operation.c.id == accepted.operation_id
            )
        ).scalar_one()
    with patch.object(
        authority, "_intent", side_effect=ValueError("synthetic changed qualification")
    ):
        worker.run(accepted.operation_id)
    held = control.get(c.principal, accepted.operation_id)
    assert held.state == "needs_attention" and held.issue_code == "OCI_CREATION_PREFLIGHT_BLOCKED"
    assert held.available_actions == ("retry_creation",) and held.public_key is None
    preparation.run.assert_not_called()
    facade.submit.assert_not_called()
    queue.enqueue.assert_not_called()
    # An older screen's read-reconciliation action cannot initiate a new external request.
    with pytest.raises(OrganizationConflict, match="ONBOARDING_PREVIEW_CHANGED"):
        control.act(
            c.principal,
            accepted.operation_id,
            OnboardingCommand(
                client_request_key=uuid4(), revision=held.revision, action="retry_oci"
            ),
        )
    queue.enqueue.assert_not_called()
    retry = OnboardingCommand(
        client_request_key=uuid4(), revision=held.revision, action="retry_creation"
    )
    resumed = control.act(c.principal, accepted.operation_id, retry)
    assert resumed.operation_id == accepted.operation_id and resumed.state == "queued"
    control.act(c.principal, accepted.operation_id, retry)
    queue.enqueue.assert_called_once()
    with c.engine.connect() as connection:
        stored = (
            connection.execute(select(operation).where(operation.c.id == accepted.operation_id))
            .mappings()
            .one()
        )
        assert stored["current_intent_event_id"] == frozen
        assert stored["state"] == "queued" and stored["effect_knowledge"] == "none"
        assert (
            connection.scalar(
                select(func.count())
                .select_from(operation_step)
                .where(operation_step.c.operation_id == accepted.operation_id)
            )
            == 0
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(operation)
                .where(operation.c.workspace_id == c.policy.workspace_id)
            )
            == 1
        )


# A newly unsupported historical recipe is rejected before persisting any new creation command.
def test_unsupported_historical_baseline_cannot_admit_oci_creation(oci_admission, monkeypatch):
    x, c = oci_admission, oci_admission.c
    view = x.service.preview(c.principal, x.person.id)
    command = OrganizationAction(
        client_request_key=uuid4(),
        context=view.context,
        person_id=x.person.id,
        action="create_tenancy",
        name="syntheticpilot",
        home_region="us-ashburn-1",
    )
    monkeypatch.setattr(
        "otm.tenancies.workflows_oci.OciBaselineQualifier.qualify",
        Mock(side_effect=ValueError("unsupported")),
    )
    with pytest.raises(OrganizationConflict, match="BASELINE_OCI_UNSUPPORTED"):
        x.service.act(c.principal, command)
    x.enqueuer.enqueue.assert_not_called()
    with c.engine.connect() as connection:
        assert (
            connection.scalar(
                select(func.count())
                .select_from(operation)
                .where(operation.c.workspace_id == c.policy.workspace_id)
            )
            == 0
        )


# A taken or unavailable public name probe leaves real operation, audit and person rows untouched.
@pytest.mark.parametrize("available", [False, None])
def test_public_name_preflight_has_zero_admission_effects(oci_admission, available):
    x, c = oci_admission, oci_admission.c
    view = x.service.preview(c.principal, x.person.id)
    command = OrganizationAction(
        client_request_key=uuid4(),
        context=view.context,
        person_id=x.person.id,
        action="create_tenancy",
        name="external-taken",
        home_region="us-ashburn-1",
    )
    with c.engine.connect() as connection:
        before_audit = connection.scalar(select(func.count()).select_from(audit_event))
        before_operations = connection.scalar(select(func.count()).select_from(operation))
        before_steps = connection.scalar(select(func.count()).select_from(operation_step))
        before_person = dict(
            connection.execute(select(org_person).where(org_person.c.id == x.person.id))
            .mappings()
            .one()
        )
        before_revision = connection.scalar(
            select(org_workspace.c.registry_revision).where(
                org_workspace.c.id == c.policy.workspace_id
            )
        )
    x.provider.reset_mock()
    x.service.name_check = Mock(return_value=available)
    with pytest.raises(
        OrganizationConflict,
        match="DISTINCT_TENANCY_NAME_REQUIRED"
        if available is False
        else "OCI_NAME_CHECK_UNAVAILABLE",
    ):
        x.service.act(c.principal, command)
    x.enqueuer.enqueue.assert_not_called()
    x.provider.discover.assert_not_called()
    with c.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(operation)) == before_operations
        assert connection.scalar(select(func.count()).select_from(operation_step)) == before_steps
        assert connection.scalar(select(func.count()).select_from(audit_event)) == before_audit
        assert (
            dict(
                connection.execute(select(org_person).where(org_person.c.id == x.person.id))
                .mappings()
                .one()
            )
            == before_person
        )
        assert (
            connection.scalar(
                select(org_workspace.c.registry_revision).where(
                    org_workspace.c.id == c.policy.workspace_id
                )
            )
            == before_revision
        )
