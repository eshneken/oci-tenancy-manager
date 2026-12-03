"""PostgreSQL fences duplicate creation and late results without live OCI calls."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from test_baseline_authoring import content
from test_creation_dispatch import creation_case
from test_organization_storage_postgres import factors, login_case, organization_case

from otm.audit.contracts import AuditQuery
from otm.configuration.contracts import PublishBaseline, SaveBaselineDraft
from otm.configuration.service import BaselineAuthoring
from otm.operations.contracts import ActorIdentity, IntentEventData, canonical_hash
from otm.providers.baseline_oci import OciBaselineQualifier
from otm.providers.creation_oci import OciChildCreation
from otm.providers.discovery_oci import DiscoverySnapshot
from otm.storage.audit_directory import SqlAuditDirectory
from otm.storage.tables import administrator, audit_event, operation, operation_step, org_workspace
from otm.tenancies.creation_dispatch import OciCreationDispatch
from otm.tenancies.views import CreationRegion

pytestmark = pytest.mark.postgres
__all__ = ["factors", "login_case", "organization_case"]


# Seed one frozen OCI intent under a real enrolled grant and published baseline, without a child.
@pytest.fixture
def dispatch_case(organization_case):
    c = organization_case
    service = BaselineAuthoring(c.store, OciBaselineQualifier(), publication_mode="oci")
    draft = service.save(c.principal, SaveBaselineDraft(content=content()))
    baseline = service.publish(
        c.principal, PublishBaseline(baseline_id=draft.id, expected_revision=1)
    )
    seed = creation_case()
    identifier, event_id = uuid4(), uuid4()
    grant_id, grant_revision = uuid4(), uuid4()
    actor = ActorIdentity(
        issuer="https://sso.example.test", subject="synthetic-operator", display_name="Operator"
    )
    intent = seed.intent.model_copy(
        update={
            "workspace_id": c.policy.workspace_id,
            "administrator_id": grant_id,
            "authorization_revision": grant_revision,
            "baseline": baseline,
            "oci_creation_request": seed.intent.oci_creation_request.model_copy(
                update={"request_key": identifier}
            ),
        }
    )
    frozen = IntentEventData(actor=actor, intent=intent)
    data = frozen.model_dump(mode="json")
    now = c.clock()
    with c.engine.begin() as connection:
        connection.execute(
            administrator.insert().values(
                id=grant_id,
                workspace_id=c.policy.workspace_id,
                identity_kind="corporate_sso",
                issuer=actor.issuer,
                subject=actor.subject,
                display_name=actor.display_name,
                status="active",
                authorization_revision=grant_revision,
                created_at=now,
                updated_at=now,
            )
        )
        connection.execute(
            operation.insert().values(
                id=identifier,
                workspace_id=c.policy.workspace_id,
                kind="organization_action",
                initiating_actor_subject=actor.key,
                initiating_actor_snapshot=actor.model_dump(mode="json"),
                responsible_actor_subject=actor.key,
                client_request_key=uuid4(),
                request_digest=canonical_hash(data),
                current_intent_revision=1,
                current_intent_event_id=event_id,
                state="queued",
                stage="Queued",
                effect_knowledge="none",
                revision=1,
                accepted_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        connection.execute(
            audit_event.insert().values(
                id=event_id,
                workspace_id=c.policy.workspace_id,
                operation_id=identifier,
                intent_revision=1,
                actor=actor.key,
                actor_subject=actor.key,
                actor_snapshot=actor.model_dump(mode="json"),
                kind="operation_intent",
                at=now,
                contract_version="operation-intent-1",
                data=data,
                data_hash=canonical_hash(data),
            )
        )
    discovery, client = Mock(), Mock()
    discovery.discover.return_value = DiscoverySnapshot(
        parent_tenancy_ocid=intent.parent_tenancy_ocid,
        organization_id=intent.organization_id,
        observed_at=now,
        regions=(CreationRegion(identifier=intent.home_region, name="Synthetic"),),
        tenancies=(),
    )
    facade = OciChildCreation(discovery, client, seed_mail, transport_guard=Mock())
    worker = OciCreationDispatch(
        c.engine, c.policy.workspace_id, c.clock, Mock(), facade, discovery, Mock()
    )
    return SimpleNamespace(
        c=c,
        identifier=identifier,
        grant_id=grant_id,
        worker=worker,
        client=client,
        discovery=discovery,
    )


# Match the synthetic frozen contact policy; it is independent of the enrolled local operator.
def seed_mail():
    from otm.email_policy import MailPolicy

    return MailPolicy(environment="local", email_override="capture@example.test")


# Seed authentic verified custody through the worker itself; no raw private material enters SQL.
def prepare_bootstrap(x):
    from test_vault_writer_oci import writer_case

    from otm.secrets.vault_writer_oci import SecretReference
    from otm.tenancies.bootstrap_oci import OciBootstrapPreparation

    writer = Mock()
    writer.scope = writer_case().scope
    writer.create.side_effect = lambda binding, value, token: SecretReference(
        binding=binding, secret_ocid=writer_case().secret.id, version_number=1
    )
    assert (
        OciBootstrapPreparation(x.worker, writer).run(x.identifier).safe_code
        == "OCI_BOOTSTRAP_VERIFIED"
    )
    return writer


# Duplicate delivery sends one request outside SQL transactions; cancellation cannot be undone.
@pytest.mark.parametrize("case", ["duplicate", "late_cancel", "revoked"])
def test_durable_dispatch_races_and_immutable_receipts(dispatch_case, case):
    x, c = dispatch_case, dispatch_case.c
    prepare_bootstrap(x)

    # Acquiring the workspace on an independent connection proves provider I/O holds no SQL lock.
    def create(*args, **kwargs):
        with c.engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout='250ms'"))
            connection.execute(
                select(org_workspace)
                .where(org_workspace.c.id == c.policy.workspace_id)
                .with_for_update()
            ).one()
            if case == "late_cancel":
                connection.execute(
                    update(operation)
                    .where(operation.c.id == x.identifier)
                    .values(
                        state="cancelled",
                        revision=operation.c.revision + 1,
                    )
                )
        return SimpleNamespace(status=202, headers={"opc-work-request-id": "synthetic-request"})

    x.client.create_child_tenancy.side_effect = create
    if case == "revoked":
        snapshot = x.discovery.discover.return_value

        # Revocation during preflight must win before the final egress authority check.
        def revoke():
            with c.engine.begin() as connection:
                connection.execute(
                    update(administrator)
                    .where(administrator.c.id == x.grant_id)
                    .values(
                        status="revoked",
                        revoked_at=c.clock(),
                        authorization_revision=uuid4(),
                    )
                )
            return snapshot

        x.discovery.discover.side_effect = revoke
        x.worker.run(x.identifier)
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(x.worker.run, [x.identifier, x.identifier]))
    with c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == x.identifier))
            .mappings()
            .one()
        )
        steps = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier,
                    operation_step.c.step_key == "oci:create_child",
                )
            )
            .mappings()
            .all()
        )
        events = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.operation_id == x.identifier,
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-creation-1",
                )
            )
            .mappings()
            .all()
        )
    assert len(steps) == 1 and len(events) == 2
    if case == "revoked":
        with c.engine.connect() as connection:
            assert (
                connection.scalar(
                    select(administrator.c.status).where(administrator.c.id == x.grant_id)
                )
                == "revoked"
            )
            assert (
                connection.scalar(
                    select(administrator.c.status).where(administrator.c.id == c.identifier)
                )
                == "active"
            )
        x.client.create_child_tenancy.assert_not_called()
        assert row["state"] == "needs_attention" and row["effect_knowledge"] == "none"
        assert steps[0]["last_outcome"]["safe_code"] == "OCI_CREATE_NOT_SENT"
    else:
        x.client.create_child_tenancy.assert_called_once()
        assert row["state"] == ("cancelled" if case == "late_cancel" else "waiting")
        assert steps[0]["last_outcome"]["safe_code"] == "OCI_CREATE_ACCEPTED"
        public = SqlAuditDirectory(c.engine).directory(
            c.policy.workspace_id, AuditQuery(category="operations")
        )
        assert (
            len([event for event in public.items if event.actor_name == "OCI onboarding worker"])
            == 4
        )
        assert "submission" not in public.model_dump_json()


# Native todo uniqueness is recovered inside a savepoint without aborting admission/result SQL.
def test_oci_native_followup_deduplication_keeps_transaction_usable(dispatch_case):
    from otm.storage.enqueue import ORGANIZATION_TASK, InspectionEnqueuer

    x, c = dispatch_case, dispatch_case.c
    queue = InspectionEnqueuer(queue="otm.test.creation", task=ORGANIZATION_TASK)
    with c.engine.begin() as connection:
        queue.enqueue(connection, x.identifier, delay_seconds=30, deduplicate=True)
        queue.enqueue(connection, x.identifier, delay_seconds=30, deduplicate=True)
        assert connection.scalar(text("SELECT 1")) == 1
        count = connection.scalar(
            text("SELECT count(*) FROM procrastinate_jobs WHERE queueing_lock = :binding"),
            {"binding": ORGANIZATION_TASK + ":" + str(x.identifier)},
        )
        assert count == 1
