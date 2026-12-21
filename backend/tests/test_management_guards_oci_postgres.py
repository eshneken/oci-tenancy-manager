"""Real worker-role registration and activation must commit without relaxing OCI provenance."""

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import UUID, uuid4, uuid5

import oci
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, event, func, select, text, update
from sqlalchemy.exc import DBAPIError
from test_finalization_oci import finalization_case
from test_local_auth_postgres import command as login_command
from test_oci_creation_admission_postgres import oci_admission
from test_oci_pending_registry_postgres import observed_case
from test_operation_responsibility_postgres import colleague
from test_organization_storage_postgres import factors, login_case, organization_case

from otm.app import create_app
from otm.auth.http import COOKIE_NAME, BrowserSettings
from otm.local_server import development_organization
from otm.operations.contracts import (
    InspectionPolicy,
    IntentEventData,
    canonical_hash,
)
from otm.operations.responsibility import ResponsibilityCommand, take_responsibility
from otm.organization.web import organization_router
from otm.providers.administrator_access import AdministratorCheck, AdministratorResult
from otm.providers.automation_keys import AutomationKeyCheck
from otm.providers.onboarding_access_oci import public_fingerprint
from otm.providers.onboarding_identity_oci import ChildUserRequest
from otm.providers.onboarding_retirement_oci import (
    RETIREMENT_KEYS,
    ChildRetirementInput,
    ChildRetirementReceipt,
    retirement_keys,
)
from otm.providers.recovery_console import RecoveryConsoleCheck, RecoveryConsoleResult
from otm.providers.required_user_oci import OciRequiredUserInspection
from otm.storage.enqueue import PRESENCE_TASK, SIGNING_KEY_TASK, InspectionEnqueuer, workspace_queue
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
from otm.tenancies.finalization_oci import OciChildFinalization
from otm.tenancies.finalization_oci_contracts import OciFinalizationEvidence
from otm.tenancies.management_oci import OciManagementGenesis
from otm.tenancies.management_registration_oci import (
    management_identifiers,
    register_child_management,
)
from otm.tenancies.onboarding import load_intent
from otm.tenancies.presence import PresenceChecks
from otm.tenancies.presence_contracts import PresenceCheckRequest
from otm.tenancies.presence_worker import UserPresenceWorker
from otm.tenancies.setup_oci import OciChildSetupSteps
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan
from otm.tenancies.workflows_oci import OciOrganizationWorkflows

pytestmark = pytest.mark.postgres
__all__ = ["oci_admission", "organization_case", "login_case", "factors"]


# Inspect both constant login and shared lifecycle grants when assembling disposable test roles.
def runtime_grant_source():
    root = Path(__file__).resolve().parents[1] / "src/otm"
    return "\n".join(
        (root / file).read_text() for file in ("local_development.py", "lifecycle_grants.py")
    )


# Use the deployed worker's grants rather than an owner connection that could conceal privilege
# errors. Extract only its constant GRANT statements; no local services or OCI calls are started.
@pytest.fixture
def management_worker(oci_admission):
    import ast

    x = oci_admission
    role = "otm_management_worker_" + uuid4().hex[:12]
    reviewer = "otm_import_reviewer_" + uuid4().hex[:12]
    source = runtime_grant_source()
    grants = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if value.startswith("GRANT ") and "otm_local_worker" in value:
                grants.append(
                    value.replace("otm_local_api,otm_local_worker", role).replace(
                        "otm_local_worker", role
                    )
                )
    with x.c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for grant in grants:
            driver.execute(grant)
        identifier = sql.Identifier(reviewer)
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(identifier))
        for statement in (
            "GRANT USAGE ON SCHEMA public TO {}",
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}",
            "GRANT INSERT ON public.otm_tenancy_membership TO {}",
            "GRANT UPDATE(imported_access,user_ocid,compartment_ocid,compartment_name) "
            "ON public.otm_tenancy_membership TO {}",
            "GRANT UPDATE(pending_operation_id,setup_required) ON public.org_person TO {}",
            "GRANT UPDATE(registry_revision) ON public.org_workspace TO {}",
        ):
            driver.execute(sql.SQL(statement).format(identifier))
    worker = create_engine(x.c.engine.url, connect_args={"options": "-c role=" + role})
    try:
        yield NS(x=x, engine=worker, role=role, reviewer=reviewer)
    finally:
        worker.dispose()
        with x.c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(reviewer)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(reviewer)))


# Admit through the actual import action and exercise startup with the worker's deployed grants.
def imported_case(w, kind):
    from test_creation_dispatch_postgres import prepare_bootstrap

    from otm.providers.import_parent_oci import ImportParentObservation
    from otm.tenancies.contracts import OrganizationAction
    from otm.tenancies.creation_dispatch import OciCreationDispatch
    from otm.tenancies.registry_oci import OciPendingRegistry

    x = w.x
    x.service.import_organizations = Mock()
    x.settings.oci.region = "us-ashburn-1"
    view = x.service.preview(x.c.principal, x.person.id)
    child = "ocid1.tenancy.oc1..syntheticexternal"
    x.service.check_import_connection = Mock(
        return_value=ImportParentObservation(
            parent_tenancy_ocid=x.settings.oci.tenancy_ocid,
            organization_id=x.settings.oci_creation.organization_id,
            tenancy_ocid=child,
            observed_name="externaltenancy",
            observed_at=x.c.clock(),
        )
    )
    command = OrganizationAction(
        action="import_tenancy",
        client_request_key=uuid4(),
        person_id=x.person.id,
        context=view.context,
        import_ocid=child,
        home_region="us-ashburn-1",
        tenancy_kind=kind,
    )
    accepted = x.service.act(x.c.principal, command)
    assert x.service.act(x.c.principal, command) == accepted
    worker = OciCreationDispatch(
        w.engine,
        x.c.policy.workspace_id,
        x.c.clock,
        Mock(),
        Mock(),
        x.provider,
        Mock(),
    )
    with w.engine.begin() as connection:
        row = worker._locked(connection, accepted.operation_id)
        intent = worker._intent(connection, row, writing=False)
    y = NS(c=x.c, identifier=accepted.operation_id, worker=worker, child=intent.oci_import_child)
    prepare_bootstrap(y)
    y.registry = OciPendingRegistry(worker)
    return y


# Synthetic provider facts stand in for network calls only. Genuine admission, immutable worker
# audit records, SQL triggers, native queue admission, registration and activation remain real.
def guarded_case(w, monkeypatch, *, age_days=0, kind="individual", imported=False):
    x = w.x
    y = imported_case(w, kind) if imported else observed_case(x, kind=kind)
    child_id = y.registry.run(y.identifier)
    p = finalization_case(monkeypatch)
    with x.c.engine.connect() as connection:
        row = dict(
            connection.execute(select(operation).where(operation.c.id == y.identifier))
            .mappings()
            .one()
        )
        intent = load_intent(connection, row, onboarding_only=False).intent
        bootstrap = connection.scalar(
            select(audit_event.c.data).where(
                audit_event.c.id
                == connection.scalar(
                    select(operation_step.c.evidence_event_id).where(
                        operation_step.c.operation_id == y.identifier,
                        operation_step.c.step_key == "oci:prepare_bootstrap",
                    )
                )
            )
        )
    mapping = {
        str(p.identifier): str(y.identifier),
        p.worker.workspace: x.c.policy.workspace_id,
        str(p.genesis.tenancy_id): str(child_id),
        str(p.genesis.intent_event_id): str(row["current_intent_event_id"]),
        p.handoff.scope.parent_tenancy_ocid: y.child.parent_tenancy_ocid,
        p.handoff.scope.tenancy_ocid: y.child.tenancy_ocid,
        p.genesis.required_users.organization_id: y.child.organization_id,
    }
    for reference in (p.genesis.signer.credential, p.genesis.recovery.reference):
        mapping[reference.secret_ocid] = reference.secret_ocid + y.identifier.hex
    for purpose in ("automation", "recovery", "bootstrap"):
        mapping[str(uuid5(p.identifier, purpose + "-credential"))] = str(
            uuid5(y.identifier, purpose + "-credential")
        )
    for key, value in management_identifiers(p.identifier).items():
        mapping[str(value)] = str(management_identifiers(y.identifier)[key])

    # Exact recursive substitution keeps synthetic identity bindings internally consistent.
    def rebind(value):
        if isinstance(value, dict):
            return {key: rebind(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [rebind(item) for item in value]
        return mapping.get(value, value) if isinstance(value, str) else value

    raw = rebind(p.genesis.model_dump(mode="json"))
    for purpose, request in (
        ("automation", raw["signer"]["request"]),
        ("recovery", raw["recovery_input"]["request"]),
    ):
        original = (
            p.genesis.signer.request
            if purpose == "automation"
            else p.genesis.recovery_input.request
        )
        mapping[original.marker] = ChildUserRequest.model_validate_json(json.dumps(request)).marker
    raw = rebind(p.genesis.model_dump(mode="json"))
    raw["signer"]["child"] = y.child.model_dump(mode="json")
    genesis = OciManagementGenesis.model_validate_json(json.dumps(raw))
    handoff = p.handoff.model_copy(
        update={
            "child": y.child,
            "scope": genesis.signer.subject.scope,
            "administrator_targets": genesis.signer.group.targets,
            **({"activation_user_ocid": None, "activation_scim_id": None} if imported else {}),
        }
    )
    owner = p.owner.model_copy(update={"scope": handoff.scope})
    # Match the authentic source child's public key, preserving the bootstrap reference unchanged.
    handoff = handoff.model_copy(
        update={"public_key": bootstrap["preparation"]["public_key"]["public_pem"]}
    )
    y.worker.engine = w.engine
    # Provider setup times predate enrollment; each real audit gets a later clock tick.
    now = max(x.c.clock(), genesis.signer.material_created_at) + timedelta(days=age_days, seconds=2)
    ticks = iter(now + timedelta(microseconds=i) for i in range(10000))
    y.worker.clock = lambda: next(ticks)
    kernel = OciChildSetupSteps(y.worker)
    scope = handoff.scope.model_dump(mode="json")
    facts, source_ids = {}, []

    # This isolated fixture writes nonsecret provider receipts in the same protected envelope as
    # production. Initial setup adapters have separate tests; the DB must authenticate these bytes.
    def record(connection, key, payload, contract="oci-setup-1", kind="oci_onboarding"):
        data = dict(payload, contract_version=contract, operation_id=str(y.identifier))
        evidence = NS(model_dump=lambda **kwargs: data, contract_version=contract)
        identifier = y.worker._audit(connection, row, evidence)
        connection.execute(
            operation_step.insert().values(
                workspace_id=x.c.policy.workspace_id,
                operation_id=y.identifier,
                intent_revision=row["current_intent_revision"],
                intent_event_id=row["current_intent_event_id"],
                step_key=key,
                command_kind=kind,
                contract_version=contract,
                inputs=data.get("plan", {}),
                state="verified",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=data.get("attempt_id", uuid4()),
                effect_knowledge="none" if key == "oci:verify_handoff" else "known",
                last_outcome=data,
                verified_at=y.worker.clock(),
                evidence_event_id=identifier,
            )
        )
        return identifier

    with w.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == y.identifier)
            .values(state="queued", wait_reason="oci_finalize")
        )
        row["state"], row["wait_reason"] = "queued", "oci_finalize"
        purposes = ("automation", "recovery") if imported else ("automation", "recovery", "owner")
        for purpose in purposes:
            subject = (
                genesis.signer.subject
                if purpose == "automation"
                else genesis.recovery.subject
                if purpose == "recovery"
                else owner
            )
            request = (
                genesis.signer.request
                if purpose == "automation"
                else genesis.recovery_input.request
            )
            key = "oci:user:" + purpose
            inputs = {
                "request": request.model_dump(mode="json"),
                "credential": None,
                "material_digest": None,
            }
            plan = {"step_key": key, "scope": scope, "inputs": inputs}
            payload = dict(
                safe_code="OCI_SETUP_VERIFIED",
                operation_revision=row["revision"],
                attempt_id=str(uuid4()),
                plan=plan,
                receipt=subject.model_dump(mode="json"),
            )
            source_ids.append(record(connection, key, payload))
            facts[key] = NS(receipt=subject)
            for name in ("group", "role"):
                key = f"oci:access:{purpose}:{name}"
                receipt = getattr(genesis.signer, name).model_dump(mode="json")
                plan = {"step_key": key, "scope": scope, "inputs": {}}
                source_ids.append(
                    record(connection, key, dict(payload, plan=plan, receipt=receipt))
                )
        for key, receipt, inputs in (
            ("oci:access:automation:key", genesis.signer.key, {}),
            (
                "oci:set_recovery_password",
                genesis.recovery,
                {"user": genesis.recovery_input.model_dump(mode="json")},
            ),
            ("oci:console:policy", genesis.signer.group, {}),
        ):
            plan = {"step_key": key, "scope": scope, "inputs": inputs}
            source_ids.append(
                record(
                    connection,
                    key,
                    dict(payload, plan=plan, receipt=receipt.model_dump(mode="json")),
                )
            )
        baseline_keys = ("policy", "quota", "budget", "namespace") + tuple(
            key
            for tag in intent.baseline.content.tag_defaults
            for key in ("tag:" + tag.key, "default:" + tag.key)
        )
        for name in baseline_keys:
            key = "oci:baseline:" + canonical_hash(name)
            plan = {
                "step_key": key,
                "scope": scope,
                "baseline_id": str(intent.baseline.id),
                "inputs": {"logical_key": name},
            }
            source_ids.append(record(connection, key, dict(payload, plan=plan)))
        record(
            connection,
            "oci:prepare_automation",
            {
                "safe_code": "OCI_BOOTSTRAP_VERIFIED",
                "reference": genesis.signer.credential.model_dump(mode="json"),
                "preparation": {
                    "material_created_at": genesis.signer.model_dump(mode="json")[
                        "material_created_at"
                    ],
                    "material_digest": genesis.signer.material_digest,
                },
            },
            "oci-bootstrap-1",
        )
        manifest = None
        if imported:
            manifest = synthetic_import_manifest(x, intent, owner, handoff)
            facts["import_manifest"] = manifest
        handoff_event = record(
            connection,
            "oci:verify_handoff",
            {
                "safe_code": "OCI_HANDOFF_VERIFIED",
                "proof": handoff.model_dump(mode="json"),
                **(
                    {
                        "import_inventory": manifest.inventory.model_dump(mode="json"),
                        "import_account_names": {
                            account.user_ocid: "Synthetic Existing User"
                            for account in manifest.inventory.users
                        },
                    }
                    if imported
                    else {}
                ),
            },
            "oci-handoff-1",
        )
        if manifest is not None:
            from otm.tenancies.directory import registry_state
            from otm.tenancies.handoff_oci_contracts import OciSetupApproval
            from otm.tenancies.import_adoption import reserve

            handoff_hash = connection.scalar(
                select(audit_event.c.data_hash).where(audit_event.c.id == handoff_event)
            )
            approval = OciSetupApproval(
                operation_id=y.identifier,
                intent_event_id=row["current_intent_event_id"],
                baseline_id=intent.baseline.id,
                handoff_event_id=handoff_event,
                handoff_hash=handoff_hash,
                recovery_policy_fingerprint=intent.recovery_console_fingerprint,
                client_request_key=uuid4(),
                request_hash="a" * 64,
                cleanup_confirmed=True,
                import_manifest=manifest,
            )
            data = approval.model_dump(mode="json")
            connection.execute(
                audit_event.insert().values(
                    id=uuid4(),
                    workspace_id=x.c.policy.workspace_id,
                    operation_id=y.identifier,
                    actor=row["responsible_actor_subject"],
                    actor_subject=row["responsible_actor_subject"],
                    actor_snapshot=row["initiating_actor_snapshot"],
                    kind="onboarding_action",
                    contract_version=approval.contract_version,
                    at=y.worker.clock(),
                    data=data,
                    data_hash=canonical_hash(data),
                )
            )
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(w.reviewer)))
            reserve(
                connection,
                registry_state(connection, x.c.policy.workspace_id),
                row,
                intent,
                manifest,
                y.worker.clock(),
            )
            driver.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(w.role)))
        command = p.command.model_copy(update={"revision": row["revision"] - 1})
        command = command.model_dump(mode="json")
        consent_data = {**p.consent["data"], "request_hash": canonical_hash(command)}
        consent_id = uuid4()
        connection.execute(
            audit_event.insert().values(
                id=consent_id,
                workspace_id=x.c.policy.workspace_id,
                operation_id=y.identifier,
                intent_revision=None,
                actor=row["responsible_actor_subject"],
                actor_subject=row["responsible_actor_subject"],
                actor_snapshot=row["initiating_actor_snapshot"],
                kind="onboarding_action",
                contract_version="onboarding-1",
                at=y.worker.clock(),
                data=consent_data,
                data_hash=canonical_hash(consent_data),
            )
        )
        connection.execute(
            operation_step.insert().values(
                workspace_id=x.c.policy.workspace_id,
                operation_id=y.identifier,
                intent_revision=row["current_intent_revision"],
                intent_event_id=row["current_intent_event_id"],
                step_key="retire_temporary",
                command_kind="onboarding",
                contract_version="onboarding-1",
                inputs={
                    "command": command,
                    "tenancy_ocid": y.child.tenancy_ocid,
                    "baseline_id": str(intent.baseline.id),
                },
                state="running",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=uuid4(),
                effect_knowledge="known",
                last_outcome=consent_data,
                evidence_event_id=consent_id,
            )
        )
    genesis = genesis.model_copy(update={"source_event_ids": tuple(source_ids)})
    sources = (
        intent,
        genesis.signer,
        genesis.required_users,
        genesis.recovery,
        genesis.recovery_input,
        tuple(source_ids),
    )
    monkeypatch.setattr(
        "otm.tenancies.management_registration_oci.management_setup_sources",
        Mock(return_value=sources),
    )
    monkeypatch.setattr("otm.tenancies.management_registration_oci.load_intent", load_intent)
    monkeypatch.setattr("otm.tenancies.finalization_oci.load_intent", load_intent)
    policy = InspectionPolicy(
        workspace_id=x.c.policy.workspace_id,
        policy_revision=intent.policy_revision,
        organization_id=intent.organization_id,
        parent_tenancy_ocid=intent.parent_tenancy_ocid,
        access_binding_id=uuid4(),
    )
    enqueuer = InspectionEnqueuer(
        queue=workspace_queue(x.c.policy.workspace_id), task=SIGNING_KEY_TASK
    )
    return NS(
        w=w,
        y=y,
        intent=intent,
        genesis=genesis,
        handoff=handoff,
        owner=owner,
        kernel=kernel,
        policy=policy,
        enqueuer=enqueuer,
        facts=facts,
        record=record,
        bootstrap=bootstrap,
        consent_id=consent_id,
        row=row,
    )


# Include one verified administrator and one ordinary member with an existing root scope.
def synthetic_import_manifest(x, intent, owner, handoff):
    from otm.tenancies.import_contracts import (
        AdoptedIdentity,
        AdoptedMember,
        ExistingAccessInventory,
        ExistingIdentity,
        ExistingScope,
        ImportManifest,
    )

    member_person = next(
        p for p in x.c.store.head(x.c.principal).people if p.email == "one@example.test"
    )
    root = ExistingScope(ocid=handoff.scope.tenancy_ocid, name="Root compartment", kind="root")
    identities = tuple(
        ExistingIdentity(
            user_ocid=identifier,
            scim_id=scim,
            user_name=email,
            email=email,
            administrator=admin,
            scopes=(root,),
            policy_hash="a" * 64,
        )
        for identifier, scim, email, admin in (
            (owner.user_ocid, owner.scim_id, x.person.email, True),
            ("ocid1.user.oc1..externalmember", "9" * 32, member_person.email, False),
        )
    )
    inventory = ExistingAccessInventory(
        tenancy_ocid=root.ocid,
        domain_ocid=handoff.scope.domain_ocid,
        complete=True,
        users=identities,
    )
    people = [(intent.pending_association_id, intent.target.person_id, identities[0])]
    if intent.tenancy_kind == "shared":
        people.append((uuid4(), member_person.id, identities[1]))
    return ImportManifest(
        inventory=inventory,
        members=tuple(
            AdoptedMember(
                association_id=association_id,
                person_id=person_id,
                access=AdoptedIdentity(domain_ocid=inventory.domain_ocid, identity=identity),
            )
            for association_id, person_id, identity in people
        ),
    )


# Provider retirement calls are synthetic; their typed exact-target receipts are immutable and
# subsequently reauthenticated by the production activation method and real database guards.
def retirement_receipts(c):
    with c.w.engine.begin() as connection:
        for name in retirement_keys(c.handoff):
            from otm.secrets.vault_writer_oci import SecretReference

            reference = SecretReference.model_validate_json(json.dumps(c.bootstrap["reference"]))
            inputs = ChildRetirementInput(
                logical_key=name,
                handoff=c.handoff,
                protected=(c.genesis.signer.subject, c.genesis.recovery.subject)
                + (() if "import_manifest" in c.facts else (c.owner,)),
                reference=reference if name == "bootstrap_secret" else None,
                deletion_at=c.y.worker.clock() + timedelta(days=14)
                if name == "bootstrap_secret"
                else None,
            )
            plan = ChildSetupPlan(
                step_key="oci:retire:" + name,
                scope=c.handoff.scope,
                inputs=inputs,
                input_hash=canonical_hash(inputs.model_dump(mode="json")),
            )
            target = (
                reference.secret_ocid
                if name == "bootstrap_secret"
                else c.handoff.bootstrap_user_ocid + "/" + public_fingerprint(c.handoff.public_key)
                if name == "bootstrap_key"
                else c.handoff.bootstrap_scim_id
                if name == "bootstrap_user"
                else c.handoff.activation_scim_id
            )
            proof = ChildSetupEvidence(
                safe_code="OCI_SETUP_VERIFIED",
                operation_id=c.y.identifier,
                attempt_id=uuid4(),
                operation_revision=c.row["revision"],
                plan=plan,
                receipt=ChildRetirementReceipt(
                    logical_key=name,
                    scope=c.handoff.scope,
                    resource_id=target,
                    deletion_at=inputs.deletion_at,
                ),
            )
            c.record(connection, plan.step_key, proof.model_dump(mode="json"))


# Exercise the complete DB publication path as the real restricted worker, including the pending
# owner and person reservation. An advancing clock catches accidental audit/row timestamp equality.
def activate_guarded(
    management_worker, monkeypatch, *, age_days=0, kind="individual", imported=False, takeover=False
):
    c = guarded_case(
        management_worker, monkeypatch, age_days=age_days, kind=kind, imported=imported
    )
    if takeover:
        x, account = c.w.x, c.w.x.c
        replacement = colleague(
            NS(
                engine=account.engine,
                clock=account.clock,
                policy=account.policy,
                principal=account.principal,
                workflow=x.service,
                loader=None,
                provider=x.provider,
            ),
            "Replacement",
        )
        service = OciOrganizationWorkflows(
            replacement.store,
            x.service.settings_loader,
            x.service.discovery_factory,
            x.enqueuer,
            x.service.onboarding_service,
        )
        # Hold the synthetic finalization and claim through the authenticated API service.
        with c.w.engine.begin() as connection:
            frozen = load_intent(connection, c.row, onboarding_only=False)
            connection.execute(
                update(operation)
                .where(operation.c.id == c.row["id"])
                .values(state="needs_attention")
            )
        reviewed_revision = c.row["revision"]
        command = ResponsibilityCommand(
            client_request_key=uuid4(), expected_revision=reviewed_revision
        )
        receipt = take_responsibility(service, replacement.principal, c.row["id"], command)
        assert receipt.provider_mode == "oci" and receipt.state == "needs_attention"
        # Explicit resume has its own revision. The restricted worker must accept the new live
        # grant and the preserved, earlier approvals when certifying this exact operation.
        with c.w.engine.begin() as connection:
            c.row.update(
                revision=reviewed_revision + 2,
                responsible_actor_subject=replacement.principal.actor.key,
            )
            connection.execute(
                update(operation)
                .where(operation.c.id == c.row["id"])
                .values(revision=c.row["revision"], state="queued")
            )
        with c.w.engine.connect() as connection:
            lookup = text("SELECT public.otm_oci_onboarding_approver(:workspace, :job, :revision)")
            for revision, actor in (
                (reviewed_revision, frozen.actor.key),
                (reviewed_revision + 1, replacement.principal.actor.key),
                (c.row["revision"], None),
            ):
                assert (
                    connection.scalar(
                        lookup,
                        {
                            "workspace": c.row["workspace_id"],
                            "job": c.row["id"],
                            "revision": str(revision),
                        },
                    )
                    == actor
                )
    proof, source = register_child_management(c.kernel, c.y.identifier, c.policy, c.enqueuer)
    assert register_child_management(c.kernel, c.y.identifier, c.policy, c.enqueuer) == (
        proof,
        source,
    )
    retirement_receipts(c)
    runtime = NS(steps=c.kernel, policy=lambda: NS(policy=c.policy))
    finalizer = OciChildFinalization(runtime, Mock(), c.enqueuer)
    finalizer.facts = Mock(return_value=(c.intent, c.handoff, c.facts))
    finalizer.authorize_retirement = Mock(return_value=True)
    c.kernel.authorize = Mock(return_value=c.intent)
    with c.w.engine.begin() as connection:
        ready = OciFinalizationEvidence(
            safe_code="OCI_FINALIZATION_READY",
            operation_id=c.y.identifier,
            intent_event_id=c.row["current_intent_event_id"],
            tenancy_id=proof.tenancy_id,
            operation_revision=c.row["revision"],
            checked_at=c.y.worker.clock(),
            registration_event_id=source,
            signing_key_hash="a" * 64,
            consent_event_id=c.consent_id,
            retirement_checks=retirement_keys(c.handoff),
        )
        finalizer.ready_event_id = c.y.worker._audit(connection, c.row, ready)
    assert finalizer.activate(c.y.identifier) is True
    with c.w.engine.connect() as connection:
        child = (
            connection.execute(select(tenancy).where(tenancy.c.id == proof.tenancy_id))
            .mappings()
            .one()
        )
        assert child["status"] == "active" and child["operation_id"] is None
        assert (
            connection.scalar(
                select(tenancy_membership.c.user_ocid).where(
                    tenancy_membership.c.tenancy_id == child["id"],
                    tenancy_membership.c.status == "active",
                    tenancy_membership.c.role == "owner",
                )
            )
            == c.owner.user_ocid
        )
        assert (
            connection.scalar(
                select(org_person.c.pending_operation_id).where(
                    org_person.c.id == c.intent.target.person_id
                )
            )
            is None
        )
        assert (
            connection.scalar(select(operation.c.state).where(operation.c.id == c.y.identifier))
            == "succeeded"
        )
        assert (
            connection.scalar(
                select(func.count())
                .select_from(audit_event)
                .where(
                    audit_event.c.operation_id == c.y.identifier,
                    audit_event.c.contract_version == "oci-finalization-1",
                    audit_event.c.data["safe_code"].astext == "OCI_SETUP_COMPLETED",
                )
            )
            == 1
        )

    return c


# Both ordinary and already-due day-29 enrollments retain their original hard deadline and publish.
@pytest.mark.parametrize("age_days", [0, 29.5])
def test_worker_registration_and_finalization_commit(management_worker, monkeypatch, age_days):
    activate_guarded(management_worker, monkeypatch, age_days=age_days)


# Restricted activation still accepts prior exact consent after either create or import takeover.
@pytest.mark.parametrize("imported", [False, True])
def test_worker_finalizes_after_takeover(management_worker, monkeypatch, imported):
    activate_guarded(management_worker, monkeypatch, imported=imported, takeover=True)


# The worker can publish a real-schema import with no creation receipt or activation-user deletion.
@pytest.mark.parametrize("kind", ["individual", "shared"])
def test_external_import_registers_only_reviewed_accounts(management_worker, monkeypatch, kind):
    c = activate_guarded(management_worker, monkeypatch, kind=kind, imported=True)
    with c.w.engine.connect() as connection:
        child = (
            connection.execute(select(tenancy).where(tenancy.c.id == c.intent.pending_tenancy_id))
            .mappings()
            .one()
        )
        assert child["origin"] == "import" and child["status"] == "active"
        assert set(
            connection.scalars(
                select(tenancy_membership.c.user_ocid).where(
                    tenancy_membership.c.tenancy_id == child["id"],
                    tenancy_membership.c.status == "active",
                )
            )
        ) == {item.access.identity.user_ocid for item in c.facts["import_manifest"].members}
        steps = set(
            connection.scalars(
                select(operation_step.c.step_key).where(
                    operation_step.c.operation_id == c.y.identifier
                )
            )
        )
        assert not steps & {"oci:create_child", "oci:user:owner", "oci:retire:activation_user"}
        assert "oci:retire:bootstrap_secret" in steps


# The authenticated detail and identity routes return finalized registry facts without OCI calls.
def test_finalized_oci_tenancy_details_http(management_worker, monkeypatch):
    fixture = activate_guarded(management_worker, monkeypatch)
    x = management_worker.x
    c = x.c
    origin = "https://127.0.0.1:8445"
    organization = development_organization(
        c.store, c.clock, c.policy.workspace_id, "capture@example.test"
    )
    organization.workflows = x.service
    app = create_app(c.sessions, BrowserSettings(public_origin=origin))
    app.include_router(organization_router(organization))
    c.clock.return_value += timedelta(seconds=30)
    session = c.service.sign_in(login_command(c))
    x.provider.reset_mock()
    x.enqueuer.reset_mock()
    with TestClient(app, base_url=origin) as client:
        url = f"/api/tenancies/{fixture.genesis.tenancy_id}"
        assert client.get(url).status_code == 401
        assert client.get(f"{url}/required-users").status_code == 401
        client.cookies.set(COOKIE_NAME, session.handle.get_secret_value())
        response = client.get(url)
        required = client.get(f"{url}/required-users")
        assert client.get(f"/api/tenancies/{uuid4()}/required-users").status_code == 404

    assert response.status_code == 200
    detail = response.json()
    assert detail["tenancy"]["provider_mode"] == "oci"
    assert detail["tenancy"]["status"] == "active"
    assert detail["tenancy"]["owner_person_id"] == str(x.person.id)
    assert detail["memberships"][0]["user_ocid"] == fixture.owner.user_ocid
    assert detail["compartment_parents"] == []
    assert required.status_code == 200
    records = required.json()
    assert records["provider_mode"] == "oci" and not records["check_available"]
    assert [(user["purpose"], user["identity_state"]) for user in records["users"]] == [
        ("automation", "recorded"),
        ("recovery", "recorded"),
    ]
    assert [user["identity"]["user_ocid"] for user in records["users"]] == [
        fixture.genesis.required_users.automation.provider_ocid,
        fixture.genesis.required_users.recovery.provider_ocid,
    ]
    assert all(user["presence"]["state"] == "not_checked" for user in records["users"])
    assert x.provider.mock_calls == []
    x.enqueuer.enqueue.assert_not_called()


# The OCI read endpoints show registered state while direct requests cannot queue either write.
def test_oci_credential_status_without_live_admission(management_worker, monkeypatch):
    from otm.tenancies.recovery_password import RecoveryPasswordAccess
    from otm.tenancies.signing_keys import SigningKeys

    fixture = activate_guarded(management_worker, monkeypatch)
    x, c = management_worker.x, management_worker.x.c
    origin = "https://127.0.0.1:8445"
    organization = development_organization(
        c.store, c.clock, c.policy.workspace_id, "capture@example.test"
    )
    organization.workflows = x.service

    # The fixture owns its immutable parent and organization policy.
    def policy():
        return NS(policy=c.policy, execution_paused=False)

    queue, vault = Mock(), Mock()
    x.service.signing_key_rotations = SigningKeys(
        c.store, policy, queue, provider_mode="oci", manual_requests=False
    )
    presence = PresenceChecks(
        c.store, policy=c.policy, policy_loader=policy, enqueuer=queue, provider_mode="oci"
    )
    x.service.recovery_passwords = RecoveryPasswordAccess(presence, vault, queue)
    app = create_app(c.sessions, BrowserSettings(public_origin=origin))
    app.include_router(organization_router(organization))
    c.clock.return_value += timedelta(seconds=30)
    session = c.service.sign_in(login_command(c))
    with TestClient(app, base_url=origin) as client:
        client.cookies.set(COOKIE_NAME, session.handle.get_secret_value())
        base = f"/api/tenancies/{fixture.genesis.tenancy_id}"
        for get_path, post_path, extra, code in (
            (
                "signing-key-rotation",
                "signing-key-rotation",
                {"action": "rotate"},
                "SIGNING_KEY_ROTATION_UNAVAILABLE",
            ),
            (
                "administrator-access",
                "administrator-access/password",
                {},
                "RECOVERY_PASSWORD_UNAVAILABLE",
            ),
        ):
            read = client.get(f"{base}/{get_path}")
            assert read.status_code == 200, read.json()
            body = read.json()
            assert body["provider_mode"] == "oci" and body["available"] is False
            denial = client.post(
                f"{base}/{post_path}",
                headers={"Origin": origin, "X-OTM-Request": "1"},
                json={
                    "client_request_key": str(uuid4()),
                    "preview_hash": "a" * 64,
                    "acknowledged": True,
                    **extra,
                },
            )
            assert denial.status_code == 409 and denial.json()["code"] == code, denial.json()
    assert not queue.mock_calls and not vault.mock_calls


# The approved early operation uses deployed API grants to enqueue, then the deployed worker
# claims the exact original generation. All provider callbacks remain inert in this test.
def test_oci_qualification_admits_only_the_approved_signing_operation(
    management_worker, monkeypatch
):
    import ast

    from otm.storage.organization import SqlOrganizationStore
    from otm.tenancies.signing_key_worker import SigningKeyWorker
    from otm.tenancies.signing_keys import SigningKeys

    fixture = activate_guarded(management_worker, monkeypatch)
    x, c = management_worker.x, management_worker.x.c
    child = fixture.genesis.tenancy_id
    role = "otm_qualification_api_" + uuid4().hex[:12]
    source = runtime_grant_source()
    grants = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            grant, separator, grantees = node.value.rpartition(" TO ")
            if separator and grant.startswith("GRANT ") and "otm_local_api" in grantees.split(","):
                grants.append(grant + " TO " + role)
    with c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for grant in grants:
            driver.execute(grant)
        approved = connection.scalar(
            select(signing_credential.c.rotation_operation_id).where(
                signing_credential.c.tenancy_id == child
            )
        )
    api_engine = create_engine(c.engine.url, connect_args={"options": "-c role=" + role})
    errors = []

    # Record only synthetic database diagnostics when API error mapping hides the failure source.
    @event.listens_for(api_engine, "handle_error")
    def record_error(context):
        error = context.original_exception
        errors.append(
            (getattr(error, "sqlstate", None), getattr(error.diag, "message_primary", None))
        )

    try:
        store = SqlOrganizationStore(api_engine, c.sessions, c.clock)
        origin = "https://127.0.0.1:8445"
        organization = development_organization(
            c.store, c.clock, c.policy.workspace_id, "capture@example.test"
        )
        organization.workflows = x.service

        # This fixture uses the same immutable parent policy as enrollment.
        def load_policy():
            return NS(policy=fixture.policy, execution_paused=False)

        enqueuer = InspectionEnqueuer(workspace_queue(c.policy.workspace_id), task=SIGNING_KEY_TASK)
        service = SigningKeys(
            store,
            load_policy,
            enqueuer,
            provider_mode="oci",
            manual_requests=False,
            qualification_operation=uuid4(),
        )
        x.service.signing_key_rotations = service
        app = create_app(c.sessions, BrowserSettings(public_origin=origin))
        app.include_router(organization_router(organization))
        c.clock.return_value = max(c.clock(), fixture.y.worker.clock()) + timedelta(seconds=30)
        session = c.service.sign_in(login_command(c))
        with TestClient(app, base_url=origin) as client:
            client.cookies.set(COOKIE_NAME, session.handle.get_secret_value())
            endpoint = f"/api/tenancies/{child}/signing-key-rotation"
            headers = {"Origin": origin, "X-OTM-Request": "1"}
            original = client.get(endpoint).json()
            assert original["available"] is False
            command = {
                "client_request_key": str(uuid4()),
                "preview_hash": original["preview_hash"],
                "acknowledged": True,
                "action": "rotate",
            }
            rejected = client.post(endpoint, headers=headers, json=command)
            assert rejected.status_code == 409, rejected.json()
            service.qualification_operation = approved
            preview = client.get(endpoint).json()
            assert preview["available"] is True and preview["operation_id"] == str(approved)
            stale = client.post(
                endpoint, headers=headers, json=command | {"preview_hash": "b" * 64}
            )
            assert stale.status_code == 409, stale.json()
            accepted = client.post(endpoint, headers=headers, json=command)
            assert accepted.status_code == 202, (accepted.json(), errors)
            assert accepted.json()["operation_id"] == str(approved)
            replay = client.post(endpoint, headers=headers, json=command)
            assert replay.json() == accepted.json()
        with c.engine.connect() as connection:
            assert (
                connection.scalar(
                    text(
                        "SELECT count(*) FROM procrastinate_jobs WHERE args->>'operation_id'=:id "
                        "AND scheduled_at IS NULL AND status='todo'"
                    ),
                    {"id": str(approved)},
                )
                == 1
            )
        provider = Mock()
        worker = SigningKeyWorker(
            management_worker.engine,
            c.policy.workspace_id,
            c.clock,
            load_policy,
            provider,
            enqueuer,
            fixture.enqueuer,
        )
        claim = worker.begin(approved)
        assert claim is not None and claim[2].operation_id == approved
        assert claim[0].intent.subject.tenancy_id == child
        assert claim[0].intent.expected_generation == 1 and not provider.mock_calls
    finally:
        api_engine.dispose()
        with c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# Real PostgreSQL admission, native work and audited OCI readback share one exact child context.
@pytest.mark.parametrize(
    ("throttled_recovery_attempts", "repair"),
    [
        (0, False),
        (1, False),
        (4, False),
        (0, True),
        (0, "replace"),
        (0, "replace_exposed"),
        (0, "missing_grant"),
        (0, "automation_failure"),
    ],
)
def test_oci_presence_refresh_coalesces_and_publishes(
    management_worker, monkeypatch, throttled_recovery_attempts, repair
):
    missing_grant = repair == "missing_grant"
    automation_failure = repair == "automation_failure"
    repair = False if missing_grant or automation_failure else repair
    result = activate_guarded(management_worker, monkeypatch)
    x, c = management_worker.x, management_worker.x.c
    policy = NS(policy=result.policy, execution_paused=False)
    clock = c.clock
    scope = result.genesis.signer.subject.scope
    client = Mock()
    identities = {
        item.scim_resource_id: NS(
            data=NS(
                id=item.scim_resource_id,
                ocid=item.provider_ocid,
                tenancy_ocid=scope.tenancy_ocid,
                domain_ocid=scope.domain_ocid,
                user_name=item.user_name,
            )
        )
        for item in (
            result.genesis.required_users.automation,
            result.genesis.required_users.recovery,
        )
    }
    remaining_throttles = throttled_recovery_attempts
    recovery_id = result.genesis.required_users.recovery.scim_resource_id

    # A second-user throttle must leave the first result and connection setup intact.
    def read_user(identifier, **kwargs):
        nonlocal remaining_throttles
        if identifier == recovery_id and remaining_throttles:
            remaining_throttles -= 1
            raise oci.exceptions.ServiceError(429, "", {}, "")
        if automation_failure and identifier != recovery_id:
            raise oci.exceptions.ServiceError(401, "NotAuthenticated", {}, "")
        return identities[identifier]

    client.get_user.side_effect = read_user
    desired = x.settings.recovery_console
    capture = None
    if repair:
        from otm.providers.recovery_console_simulator import configured_console_capture
        from otm.recovery_console import parse_release_cidrs

        capture = configured_console_capture(
            scope.domain_ocid, recovery_id, "synthetic", parse_release_cidrs("198.51.100.45/32")
        )

    # Exercise all three existing evidence fields through the real restricted worker transaction.
    def details(commands):
        recovery = commands[1]
        verification = RecoveryConsoleResult(
            state="drift" if repair else "verified",
            mfa_exemption="verified",
            network_boundary="drift" if repair else "verified",
            desired_fingerprint=desired.fingerprint,
            observed_fingerprint=observed_network_fingerprint(capture, desired),
            safe_code="RECOVERY_CONSOLE_DRIFT" if repair else "RECOVERY_CONSOLE_VERIFIED",
        )
        return (
            RecoveryConsoleCheck(
                context=recovery.context,
                target=recovery.target,
                checked_at=clock(),
                result=verification,
            ),
            *(
                AdministratorCheck(
                    context=command.context,
                    target=command.target,
                    checked_at=clock(),
                    result=AdministratorResult(
                        group="missing"
                        if missing_grant and command.target.purpose == "recovery"
                        else "verified",
                        domain_role="verified",
                    ),
                )
                for command in commands
            ),
            AutomationKeyCheck(
                context=commands[0].context,
                target=commands[0].target,
                checked_at=clock(),
                state="known",
            ),
        )

    factory = Mock(
        side_effect=lambda snapshot, source, context, guard: OciRequiredUserInspection(
            NS(scope=scope, client=client),
            snapshot.subjects,
            context,
            clock,
            guard,
            detail_reader=NS(inspect=details),
        )
    )
    service = PresenceChecks(
        c.store,
        policy=result.policy,
        policy_loader=lambda: policy,
        enqueuer=InspectionEnqueuer(workspace_queue(c.policy.workspace_id), task=PRESENCE_TASK),
        provider_mode="oci",
        recovery_console_loader=lambda: desired,
    )
    x.service.presence_checks = service
    child = result.genesis.tenancy_id
    assert x.service.required_users(c.principal, child).check_available
    first = service.start(c.principal, child, PresenceCheckRequest(client_request_key=uuid4()))
    second = service.start(c.principal, child, PresenceCheckRequest(client_request_key=uuid4()))
    assert first == second and first.provider_mode == "oci"
    worker = UserPresenceWorker(
        management_worker.engine,
        c.policy.workspace_id,
        clock,
        lambda: policy,
        result.policy,
        factory,
        provider_mode="oci",
        recovery_console_loader=lambda: desired,
    )
    worker.run(first.operation_id)
    worker.run(first.operation_id)
    records = x.service.required_users(c.principal, child)
    exhausted = throttled_recovery_attempts == 4
    assert [user.presence.state for user in records.users] == [
        "unknown" if automation_failure else "present",
        "unknown" if exhausted else "present",
    ]
    assert all(user.presence.operation_id == first.operation_id for user in records.users)
    assert all(user.administrator_access.domain_role == "verified" for user in records.users)
    assert records.recovery_console.state == ("drift" if repair else "verified")
    if missing_grant:
        attention = x.service.tenancy_attention(c.principal)
        assert attention.recovery_access_issue_count == 1
        assert attention.recovery_policy_drift_count == 0
    if automation_failure:
        attention = x.service.tenancy_attention(c.principal)
        assert attention.access_issue_count == 1
        assert attention.recovery_access_issue_count == 0
    assert records.automation_keys.state == "known"
    recovery_reads = 4 if exhausted else 1 + throttled_recovery_attempts
    assert client.get_user.call_count == 1 + recovery_reads
    factory.assert_called_once()
    assert [call.args[0] for call in client.mock_calls] == [
        result.genesis.required_users.automation.scim_resource_id,
        *([recovery_id] * recovery_reads),
    ]
    if repair:
        exercise_network_reservation(management_worker, x, result, service, capture, policy)
        if repair in {"replace", "replace_exposed"}:
            from test_recovery_replacement_postgres import exercise_replacement

            refresh = service.start(
                c.principal, child, PresenceCheckRequest(client_request_key=uuid4())
            )
            worker.run(refresh.operation_id)
            exercise_replacement(
                management_worker, result, service, capture, exposed=repair == "replace_exposed"
            )
    if not throttled_recovery_attempts:
        # The API can append human intent, but cannot manufacture worker presence evidence.
        with c.engine.connect() as connection:
            with connection.begin():
                prior = (
                    connection.execute(
                        select(audit_event).where(
                            audit_event.c.workspace_id == c.policy.workspace_id,
                            audit_event.c.operation_id == first.operation_id,
                            audit_event.c.kind == "required_user_check_outcome",
                        )
                    )
                    .mappings()
                    .one()
                )
                role = "otm_presence_api_" + uuid4().hex
                driver = connection.connection.driver_connection
                for statement in (
                    "CREATE ROLE {} NOLOGIN",
                    "GRANT USAGE ON SCHEMA public TO {}",
                    "GRANT INSERT ON public.audit_event TO {}",
                    "SET LOCAL ROLE {}",
                ):
                    driver.execute(sql.SQL(statement).format(sql.Identifier(role)))
                with (
                    pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"),
                    connection.begin_nested(),
                ):
                    connection.execute(audit_event.insert().values(**dict(prior, id=uuid4())))
                driver.execute("RESET ROLE")
                driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# Pin the synthetic actual graph separately from the configured replacement.
def observed_network_fingerprint(capture, desired):
    from otm.providers.recovery_console import observed_fingerprint

    return observed_fingerprint(capture.facts) if capture is not None else desired.fingerprint


# Exercise the real HTTP admission and worker release with the deployed role privileges.
def exercise_network_reservation(management_worker, x, activated, service, capture, policy):
    import ast

    from otm.providers.recovery_network import RecoveryNetworkAuthority, RecoveryNetworkOutcome
    from otm.storage.enqueue import RECOVERY_NETWORK_TASK
    from otm.storage.organization import SqlOrganizationStore
    from otm.tenancies.recovery_network import RecoveryNetworkRepairs
    from otm.tenancies.recovery_network_worker import RecoveryNetworkWorker

    c = x.c
    scope, child = c.policy.workspace_id, activated.genesis.tenancy_id
    role = "otm_network_api_" + uuid4().hex[:12]
    source = runtime_grant_source()
    with c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                grant, separator, grantees = node.value.rpartition(" TO ")
                if (
                    separator
                    and grant.startswith("GRANT ")
                    and "otm_local_api" in grantees.split(",")
                ):
                    driver.execute(grant + " TO " + role)
    api_engine = create_engine(c.engine.url, connect_args={"options": "-c role=" + role})
    original_store = service.store
    service.store = SqlOrganizationStore(api_engine, c.sessions, c.clock)
    database_errors = []

    # Map hidden route failures to the synthetic database's safe primary diagnostic.
    @event.listens_for(api_engine, "handle_error")
    def record_error(context):
        diagnostic = getattr(context.original_exception, "diag", None)
        database_errors.append(getattr(diagnostic, "message_primary", None))

    enqueuer = InspectionEnqueuer(workspace_queue(scope), task=RECOVERY_NETWORK_TASK)
    network_source = Mock(
        return_value=activated.genesis.required_users.model_copy(
            update={"recovery_console": capture}
        )
    )
    facade = Mock()

    # Preserve each command's scope and attest only the test inventory supplied above.
    def preview(command):
        return RecoveryNetworkAuthority(
            command=command,
            captured_at=c.clock(),
            facts=capture.facts,
            owns_perimeter=True,
            conditional_update=True,
            can_replace_perimeter=True,
            compare_token="synthetic",
        )

    # The synthetic provider can write only after the real durable dispatch has passed.
    def apply(authority, *, before_write, just_verified):
        assert just_verified and before_write()
        facts = capture.facts.model_copy(update={"perimeter": authority.command.desired})
        return RecoveryNetworkOutcome(
            effect="known", capture=capture.model_copy(update={"facts": facts})
        )

    facade.preview.side_effect = preview
    facade.apply.side_effect = apply
    factory = Mock(return_value=facade)
    x.service.recovery_network_repairs = RecoveryNetworkRepairs(
        service, factory, enqueuer, source_loader=network_source
    )
    try:
        origin = "https://127.0.0.1:8445"
        organization = development_organization(c.store, c.clock, scope, "capture@example.test")
        organization.workflows = x.service
        app = create_app(c.sessions, BrowserSettings(public_origin=origin))
        app.include_router(organization_router(organization))
        c.clock.return_value += timedelta(seconds=30)
        x.service.recovery_network_repairs.preview(c.principal, child)
        session = c.service.sign_in(login_command(c))
        with TestClient(app, base_url=origin) as client:
            client.cookies.set(COOKIE_NAME, session.handle.get_secret_value())
            endpoint = f"/api/tenancies/{child}/recovery-network-"
            reviewed = client.get(endpoint + "preview")
            assert reviewed.status_code == 200, reviewed.json()
            headers = {"Origin": origin, "X-OTM-Request": "1"}
            command = {
                "client_request_key": str(uuid4()),
                "preview_hash": reviewed.json()["preview_hash"],
                "acknowledged": True,
            }
            accepted = client.post(endpoint + "repair", headers=headers, json=command)
            assert accepted.status_code == 202, (accepted.json(), database_errors)
            assert (
                client.post(endpoint + "repair", headers=headers, json=command).json()
                == accepted.json()
            )
        identifier = UUID(accepted.json()["operation_id"])
        with api_engine.connect() as connection:
            assert (
                connection.scalar(select(tenancy.c.operation_id).where(tenancy.c.id == child))
                == identifier
            )
            with pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"), connection.begin_nested():
                connection.execute(
                    update(tenancy).where(tenancy.c.id == child).values(operation_id=None)
                )
        worker = RecoveryNetworkWorker(
            management_worker.engine,
            scope,
            c.clock,
            lambda: policy,
            service.recovery_console_loader,
            factory,
            source_loader=network_source,
        )
        worker.run(identifier)
        worker.run(identifier)
        facade.apply.assert_called_once()
        with api_engine.connect() as connection:
            assert (
                connection.scalar(select(operation.c.state).where(operation.c.id == identifier))
                == "succeeded"
            )
            assert (
                connection.scalar(select(tenancy.c.operation_id).where(tenancy.c.id == child))
                is None
            )
    finally:
        service.store = original_store
        api_engine.dispose()
        with c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# Registration rechecks the exact permanent probe context under the worker's real SQL lock.
@pytest.mark.parametrize("damage", [None, "revision", "selection", "consent"])
def test_management_registration_pins_permanent_probe_before_any_binding(
    management_worker, monkeypatch, damage
):
    c = guarded_case(management_worker, monkeypatch)
    selected = (c.genesis.signer, "a" * 64)
    actual = selected if damage != "selection" else (selected[0], "b" * 64)
    monkeypatch.setattr(
        "otm.tenancies.management_registration_oci.OciAutomationSigner",
        Mock(return_value=NS(selection=Mock(return_value=actual))),
    )
    with c.kernel.engine.begin() as connection:
        row = c.kernel.authority._locked(connection, c.y.identifier)
        revision = row["revision"]
        before = connection.scalar(
            select(func.count())
            .select_from(audit_event)
            .where(audit_event.c.operation_id == c.y.identifier)
        )
    expected = (
        revision - 1 if damage == "revision" else revision,
        selected,
        uuid4() if damage == "consent" else c.consent_id,
    )
    if damage is not None:
        with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
            register_child_management(
                c.kernel, c.y.identifier, c.policy, c.enqueuer, expected_context=expected
            )
        with c.kernel.engine.connect() as connection:
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(managed_object_binding)
                    .where(managed_object_binding.c.created_operation_id == c.y.identifier)
                )
                == 0
            )
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(audit_event)
                    .where(audit_event.c.operation_id == c.y.identifier)
                )
                == before
            )
    else:
        proof, event = register_child_management(
            c.kernel, c.y.identifier, c.policy, c.enqueuer, expected_context=expected
        )
        assert proof.signer == selected[0]
        assert event is not None


# Stateful synthetic OCI replaces only external effects. Production registration, READY fences,
# step claims, pre-send checks, receipts, carrying and activation execute against PostgreSQL.
@pytest.mark.parametrize(
    "mode",
    [
        "normal",
        "expiry",
        "unknown",
        "revision",
        "pre_send_expiry",
        "pre_send_once",
        "ack_key",
        "ack_user",
        "ack_secret",
        "unknown_bootstrap_user",
        "unknown_activation_user",
        "rejected_bootstrap_user",
        "rejected_activation_user",
        "not_sent_bootstrap_user",
    ],
)
def test_complete_cleanup_reuses_baseline_and_never_replays_unknown_effect(
    management_worker, monkeypatch, mode
):
    from otm.providers.onboarding_baseline_oci import ChildBaselineScope, ChildBaselineWriter
    from otm.providers.signing_key_rotation import SigningKeyMaterial
    from otm.secrets.vault_writer_oci import SecretReference
    from otm.tenancies.signing_key_records import current_key

    c = guarded_case(management_worker, monkeypatch)
    register_child_management(c.kernel, c.y.identifier, c.policy, c.enqueuer)
    with c.w.engine.connect() as connection:
        key = current_key(
            connection.execute(
                select(signing_credential).where(
                    signing_credential.c.tenancy_id == c.genesis.tenancy_id
                )
            )
            .mappings()
            .one()
        )
    original_clock, offset = c.y.worker.clock, [timedelta()]
    c.y.worker.clock = lambda: original_clock() + offset[0]
    users, vault = NS(scope=c.handoff.scope), Mock()
    runtime = NS(
        steps=c.kernel,
        vault=vault,
        policy=lambda: NS(policy=c.policy),
        signing=Mock(),
        clients=Mock(return_value=users),
    )
    runtime.signing.material.return_value = SigningKeyMaterial(
        key.version, "private-fixture", "public-fixture"
    )
    finalizer = OciChildFinalization(runtime, Mock(), c.enqueuer)
    finalizer.facts = Mock(return_value=(c.intent, c.handoff, c.facts))
    reference = SecretReference.model_validate_json(json.dumps(c.bootstrap["reference"]))
    c.kernel.bootstrap_reference = Mock(return_value=reference)
    baselines, sends, reads, lost_readback = [], [], [], []
    scope = ChildBaselineScope(
        parent_tenancy_ocid=c.handoff.scope.parent_tenancy_ocid,
        tenancy_ocid=c.handoff.scope.tenancy_ocid,
        environment=c.intent.oci_resource_environment,
        billing_currency=c.intent.oci_billing_currency,
    )
    keys = ChildBaselineWriter(scope, c.intent.baseline, None, None, None, None).keys()

    # External baseline reads stay isolated while the actual finalizer owns one bounded pass.
    def baseline_read(users, intent, handoff, facts, guard):
        baselines.append(True)
        guard()

    finalizer.observe_baseline = baseline_read

    # Preserve the finalizer's actual authority callback, isolating prior setup-plan decoding.
    def authorize(connection, row, plan, *, writing=True):
        if writing and isinstance(plan.inputs, ChildRetirementInput):
            if not finalizer.authorize_retirement(connection, row, c.intent, plan):
                raise ValueError("OCI_MANAGEMENT_NOT_VERIFIED")
        return c.intent

    # A pass records whether it reread the baseline; access refresh remains separately observable.
    def provider_checks(*args, **kwargs):
        baselines.append(kwargs["verify_baseline"])
        return keys

    c.kernel.authorize = authorize
    finalizer.provider_checks = provider_checks

    # Exact logical targets carry through real typed evidence and the completion SQL guard.
    class SyntheticRetirement:
        # External state is owned by this one disposable case; no live SDK is instantiated.
        def __init__(self, *args):
            pass

        # The production before-send callback must succeed before the simulated remote effect.
        def retire(self, frozen, *, consent, before_send, capture_receipt):
            assert consent is True and frozen.logical_key not in sends
            if mode == "pre_send_expiry" or (mode == "pre_send_once" and not offset[0]):
                offset[0] += timedelta(seconds=31)
            if (
                mode == "not_sent_bootstrap_user"
                and frozen.logical_key == "bootstrap_user"
                and not lost_readback
            ):
                lost_readback.append("preflight_refusal")
                raise ValueError("SYNTHETIC_PREFLIGHT_NOT_SENT")
            before_send()
            sends.append(frozen.logical_key)
            failed_target = mode.removeprefix("unknown_").removeprefix("rejected_")
            if (
                mode == "unknown"
                or mode.startswith("unknown_")
                and frozen.logical_key == failed_target
            ):
                raise TimeoutError("lost acknowledgement")
            if mode.startswith("rejected_") and frozen.logical_key == failed_target:
                import oci

                raise oci.exceptions.ServiceError(400, "BadRequest", {}, "synthetic rejection")
            target = (
                frozen.reference.secret_ocid
                if frozen.logical_key == "bootstrap_secret"
                else frozen.handoff.bootstrap_user_ocid
                + "/"
                + public_fingerprint(frozen.handoff.public_key)
                if frozen.logical_key == "bootstrap_key"
                else frozen.handoff.bootstrap_scim_id
                if frozen.logical_key == "bootstrap_user"
                else frozen.handoff.activation_scim_id
            )
            receipt = ChildRetirementReceipt(
                logical_key=frozen.logical_key,
                scope=frozen.handoff.scope,
                resource_id=target,
                deletion_at=frozen.deletion_at,
            )
            capture_receipt(receipt)
            if mode == "expiry" and len(sends) == 1:
                offset[0] += timedelta(seconds=31)
            return receipt

        # Readback fails unless the exact target's simulated effect happened first.
        def absent(self, receipt, frozen):
            assert frozen.logical_key in sends
            reads.append(frozen.logical_key)
            failed_key = {"ack_user": "bootstrap_user", "ack_secret": "bootstrap_secret"}.get(
                mode, "bootstrap_key"
            )
            if mode.startswith("ack_") and frozen.logical_key == failed_key and not lost_readback:
                lost_readback.append(failed_key)
                raise TimeoutError("first readback unavailable")
            return receipt

    monkeypatch.setattr("otm.tenancies.retirement_oci.ChildRetirementWriter", SyntheticRetirement)
    monkeypatch.setattr("otm.tenancies.finalization_oci.ChildRetirementWriter", SyntheticRetirement)
    carry = finalizer.carry_ready

    # A foreign revision between a verified result and its carry must stop the next effect.
    def carry_with_race(identifier, plan, previous=None):
        if mode == "revision":
            with c.w.engine.begin() as connection:
                connection.execute(
                    update(operation)
                    .where(operation.c.id == identifier)
                    .values(revision=operation.c.revision + 1)
                )
        carry(identifier, plan, previous)

    finalizer.carry_ready = carry_with_race
    if mode == "revision":
        with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
            finalizer.run(c.y.identifier)
    elif mode in {"pre_send_expiry", "pre_send_once"}:
        # The worker owns the exhausted-renewal hold. One expiry must complete in this
        # delivery, while two must leave durable no-send evidence and a visible hold.
        from otm.tenancies.creation_worker_oci import OciCreationWorker

        worker = OciCreationWorker(
            c.y.worker, None, vault, Mock(), c.enqueuer, None, None, finalizer=finalizer
        )
        worker.run(c.y.identifier)
        assert baselines.count(False) == 2
        with c.w.engine.connect() as connection:
            step = c.kernel._step(connection, c.y.identifier, "oci:retire:bootstrap_key")
            assert step["attempt_number"] == 2
            if mode == "pre_send_expiry":
                assert step["effect_knowledge"] == "none"
                assert step["last_outcome"]["safe_code"] == "OCI_SETUP_NOT_SENT"
                assert (
                    connection.scalar(
                        select(operation.c.state).where(operation.c.id == c.y.identifier)
                    )
                    == "needs_attention"
                )
    elif mode == "not_sent_bootstrap_user":
        assert finalizer.run(c.y.identifier) is False
        with c.w.engine.begin() as connection:
            refused = (
                connection.execute(
                    select(operation_step).where(
                        operation_step.c.operation_id == c.y.identifier,
                        operation_step.c.step_key == "oci:retire:bootstrap_user",
                    )
                )
                .mappings()
                .one()
            )
            assert (
                refused["effect_knowledge"] == "none"
                and refused["last_outcome"]["safe_code"] == "OCI_SETUP_NOT_SENT"
            )
            connection.execute(
                update(operation)
                .where(operation.c.id == c.y.identifier)
                .values(state="queued", effect_knowledge="none")
            )
        refusal_event = refused["evidence_event_id"]
        baselines.clear()
        assert finalizer.run(c.y.identifier) is True
        assert sends == list(RETIREMENT_KEYS)
        with c.w.engine.connect() as connection:
            retry = (
                connection.execute(
                    select(operation_step).where(
                        operation_step.c.operation_id == c.y.identifier,
                        operation_step.c.step_key == "oci:retire:bootstrap_user",
                    )
                )
                .mappings()
                .one()
            )
            prior = (
                connection.execute(select(audit_event).where(audit_event.c.id == refusal_event))
                .mappings()
                .one()
            )
            assert retry["attempt_number"] == 2 and retry["evidence_event_id"] != refusal_event
            assert (
                prior["data"]["safe_code"] == "OCI_SETUP_NOT_SENT"
                and canonical_hash(prior["data"]) == prior["data_hash"]
            )

    elif mode.startswith("ack_"):
        # Accepted deletion is retained while only its failed readback retries automatically.
        assert finalizer.run(c.y.identifier) is True
        assert baselines.count(True) == 1
        assert len(lost_readback) == 1
        # User/secret absence also has the pre-existing independent completion proof.
        expected_reads = 2 if lost_readback[0] == "bootstrap_key" else 3
        assert reads.count(lost_readback[0]) == expected_reads
    else:
        assert finalizer.run(c.y.identifier) is (mode in {"normal", "expiry"})
    assert baselines.count(True) == 1
    assert finalizer.baseline_anchor is finalizer.ready_event_id is finalizer.selected_hash is None
    if mode in {
        "normal",
        "expiry",
        "pre_send_once",
        "ack_key",
        "ack_user",
        "ack_secret",
        "not_sent_bootstrap_user",
    }:
        assert sends == list(RETIREMENT_KEYS)
        assert baselines.count(False) == (2 if mode in {"expiry", "pre_send_once"} else 1)
        assert all(key in reads for key in RETIREMENT_KEYS)
        completed_sends = tuple(sends)
        assert finalizer.run(c.y.identifier) is True
        assert tuple(sends) == completed_sends
        with c.w.engine.connect() as connection:
            assert (
                connection.scalar(select(operation.c.state).where(operation.c.id == c.y.identifier))
                == "succeeded"
            )
    else:
        expected_sends = (
            0
            if mode == "pre_send_expiry"
            else 2
            if mode.endswith("bootstrap_user")
            else 3
            if mode.endswith("activation_user")
            else 1
        )
        assert len(sends) == expected_sends
        with c.w.engine.connect() as connection:
            assert (
                connection.scalar(
                    select(tenancy.c.status).where(tenancy.c.id == c.genesis.tenancy_id)
                )
                == "pending"
            )
    if mode == "unknown":
        assert finalizer.run(c.y.identifier) is False
        assert sends == ["bootstrap_key"]
    if mode.startswith(("unknown_", "rejected_")):
        from otm.tenancies.onboarding import transition

        before_redelivery = tuple(sends)
        with c.w.engine.begin() as connection:
            row = c.y.worker._locked(connection, c.y.identifier)
            failed = c.kernel._step(connection, c.y.identifier, "oci:retire:" + sends[-1])
            assert failed["effect_knowledge"] == "unknown"
            assert c.kernel.evidence(connection, failed).receipt is None
            transition(
                connection,
                row,
                c.y.worker.clock(),
                "queued",
                "Verify finalization prerequisites",
                "oci_finalize",
            )
        assert finalizer.run(c.y.identifier) is False
        assert tuple(sends) == before_redelivery


# The last insert fails after genesis, bindings, password metadata and native job admission.
# A real PostgreSQL rollback must remove every partial enrollment artifact while retaining history.
def test_last_registration_failure_rolls_back_all_artifacts(management_worker, monkeypatch):
    c = guarded_case(management_worker, monkeypatch)
    with c.w.engine.connect() as connection:
        audits = connection.scalar(select(func.count()).select_from(audit_event))
        jobs = connection.exec_driver_sql(
            "SELECT count(*) FROM public.procrastinate_jobs"
        ).scalar_one()

    # Corrupt only the final SQL payload after its real production construction.
    def corrupt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO public.otm_signing_credential"):
            parameters["retire_at"] += timedelta(days=1)

    event.listen(c.w.engine, "before_cursor_execute", corrupt)
    try:
        with pytest.raises(DBAPIError, match="SIGNING_CREDENTIAL_ENROLLMENT_UNVERIFIED"):
            register_child_management(c.kernel, c.y.identifier, c.policy, c.enqueuer)
    finally:
        event.remove(c.w.engine, "before_cursor_execute", corrupt)
    with c.w.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(audit_event)) == audits
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM public.procrastinate_jobs"
            ).scalar_one()
            == jobs
        )
        for table in (
            managed_object_binding,
            user_presence_connection,
            recovery_credential,
            recovery_version,
            signing_credential,
        ):
            assert (
                connection.scalar(
                    select(func.count())
                    .select_from(table)
                    .where(table.c.workspace_id == c.w.x.c.policy.workspace_id)
                )
                == 0
            )


# Missing verification and direct Active updates cannot publish a child without cleanup proof.
@pytest.mark.parametrize("damage", ["source", "activation"])
def test_unverified_sources_or_cleanup_cannot_publish(management_worker, monkeypatch, damage):
    c = guarded_case(management_worker, monkeypatch)
    if damage == "source":
        with c.w.engine.begin() as connection:
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.operation_id == c.y.identifier,
                    operation_step.c.step_key == "oci:user:owner",
                )
                .values(state="needs_attention")
            )

        with pytest.raises(DBAPIError, match="OCI_MANAGEMENT_SOURCE_UNVERIFIED"):
            register_child_management(c.kernel, c.y.identifier, c.policy, c.enqueuer)
    else:
        register_child_management(c.kernel, c.y.identifier, c.policy, c.enqueuer)
        with (
            pytest.raises(DBAPIError, match="OCI_COMPLETION_REQUIRED"),
            c.w.engine.begin() as connection,
        ):
            connection.execute(
                update(tenancy)
                .where(tenancy.c.id == c.genesis.tenancy_id)
                .values(
                    status="active",
                    operation_id=None,
                    verified_at=c.y.worker.clock(),
                    updated_at=c.y.worker.clock(),
                    revision=tenancy.c.revision + 1,
                )
            )


# Exercise the exact Active-child reservation updates after a successor has replaced the old
# signing head's operation pointer. Synthetic key metadata causes no provider or Vault writes.
@pytest.mark.parametrize("damage", [None, "checkpoint", "step"])
def test_signing_reservation_releases_after_successor_admission(
    management_worker, monkeypatch, damage
):
    from otm.providers.signing_key_rotation import ManagedSigningKey
    from otm.tenancies.signing_key_records import admit, current_key
    from otm.tenancies.signing_key_worker import SigningKeyWorker

    c = activate_guarded(management_worker, monkeypatch)
    with c.w.engine.begin() as connection:
        head = dict(
            connection.execute(
                select(signing_credential).where(
                    signing_credential.c.tenancy_id == c.genesis.tenancy_id
                )
            )
            .mappings()
            .one()
        )
        job = dict(
            connection.execute(
                select(operation).where(operation.c.id == head["rotation_operation_id"])
            )
            .mappings()
            .one()
        )
        frozen = IntentEventData.model_validate_json(
            json.dumps(
                connection.scalar(
                    select(audit_event.c.data).where(
                        audit_event.c.id == job["current_intent_event_id"]
                    )
                )
            )
        )
        connection.execute(
            update(tenancy)
            .where(tenancy.c.id == c.genesis.tenancy_id)
            .values(operation_id=job["id"])
        )
        at = c.y.worker.clock()
        old = current_key(head)
        key = ManagedSigningKey(
            version=old.version.model_copy(
                update={
                    "generation": 2,
                    "created_operation_id": job["id"],
                    "material_created_at": at,
                    "secret_version": "2",
                }
            ),
            provider_key_id="synthetic-replacement-key",
            uploaded_at=at,
        )
        successor = frozen.intent.model_copy(
            update={
                "expected_generation": 2,
                "old": key,
                "due_at": key.retire_at - timedelta(days=1),
            }
        )
        successor_id = admit(connection, successor, frozen.actor, at, c.enqueuer)
        connection.execute(
            update(signing_credential)
            .where(signing_credential.c.id == head["id"])
            .values(
                current_key=key.model_dump(mode="json"),
                current_hash=canonical_hash(key.model_dump(mode="json")),
                generation=2,
                retire_at=key.retire_at,
                rotation_operation_id=successor_id,
            )
        )
        from otm.tenancies.signing_key_engine import SigningRotationState

        checkpoint = SigningRotationState(
            old=old,
            phase="complete",
            candidate=key.version,
            uploaded=key,
            stage_dispatched=True,
            upload_dispatched=True,
            retire_dispatched=True,
        )
        connection.execute(
            operation_step.insert().values(
                workspace_id=c.kernel.workspace,
                operation_id=job["id"],
                intent_revision=1,
                intent_event_id=job["current_intent_event_id"],
                step_key="signing_key:" + str(head["id"]),
                command_kind="signing_key",
                contract_version="signer-1",
                inputs={},
                state="running",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=uuid4(),
                effect_knowledge="known",
            )
        )
        worker = NS(workspace=c.kernel.workspace, clock=c.y.worker.clock)
        SigningKeyWorker.record(
            worker,
            connection,
            (job, frozen, {"id": c.genesis.tenancy_id}, head),
            "verified",
            "SIGNING_KEY_ROTATED",
            checkpoint=checkpoint if damage != "checkpoint" else None,
            current=key,
        )
        connection.execute(
            update(operation).where(operation.c.id == job["id"]).values(state="succeeded")
        )
        if damage == "step":
            connection.execute(
                update(operation_step)
                .where(operation_step.c.operation_id == job["id"])
                .values(state="needs_attention")
            )
        if damage:
            with (
                pytest.raises(DBAPIError, match="OCI_CREDENTIAL_RESERVATION_UNVERIFIED"),
                connection.begin_nested(),
            ):
                connection.execute(
                    update(tenancy)
                    .where(tenancy.c.id == c.genesis.tenancy_id)
                    .values(operation_id=None)
                )
        else:
            connection.execute(
                update(tenancy)
                .where(tenancy.c.id == c.genesis.tenancy_id)
                .values(operation_id=None)
            )
    with c.w.engine.connect() as connection:
        assert connection.scalar(
            select(tenancy.c.operation_id).where(tenancy.c.id == c.genesis.tenancy_id)
        ) == (job["id"] if damage else None)


# Recovery completion always releases its own pause, including a safely recorded uncertain or
# superseded provider write. The hold remains in the credential head and cannot grant disclosure.
@pytest.mark.parametrize(
    "state", ["verified", "unknown", "blocked", "superseded", "verified_stale"]
)
def test_recovery_reservation_releases_exact_worker_outcome(management_worker, monkeypatch, state):
    from otm.configuration.rollout_contracts import ConfigurationOperationTarget
    from otm.providers.recovery_password import PasswordVersion
    from otm.tenancies.recovery_password_contracts import (
        RecoveryPasswordEvidence,
        RecoveryPasswordIntent,
    )
    from otm.tenancies.recovery_password_records import admit_operation, location_of, record_event

    outcome_state = "verified" if state == "verified_stale" else state
    c = activate_guarded(management_worker, monkeypatch)
    with c.w.x.c.engine.begin() as connection:
        head = dict(
            connection.execute(
                select(recovery_credential).where(
                    recovery_credential.c.tenancy_id == c.genesis.tenancy_id
                )
            )
            .mappings()
            .one()
        )
        at = c.y.worker.clock()
        location = location_of(head)
        intent = RecoveryPasswordIntent(
            workspace_id=c.kernel.workspace,
            phase="rotation",
            credential_id=head["id"],
            generation=1,
            location=location,
            target=ConfigurationOperationTarget(
                tenancy_ocid=c.handoff.scope.tenancy_ocid, display_name="Synthetic"
            ),
            onboarding_operation_id=c.y.identifier,
            expected_current="1",
            exposure_generation=1,
            due_at=at + timedelta(hours=4),
        )
        actor = load_intent(connection, c.row, onboarding_only=False).actor
        identifier = admit_operation(connection, intent, actor, at, Mock())
        grant_id = uuid4()
        connection.execute(
            update(recovery_credential)
            .where(recovery_credential.c.id == head["id"])
            .values(
                active_window_grant_id=grant_id,
                rotation_operation_id=identifier,
                state="usable",
                exposure_generation=1,
                first_disclosure_at=at,
                rotation_due_at=at + timedelta(hours=4),
            )
        )
        from otm.storage.tables import recovery_grant

        connection.execute(
            recovery_grant.insert().values(
                id=grant_id,
                workspace_id=c.kernel.workspace,
                tenancy_id=c.genesis.tenancy_id,
                credential_id=head["id"],
                disclosed_version_id=head["current_version_id"],
                requesting_subject=actor.key,
                requester_snapshot=actor.model_dump(mode="json"),
                request_key=uuid4(),
                payload_digest="a" * 64,
                accepted_operation_id=identifier,
                window_root_grant_id=grant_id,
                exposure_generation=1,
                accepted_at=at,
                first_disclosure_attempt_at=at,
                due_at=at + timedelta(hours=4),
            )
        )
    # Disclosure admission belongs to the API; the restricted worker only owns maintenance.
    with c.w.engine.begin() as connection:
        connection.execute(
            update(tenancy)
            .where(tenancy.c.id == c.genesis.tenancy_id)
            .values(operation_id=identifier)
        )
        proof = RecoveryPasswordEvidence(
            operation_id=identifier,
            credential_id=head["id"],
            tenancy_id=c.genesis.tenancy_id,
            phase="rotation",
            state=outcome_state,
            effect="known"
            if outcome_state in {"verified", "superseded"}
            else "none"
            if state == "blocked"
            else "unknown",
            safe_code="RECOVERY_PASSWORD_" + outcome_state.upper(),
            checked_at=at,
            version=PasswordVersion(location=location, version="2", operation_id=identifier)
            if outcome_state in {"verified", "superseded"}
            else None,
        )
        outcome = record_event(
            connection, c.kernel.workspace, identifier, "recovery_password_outcome", proof, at
        )
        job = (
            connection.execute(select(operation).where(operation.c.id == identifier))
            .mappings()
            .one()
        )
        connection.execute(
            operation_step.insert().values(
                workspace_id=c.kernel.workspace,
                operation_id=identifier,
                intent_revision=1,
                intent_event_id=job["current_intent_event_id"],
                step_key="recovery_password:" + str(head["id"]),
                command_kind="recovery_password",
                contract_version="recovery-password-1",
                inputs={},
                state="verified" if outcome_state == "verified" else "needs_attention",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=uuid4(),
                effect_knowledge=proof.effect,
                last_outcome=proof.model_dump(mode="json"),
                evidence_event_id=outcome,
            )
        )
        if state == "verified":
            connection.execute(
                update(recovery_credential)
                .where(recovery_credential.c.id == head["id"])
                .values(state="rotating")
            )
            version_id = uuid4()
            payload = proof.version.model_dump(mode="json")
            connection.execute(
                recovery_version.insert().values(
                    id=version_id,
                    workspace_id=c.kernel.workspace,
                    credential_id=head["id"],
                    version_number=2,
                    reference=payload,
                    reference_hash=canonical_hash(payload),
                    created_operation_id=identifier,
                    created_at=at,
                )
            )
            connection.execute(
                update(recovery_credential)
                .where(recovery_credential.c.id == head["id"])
                .values(staged_version_id=version_id)
            )
            connection.execute(
                update(recovery_credential)
                .where(recovery_credential.c.id == head["id"])
                .values(
                    current_version_id=version_id,
                    staged_version_id=None,
                    generation=2,
                    state="usable",
                    first_disclosure_at=None,
                    rotation_due_at=None,
                    active_window_grant_id=None,
                )
            )
        else:
            connection.execute(
                update(recovery_credential)
                .where(recovery_credential.c.id == head["id"])
                .values(state="usable" if state == "verified_stale" else "unknown")
            )
        connection.execute(
            update(operation)
            .where(operation.c.id == identifier)
            .values(
                state="succeeded" if outcome_state == "verified" else "needs_attention",
            )
        )
        if state == "verified_stale":
            with (
                pytest.raises(DBAPIError, match="OCI_CREDENTIAL_RESERVATION_UNVERIFIED"),
                connection.begin_nested(),
            ):
                connection.execute(
                    update(tenancy)
                    .where(tenancy.c.id == c.genesis.tenancy_id)
                    .values(operation_id=None)
                )
        else:
            connection.execute(
                update(tenancy)
                .where(tenancy.c.id == c.genesis.tenancy_id)
                .values(operation_id=None)
            )


# Production worker column grants must permit confirmed duplicate release without owner privileges.
def test_worker_role_can_release_exact_rejected_creation(management_worker):
    from test_oci_creation_admission_postgres import (
        test_confirmed_duplicate_releases_only_exact_reservation_and_preserves_history,
    )

    test_confirmed_duplicate_releases_only_exact_reservation_and_preserves_history(
        management_worker.x, False, worker_engine=management_worker.engine
    )


# The exact new step key and recipe can be claimed using only deployed worker privileges.
# This isolates SQL grants/constraints; plan/target validation has separate production kernel tests.
def test_restricted_worker_claims_ownership_clear_step(management_worker, monkeypatch):
    from test_onboarding_console_oci import console_case

    from otm.tenancies.setup_oci_inputs import ChildConsoleInput

    c = management_worker
    p = console_case(ownerless=True)
    group = p.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    inputs = ChildConsoleInput(
        logical_key="group_ownership",
        ownerless=True,
        recovery=p.binding,
        policy_fingerprint=p.console.desired.fingerprint,
        payload_hash=canonical_hash(p.console.payload("group_ownership", {"group": group})),
        snapshot=p.console.policy(),
        prior=(group,),
    )
    plan = ChildSetupPlan(
        step_key="oci:console:group_ownership",
        scope=p.scope,
        inputs=inputs,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        prerequisites=("oci:console:group",),
    )
    from otm.tenancies.creation_dispatch import OciCreationDispatch

    authority = OciCreationDispatch(
        c.engine, c.x.c.policy.workspace_id, c.x.c.clock, Mock(), Mock(), Mock(), Mock()
    )
    kernel = OciChildSetupSteps(authority)
    kernel.authorize = Mock()
    with c.x.c.engine.begin() as db:
        identifier = c.x.service.act(
            c.x.c.principal,
            __import__(
                "otm.tenancies.contracts", fromlist=["OrganizationAction"]
            ).OrganizationAction(
                client_request_key=uuid4(),
                context=c.x.service.preview(c.x.c.principal, c.x.person.id).context,
                person_id=c.x.person.id,
                action="create_tenancy",
                name="syntheticownerless",
                home_region="us-ashburn-1",
            ),
        ).operation_id
    proof, fresh = kernel.claim(identifier, plan)
    assert fresh and proof.safe_code == "OCI_SETUP_DISPATCHED"
    with c.engine.connect() as db:
        row = (
            db.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == plan.step_key,
                )
            )
            .mappings()
            .one()
        )
        assert row["state"] == "running" and row["inputs"]["inputs"]["ownerless"] is True

    from otm.storage.operation_directory import SqlOperationDirectory

    detail = SqlOperationDirectory(c.engine).detail(c.x.c.policy.workspace_id, identifier)
    assert any(item.step_key == "oci:console:group_ownership" for item in detail.steps)


# A resumed OCI rotation retains its receipt and pause while restoring provider-read eligibility.
def test_reserved_oci_rotation_resume_restores_read_eligibility(management_worker, monkeypatch):
    from otm.tenancies.signing_key_engine import SigningRotationState
    from otm.tenancies.signing_key_worker import SigningKeyWorker

    c = activate_guarded(management_worker, monkeypatch)
    with c.w.engine.begin() as connection:
        head = (
            connection.execute(
                select(signing_credential).where(
                    signing_credential.c.tenancy_id == c.genesis.tenancy_id,
                )
            )
            .mappings()
            .one()
        )
        identifier = head["rotation_operation_id"]
        connection.execute(
            update(operation)
            .where(operation.c.id == identifier)
            .values(
                state="queued",
                wait_reason=None,
            )
        )
    worker = SigningKeyWorker(
        c.w.engine,
        c.policy.workspace_id,
        c.y.worker.clock,
        lambda: NS(policy=c.policy, execution_paused=False),
        Mock(),
        c.enqueuer,
        Mock(),
    )
    first = worker.begin(identifier)
    assert first is not None
    frozen, head, context, _ = first
    checkpoint = SigningRotationState(old=frozen.intent.old, stage_dispatched=True)
    assert worker.callback(identifier, context, checkpoint)
    worker.fail(identifier, context, "SIGNING_KEY_UNAVAILABLE")
    with c.w.engine.begin() as connection:
        held = (
            connection.execute(
                select(signing_credential).where(
                    signing_credential.c.id == head["id"],
                )
            )
            .mappings()
            .one()
        )
        assert held["state"] == "attention"
        # Match the existing OCI command boundary: enqueue the original operation, retain its head.
        connection.execute(
            update(operation)
            .where(operation.c.id == identifier)
            .values(
                state="queued",
                wait_reason=None,
                revision=operation.c.revision + 1,
            )
        )
    from otm.tenancies.signing_keys import SigningKeys, signing_dispatch_allowed

    # A status read in the queued-before-claim window must keep the browser polling. It cannot
    # reopen provider reads or issue another command while the retained head still needs validation.
    service = SigningKeys(
        management_worker.x.c.store,
        lambda: NS(policy=c.policy, execution_paused=False),
        Mock(),
        provider_mode="oci",
        manual_requests=True,
    )
    pending = service.view(management_worker.x.c.principal, c.genesis.tenancy_id)
    assert pending.state == "rotating" and not pending.available
    with c.w.engine.connect() as connection:
        assert not signing_dispatch_allowed(
            connection, c.policy.workspace_id, c.genesis.tenancy_id, c.y.worker.clock()
        )
    service.enqueuer.enqueue.assert_not_called()
    resumed = worker.begin(identifier)
    assert resumed is not None and resumed[1]["state"] == "rotating"
    assert resumed[3] == checkpoint and resumed[2].attempt_id != context.attempt_id
    with c.w.engine.connect() as connection:
        assert (
            connection.scalar(
                select(tenancy.c.operation_id).where(
                    tenancy.c.id == c.genesis.tenancy_id,
                )
            )
            == identifier
        )
        assert (
            connection.scalar(
                select(signing_credential.c.current_hash).where(
                    signing_credential.c.id == head["id"],
                )
            )
            == head["current_hash"]
        )


# Both OCI check scopes admit and seal read evidence with the real restricted worker.
@pytest.mark.parametrize("fleet", [False, True], ids=["individual", "fleet"])
def test_oci_assigned_configuration_check_http(management_worker, monkeypatch, fleet):
    from otm.configuration.drift import ConfigurationChecks
    from otm.configuration.drift_http import drift_router
    from otm.configuration.drift_worker import ConfigurationCheckWorker
    from otm.storage.enqueue import CONFIGURATION_CHECK_TASK
    from otm.tenancies.signing_keys import require_signing_admission, signing_dispatch_allowed

    fixture = activate_guarded(management_worker, monkeypatch)
    x = management_worker.x
    c = x.c
    origin = "https://127.0.0.1:8445"
    policy = NS(policy=fixture.policy, execution_paused=False)
    loader = Mock(return_value=policy)
    queue = InspectionEnqueuer(
        workspace_queue(c.policy.workspace_id), task=CONFIGURATION_CHECK_TASK
    )
    checks = ConfigurationChecks(
        c.store, policy=fixture.policy, policy_loader=loader, enqueuer=queue, provider_mode="oci"
    )
    checks.signing_guard = require_signing_admission
    x.service.configuration_checks = checks
    organization = development_organization(
        c.store, c.clock, c.policy.workspace_id, "capture@example.test"
    )
    organization.workflows = x.service
    app = create_app(c.sessions, BrowserSettings(public_origin=origin))
    app.include_router(drift_router(checks))
    app.include_router(organization_router(organization))
    c.clock.return_value += timedelta(seconds=30)
    session = c.service.sign_in(login_command(c))

    # Match provider answers deterministically while using real scope/queue/evidence SQL.
    def observe(target, guard):
        guard()
        assert target.tenancy_id == fixture.genesis.tenancy_id
        assert target.baseline_id == fixture.intent.baseline.id
        keys = ("policy", "quota", "budget", "namespace")
        return (
            tuple(NS(logical_key=key, object_ocid=f"ocid1.{key}.oc1..synthetic") for key in keys),
            dict.fromkeys(keys, True) | {"policy": False},
        )

    worker = ConfigurationCheckWorker(
        management_worker.engine,
        c.policy.workspace_id,
        c.clock,
        loader,
        NS(policy=fixture.policy),
        signing_dispatch=signing_dispatch_allowed,
        oci_observer=observe,
    )
    identifier = fixture.genesis.tenancy_id
    revision = select(tenancy.c.revision).where(tenancy.c.id == identifier)
    with c.engine.connect() as connection:
        registry_revision = connection.execute(revision).scalar_one()
    with TestClient(app, base_url=origin) as client:
        assert client.get(f"/api/configuration/drift/{identifier}").status_code == 401
        client.cookies.set(COOKIE_NAME, session.handle.get_secret_value())
        before = client.get(f"/api/tenancies/{identifier}").json()["tenancy"]
        assert before["configuration_check_state"] == "not_checked"
        headers = {"Origin": origin, "X-OTM-Request": "1"}
        request = {"client_request_key": str(uuid4())}
        if not fleet:
            request["tenancy_id"] = str(identifier)
        accepted = client.post("/api/configuration/checks", headers=headers, json=request)
        assert accepted.status_code == 202 and accepted.json()["provider_mode"] == "oci"
        replay = client.post("/api/configuration/checks", headers=headers, json=request)
        assert replay.status_code == 202 and replay.json() == accepted.json()
        operation_id = UUID(accepted.json()["operation_id"])
        worker.oci_observer = Mock(side_effect=observe)
        worker.run(operation_id)
        worker.run(operation_id)
        worker.oci_observer.assert_called_once()
        detail = client.get(f"/api/configuration/drift/{identifier}").json()
        assert detail["provider_mode"] == "oci" and detail["state"] == "drifted"
        assert detail["confirmed_issue_count"] == 1
        after = client.get(f"/api/tenancies/{identifier}").json()["tenancy"]
        assert after["configuration_check_state"] == "drifted"
        assert after["baseline_version_id"] == before["baseline_version_id"]
    with c.engine.connect() as connection:
        assert connection.execute(revision).scalar_one() == registry_revision


# Real database roles enforce scoped admission, durable reconciliation and verified-head promotion.
@pytest.mark.parametrize(
    "repair_case",
    [
        "baseline",
        "baseline_fleet",
        "baseline_legacy",
        "cost",
        "override",
        "inherited",
        "recreation",
        "retired",
        "orphaned",
        "namespace",
        "deleted_namespace",
    ],
)
def test_oci_overrides_http_verify_and_reconcile(management_worker, monkeypatch, repair_case):
    import ast

    from test_onboarding_baseline_oci import baseline_case, binding

    from otm.configuration.drift import ConfigurationChecks
    from otm.configuration.drift_context import capture_target
    from otm.configuration.drift_http import drift_router
    from otm.configuration.drift_worker import ConfigurationCheckWorker
    from otm.configuration.override_worker_oci import OciOverrideWorker
    from otm.configuration.rollout import ConfigurationRollouts
    from otm.configuration.rollout_http import rollout_router
    from otm.storage.enqueue import CONFIGURATION_CHECK_TASK, CONFIGURATION_TASK
    from otm.storage.operation_directory import SqlOperationDirectory
    from otm.storage.organization import SqlOrganizationStore
    from otm.tenancies.signing_keys import require_signing_admission, signing_dispatch_allowed

    fixture = activate_guarded(management_worker, monkeypatch)
    c = management_worker.x.c
    child = fixture.genesis.tenancy_id
    role = "otm_override_api_" + uuid4().hex[:12]
    grants = [
        grant + " TO " + role
        for node in ast.walk(ast.parse(runtime_grant_source()))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for grant, _, grantees in [node.value.rpartition(" TO ")]
        if grant.startswith("GRANT ") and "otm_local_api" in grantees.split(",")
    ]
    with c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for grant in grants:
            driver.execute(grant)
    api_engine = create_engine(c.engine.url, connect_args={"options": "-c role=" + role})
    errors = []

    # Capture synthetic database diagnostics without logging queried parameters.
    @event.listens_for(api_engine, "handle_error")
    def record_error(context):
        errors.append(str(getattr(context.original_exception.diag, "message_primary", "")))

    try:
        store = SqlOrganizationStore(api_engine, c.sessions, c.clock)
        directory = SqlOperationDirectory(api_engine)
        origin = "https://127.0.0.1:8445"
        loader = Mock(return_value=NS(policy=fixture.policy, execution_paused=False))
        baseline_rollout = repair_case in {"baseline", "baseline_fleet", "baseline_legacy"}
        rollouts = ConfigurationRollouts(
            store,
            policy=fixture.policy,
            policy_loader=loader,
            enqueuer=InspectionEnqueuer(
                workspace_queue(c.policy.workspace_id), task=CONFIGURATION_TASK
            ),
            provider_mode="oci",
            baseline_rollout_enabled=baseline_rollout,
        )
        rollouts.signing_guard = require_signing_admission
        app = create_app(c.sessions, BrowserSettings(public_origin=origin))
        app.include_router(rollout_router(rollouts, overrides_only=not baseline_rollout))
        checks = ConfigurationChecks(
            store,
            policy=fixture.policy,
            policy_loader=loader,
            provider_mode="oci",
            enqueuer=InspectionEnqueuer(
                workspace_queue(c.policy.workspace_id), task=CONFIGURATION_CHECK_TASK
            ),
        )
        app.include_router(drift_router(checks))
        c.clock.return_value = max(c.clock(), fixture.y.worker.clock()) + timedelta(seconds=30)
        session = c.service.sign_in(login_command(c))
        fake = baseline_case()
        fake.writer.baseline = fixture.intent.baseline
        for key in fake.writer.keys():
            for name, value in fake.writer.desired(key).items():
                setattr(fake.objects[key].data, name, value)
            fake.objects[key].data.freeform_tags = {"otm-binding": fake.writer.marker(key)}
        bindings = {key: binding(fake, key) for key in fake.writer.keys()}
        updates = {
            "policy": fake.identity.update_policy,
            "quota": fake.quotas.update_quota,
            "budget": fake.budgets.update_budget,
        }

        # Apply provider state independently of the acknowledgement, including a lost response.
        def send(key, identifier, details, **kwargs):
            assert kwargs["if_match"] == "actual-revision"
            assert identifier == bindings[key].object_ocid
            field = "amount" if key == "budget" else "statements"
            if key == "quota":
                raise oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")
            setattr(fake.objects[key].data, field, getattr(details, field))

        from functools import partial

        for key, dispatch in updates.items():
            dispatch.side_effect = partial(send, key)
        monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())

        # Mirror the runtime's writer composition without accessing external Vault or OCI.
        def writer(target, baseline_id, guard):
            assert target.tenancy_id == child and baseline_id == fixture.intent.baseline.id
            return fake.writer, bindings, guard

        worker = OciOverrideWorker(
            management_worker.engine,
            c.policy.workspace_id,
            c.clock,
            loader,
            writer,
            signing_dispatch=signing_dispatch_allowed,
            baseline_rollout_enabled=baseline_rollout,
        )
        with TestClient(app, base_url=origin) as client:
            editor_path = f"/api/configuration/overrides/{child}"
            assert client.get(editor_path).status_code == 401
            client.cookies.set(COOKIE_NAME, session.handle.get_secret_value())
            editor = client.get(editor_path).json()
            assert editor["can_edit"] and editor["baseline"]["publication_mode"] == "oci"
            assert client.get(f"/api/configuration/plans/{uuid4()}").status_code == 404
            headers = {"Origin": origin, "X-OTM-Request": "1"}
            context = {
                "tenancy_revision": editor["tenancy_revision"],
                "configuration_id": None,
                "baseline_version_id": editor["baseline"]["id"],
            }

            if repair_case == "cost":
                from otm.financial.contracts import CostPolicy
                from otm.financial.http import cost_router
                from otm.financial.service import CostCollections
                from otm.financial.worker import CostCollectionWorker
                from otm.providers.budget_oci import OciBudgetFacade
                from otm.storage.enqueue import COST_TASK
                from otm.storage.tables import financial_observation

                # The older setup test fixture uses placeholder input bodies for sealed resources.
                # Supply synthetic bindings while exercising actual signer-head and audit SQL.
                monkeypatch.setattr(
                    "otm.financial.context.registered_baseline_receipts",
                    Mock(
                        return_value=(fake.scope, fixture.intent.baseline, tuple(bindings.values()))
                    ),
                )
                profile = CostPolicy(profile="oci-usd-utc-1", retry_delays_seconds=())
                queue = InspectionEnqueuer(workspace_queue(c.policy.workspace_id), task=COST_TASK)
                costs = CostCollections(
                    store,
                    policy=fixture.policy,
                    policy_loader=loader,
                    enqueuer=queue,
                    profile=profile,
                )
                costs.signing_guard = require_signing_admission
                app.include_router(cost_router(costs))
                data = fake.objects["budget"].data
                data.amount, data.actual_spend, data.forecasted_spend = 731, 13.8, 19.42
                data.time_spend_computed, data.processing_period_type = c.clock(), "MONTH"
                data.budget_processing_period_start_offset = 1
                data.start_date = data.end_date = None

                # The restricted worker must revalidate its exact current attempt before reading.
                def materialize(assignment, guard):
                    assert assignment.tenancy_id == child
                    assert assignment.bindings["budget"] == bindings["budget"].object_ocid
                    guard()
                    return fake.writer, bindings["budget"], guard

                collector = CostCollectionWorker(
                    management_worker.engine,
                    c.policy.workspace_id,
                    c.clock,
                    loader,
                    OciBudgetFacade(fixture.policy, materialize, c.clock),
                    queue,
                    profile=profile,
                    signing_dispatch=signing_dispatch_allowed,
                )
                refresh = {"client_request_key": str(uuid4()), "tenancy_id": str(child)}
                before = client.post(
                    "/api/costs/refresh",
                    headers=headers,
                    json={
                        "client_request_key": str(uuid4()),
                    },
                )
                assert before.status_code == 409
                admitted = client.post("/api/costs/refresh", headers=headers, json=refresh)
                assert admitted.status_code == 202, (admitted.json(), errors)
                receipt = admitted.json()
                assert receipt["provider_mode"] == "oci" and receipt["accepted_count"] == 1
                replay = client.post("/api/costs/refresh", headers=headers, json=refresh)
                assert replay.status_code == 202 and replay.json() == receipt
                identifier = UUID(receipt["operation_ids"][0])
                collector.run(identifier)
                collector.run(identifier)
                fake.getters["budget"].assert_called_once()
                assert all(
                    not getter.called for key, getter in fake.getters.items() if key != "budget"
                )
                assert all(not dispatch.called for dispatch in updates.values())
                operation_result = directory.detail(c.policy.workspace_id, identifier)
                assert operation_result.operation.state == "succeeded"
                assert operation_result.operation.provider_mode == "oci"
                with api_engine.connect() as db:
                    registered = (
                        db.execute(select(tenancy).where(tenancy.c.id == child)).mappings().one()
                    )
                    value = costs.summaries(db, c.policy.workspace_id, (registered,))[child]
                    assert (
                        db.scalar(
                            select(func.count())
                            .select_from(financial_observation)
                            .where(
                                financial_observation.c.workspace_id == c.policy.workspace_id,
                                financial_observation.c.tenancy_id == child,
                            )
                        )
                        == 1
                    )
                assert (value.budget, value.actual, value.forecast) == (
                    "731.0000",
                    "13.8000",
                    "19.4200",
                )
                assert value.state == "current" and value.currency == "USD"
                return

            if repair_case == "baseline_legacy":
                from decimal import Decimal

                from otm.configuration.contracts import PublishBaseline, SaveBaselineDraft
                from otm.configuration.service import BaselineAuthoring
                from otm.providers.baseline_oci import OciBaselineQualifier

                with c.engine.connect() as db:
                    assert (
                        db.scalar(
                            select(tenancy.c.verified_baseline_version_id).where(
                                tenancy.c.id == child
                            )
                        )
                        is None
                    )
                source = fixture.intent.baseline
                source_content = source.content
                desired = source_content.model_copy(
                    update={
                        "monthly_budget_amount": source_content.monthly_budget_amount
                        + Decimal("10")
                    }
                )
                author = BaselineAuthoring(c.store, OciBaselineQualifier(), publication_mode="oci")
                principal = c.sessions.authenticate(session.handle.get_secret_value())
                draft = author.save(
                    principal, SaveBaselineDraft(based_on_id=source.id, content=desired)
                )
                successor = author.publish(
                    principal,
                    PublishBaseline(baseline_id=draft.id, expected_revision=draft.edit_revision),
                )
                preview = client.get("/api/configuration/updates/preview")
                assert preview.status_code == 200 and preview.json()["ready_count"] == 1
                admitted = client.post(
                    "/api/configuration/updates",
                    headers=headers,
                    json={
                        "client_request_key": str(uuid4()),
                        "preview_hash": preview.json()["preview_hash"],
                    },
                )
                assert admitted.status_code == 202, (admitted.json(), errors)
                operation_id = UUID(admitted.json()["operation_id"])
                worker.run(operation_id)
                worker.run(operation_id)
                progress = client.get(f"/api/configuration/updates/{operation_id}").json()
                assert progress["state"] == "succeeded", progress
                updates["budget"].assert_called_once()
                updates["policy"].assert_not_called()
                with c.engine.connect() as db:
                    applied = (
                        db.execute(select(tenancy).where(tenancy.c.id == child)).mappings().one()
                    )
                assert (
                    applied["baseline_version_id"]
                    == applied["verified_baseline_version_id"]
                    == successor.id
                )
                assert applied["operation_id"] is None
                return

            # Exercise fresh restricted repair for either an inherited or an overridden budget.
            def repair_budget(expected_amount, configuration, policy_writes):
                from otm.configuration.override_contracts import effective_content

                updates["budget"].side_effect = partial(send, "budget")
                fake.objects["budget"].data.amount = 901
                fake.objects["policy"].data.statements = ["Out-of-band policy difference"]

                # Real check persistence wraps the same read-only OCI provider comparison.
                def observe(assignment, guard):
                    effective = effective_content(fixture.intent.baseline, assignment.overrides)
                    inventory = tuple(bindings.values())
                    return inventory, fake.writer.observe_assigned(
                        inventory,
                        read_guard=guard,
                        effective=effective,
                        evidence=True,
                    )

                checker = ConfigurationCheckWorker(
                    management_worker.engine,
                    c.policy.workspace_id,
                    c.clock,
                    loader,
                    NS(policy=fixture.policy),
                    signing_dispatch=signing_dispatch_allowed,
                    oci_observer=observe,
                )
                check = client.post(
                    "/api/configuration/checks",
                    headers=headers,
                    json={
                        "client_request_key": str(uuid4()),
                        "tenancy_id": str(child),
                    },
                )
                assert check.status_code == 202
                checker.run(UUID(check.json()["operation_id"]))
                detail_path = f"/api/configuration/drift/{child}"
                drift = client.get(detail_path).json()
                assert drift["state"] == "drifted" and drift["confirmed_issue_count"] == 2
                assert {item["category"] for item in drift["categories"] if item["repairable"]} == {
                    "budget",
                    "policy",
                }
                repair = client.post(
                    "/api/configuration/repairs/preview",
                    headers=headers,
                    json={
                        "tenancy_id": str(child),
                        "categories": ["budget"],
                    },
                )
                assert repair.status_code == 200, repair.json()
                assert (
                    repair.json()["repair_observed"]["budget"]
                    == '{"monthly_amount": "901", "currency": "USD"}'
                )
                request = client.post(
                    "/api/configuration/updates",
                    headers=headers,
                    json={
                        "client_request_key": str(uuid4()),
                        "tenancy_id": str(child),
                        "preview_hash": repair.json()["preview_hash"],
                        "repair_categories": ["budget"],
                    },
                )
                assert request.status_code == 202, (request.json(), errors)
                repair_id = UUID(request.json()["operation_id"])
                before_budget = updates["budget"].call_count
                worker.run(repair_id)
                worker.run(repair_id)
                assert updates["budget"].call_count == before_budget + 1
                assert updates["policy"].call_count == policy_writes
                assert fake.objects["budget"].data.amount == expected_amount
                assert client.get(editor_path).json()["configuration"] == configuration
                with c.engine.connect() as db:
                    released = (
                        db.execute(select(tenancy).where(tenancy.c.id == child)).mappings().one()
                    )
                assert released["operation_id"] is None
                if configuration is None:
                    assert released["desired_configuration_id"] is None
                    assert released["last_verified_configuration_id"] is None
                result = client.get(detail_path).json()
                assert result["state"] == "drifted" and result["confirmed_issue_count"] == 1
                assert (
                    next(item for item in result["categories"] if item["category"] == "budget")[
                        "state"
                    ]
                    == "matching"
                )

            if repair_case == "inherited":
                repair_budget(
                    fixture.intent.baseline.content.monthly_budget_amount, None, policy_writes=0
                )
                return

            if repair_case in {
                "recreation",
                "retired",
                "orphaned",
                "namespace",
                "deleted_namespace",
            }:
                from functools import partial

                from otm.providers.onboarding_baseline_oci import BaselineObjectBinding
                from otm.tenancies.management_oci import current_baseline_bindings

                retired_namespace = repair_case == "namespace"
                retired = repair_case == "retired"
                deleted_namespace = repair_case == "deleted_namespace"
                orphaned = repair_case == "orphaned" or deleted_namespace
                category_keys = (
                    ("tags",)
                    if retired or orphaned or retired_namespace
                    else ("policy", "quota", "budget", "tags")
                )
                listers = {
                    "policy": fake.identity.list_policies,
                    "quota": fake.quotas.list_quotas,
                    "budget": fake.budgets.list_budgets,
                    "tag:Environment": fake.identity.list_tags,
                    "default:Environment": fake.identity.list_tag_defaults,
                }
                if retired:
                    listers = {"default:Environment": fake.identity.list_tag_defaults}
                if orphaned:
                    listers = {key: listing for key, listing in listers.items() if ":" in key}
                if retired_namespace:
                    listers = {}
                if deleted_namespace:
                    listers = {"namespace": fake.identity.list_tag_namespaces, **listers}
                fake.writer.scope = fake.writer.scope.model_copy(
                    update={
                        "tenancy_ocid": fixture.genesis.required_users.tenancy_ocid,
                        "parent_tenancy_ocid": fixture.genesis.required_users.parent_tenancy_ocid,
                    }
                )
                fake.scope = fake.writer.scope
                for key, response in fake.objects.items():
                    response.data.compartment_id = fake.scope.tenancy_ocid
                    response.data.freeform_tags = {"otm-binding": fake.writer.marker(key)}
                bindings.update({key: binding(fake, key) for key in fake.writer.keys()})
                originals = tuple(bindings.values())

                new_ids = {key: bindings[key].object_ocid + "recreated" for key in listers}
                expected_tag = new_ids.get(
                    "tag:Environment", bindings["tag:Environment"].object_ocid
                )
                expected_namespace = new_ids.get("namespace", bindings["namespace"].object_ocid)
                created = []
                tag_value = fake.objects["tag:Environment"].data
                tag_value.is_retired = retired or retired_namespace
                tag_value.lifecycle_state = "INACTIVE" if tag_value.is_retired else "ACTIVE"
                namespace_value = fake.objects["namespace"].data
                namespace_value.is_retired = retired_namespace
                namespace_value.lifecycle_state = "INACTIVE" if retired_namespace else "ACTIVE"

                # OCI reactivates the namespace without implicitly changing any definition.
                def reactivate_namespace(identifier, details, **options):
                    assert identifier == bindings["namespace"].object_ocid
                    assert details.is_retired is False and "if_match" not in options
                    namespace_value.is_retired = False
                    namespace_value.lifecycle_state = "ACTIVE"

                fake.identity.update_tag_namespace.side_effect = reactivate_namespace

                # Do not create a tag definition when the existing managed ID can be reactivated.
                def reactivate(parent, name, details, **options):
                    assert parent == bindings["namespace"].object_ocid and name == "Environment"
                    assert details.is_retired is False and options["if_match"] == "actual-revision"
                    assert not namespace_value.is_retired
                    tag_value.is_retired = False
                    tag_value.lifecycle_state = "ACTIVE"

                fake.identity.update_tag.side_effect = reactivate

                # Only OCI create changes the observed state; tag defaults must use the new parent.
                def recreate(key, *args, **kwargs):
                    data = fake.objects[key].data
                    details = args[-1]
                    if key.startswith("tag:"):
                        assert args[0] == expected_namespace
                        data.tag_namespace_id = expected_namespace
                    if key.startswith("default:"):
                        assert (
                            details.tag_definition_id == expected_tag and not tag_value.is_retired
                        )
                        data.tag_definition_id = details.tag_definition_id
                    else:
                        data.freeform_tags = details.freeform_tags
                    data.id = new_ids[key]
                    fake.getters[key].side_effect = None
                    created.append(key)
                    if key == "budget":
                        listers[key].return_value.data = [data]
                    return NS(data=NS(id=data.id))

                for key, listing in listers.items():
                    fake.getters[key].side_effect = oci.exceptions.ServiceError(
                        404, "NotAuthorizedOrNotFound", {}, "synthetic"
                    )
                    listing.return_value = NS(data=[], headers={})
                    fake.creators[key].side_effect = partial(recreate, key)

                retained_default = None
                if orphaned:
                    prior_default = bindings["default:Environment"]
                    retained_default = oci.identity.models.TagDefault(
                        id=prior_default.object_ocid,
                        compartment_id=fake.scope.tenancy_ocid,
                        tag_definition_id=prior_default.parent_ocid,
                    )
                    fake.identity.list_tag_defaults.return_value.data = [retained_default]

                # Follow-up reads use the active replacement bindings from the real database.
                def observe_replacements(assignment, guard):
                    with management_worker.engine.connect() as db:
                        inventory = current_baseline_bindings(
                            db, fixture.genesis, fake.scope, originals
                        )
                    return inventory, fake.writer.observe_assigned(
                        inventory, read_guard=guard, evidence=True
                    )

                checker = ConfigurationCheckWorker(
                    management_worker.engine,
                    c.policy.workspace_id,
                    c.clock,
                    loader,
                    NS(policy=fixture.policy),
                    signing_dispatch=signing_dispatch_allowed,
                    oci_observer=observe_replacements,
                )

                # Real HTTP admission and restricted native worker seal each check.
                def check_current():
                    response = client.post(
                        "/api/configuration/checks",
                        headers=headers,
                        json={"client_request_key": str(uuid4()), "tenancy_id": str(child)},
                    )
                    assert response.status_code == 202
                    checker.run(UUID(response.json()["operation_id"]))
                    return client.get(f"/api/configuration/drift/{child}").json()

                drift = check_current()
                assert drift["state"] == "drifted" and drift["confirmed_issue_count"] == len(
                    category_keys
                )
                assert {row["category"] for row in drift["categories"] if row["repairable"]} == set(
                    category_keys
                )
                preview = client.post(
                    "/api/configuration/repairs/preview",
                    headers=headers,
                    json={"tenancy_id": str(child), "categories": category_keys},
                )
                assert preview.status_code == 200, preview.json()
                if retired:
                    assert json.loads(preview.json()["repair_observed"]["tags"]) == {
                        "tag:Environment": "Retired",
                        "default:Environment": "Missing",
                    }
                elif orphaned:
                    expected_observed = {
                        "tag:Environment": "Missing",
                        "default:Environment": "References deleted tag definition",
                    }
                    if deleted_namespace:
                        expected_observed["namespace"] = "Missing"
                    assert (
                        json.loads(preview.json()["repair_observed"]["tags"]) == expected_observed
                    )
                elif retired_namespace:
                    assert json.loads(preview.json()["repair_observed"]["tags"]) == {
                        "namespace": "Retired",
                        "tag:Environment": "Retired",
                    }
                else:
                    assert preview.json()["repair_observed"] == {key: None for key in category_keys}
                admitted = client.post(
                    "/api/configuration/updates",
                    headers=headers,
                    json={
                        "client_request_key": str(uuid4()),
                        "tenancy_id": str(child),
                        "preview_hash": preview.json()["preview_hash"],
                        "repair_categories": category_keys,
                    },
                )
                assert admitted.status_code == 202, (admitted.json(), errors)
                repair_id = UUID(admitted.json()["operation_id"])
                with pytest.raises(DBAPIError), api_engine.begin() as db:
                    db.execute(
                        update(tenancy)
                        .where(tenancy.c.id == child)
                        .values(
                            operation_id=None,
                            configuration_observation={"oci_replacements": {"policy": {}}},
                            revision=tenancy.c.revision + 1,
                            updated_at=c.clock(),
                        )
                    )
                worker.run(repair_id)
                worker.run(repair_id)
                progress = client.get(f"/api/configuration/updates/{repair_id}").json()
                assert progress["state"] == "succeeded", progress
                assert created == list(listers)
                assert fake.identity.update_tag.call_count == int(retired or retired_namespace)
                assert fake.identity.update_tag_namespace.call_count == int(retired_namespace)
                assert fake.identity.create_tag.call_count == int(
                    not retired and not retired_namespace
                )
                assert fake.identity.create_tag_namespace.call_count == int(deleted_namespace)
                if retired_namespace:
                    fake.identity.create_tag_default.assert_not_called()
                fake.identity.delete_tag_default.assert_not_called()
                if orphaned:
                    assert fake.identity.list_tag_defaults.return_value.data == [retained_default]
                    assert retained_default.tag_definition_id != expected_tag

                assert all(not dispatch.called for dispatch in updates.values())
                with management_worker.engine.connect() as db:
                    inventory = current_baseline_bindings(
                        db, fixture.genesis, fake.scope, originals
                    )
                    current = (
                        db.execute(select(tenancy).where(tenancy.c.id == child)).mappings().one()
                    )
                assert {item.logical_key: item.object_ocid for item in inventory} == {
                    **{item.logical_key: item.object_ocid for item in originals},
                    **new_ids,
                }
                assert (
                    current["operation_id"] is None and current["desired_configuration_id"] is None
                )
                if retired_namespace:
                    assert current["configuration_observation"] is None
                else:
                    retained = current["configuration_observation"]["oci_replacements"]
                    assert (
                        BaselineObjectBinding.model_validate_json(
                            json.dumps(retained["default:Environment"])
                        ).parent_ocid
                        == expected_tag
                    )
                assert check_current()["state"] == "matching"
                return

            values = {
                "policy_override_statements": ["Allow group Test to inspect instances in tenancy"],
                "quota_override_statements": ["zero compute-core quotas in tenancy"],
                "monthly_budget_override_amount": "762",
            }
            preview = client.post(
                "/api/configuration/overrides/preview",
                headers=headers,
                json={
                    "context": context,
                    "tenancy_id": str(child),
                    "values": values,
                },
            )
            assert preview.status_code == 200 and preview.json()["ready_count"] == 1
            response = client.post(
                "/api/configuration/overrides",
                headers=headers,
                json={
                    "tenancy_id": str(child),
                    "overrides": values,
                    "override_mode": True,
                    "override_context": context,
                    "preview_hash": preview.json()["preview_hash"],
                    "client_request_key": str(uuid4()),
                },
            )
            assert response.status_code == 202, (response.json(), errors)
            identifier = UUID(response.json()["operation_id"])
            assert response.json()["provider_mode"] == "oci"
            with pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"), api_engine.begin() as db:
                db.execute(
                    audit_event.insert().values(
                        id=uuid4(),
                        workspace_id=c.policy.workspace_id,
                        operation_id=identifier,
                        actor="otm-worker:configuration",
                        actor_subject="otm-worker:configuration",
                        actor_snapshot={"kind": "worker", "subject": "configuration"},
                        kind="configuration_outcome",
                        at=c.clock(),
                        contract_version="configuration-update-1",
                        data={},
                        data_hash=canonical_hash({}),
                    )
                )
            with pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"), api_engine.begin() as db:
                intent_id = db.scalar(
                    select(operation.c.current_intent_event_id).where(operation.c.id == identifier)
                )
                db.execute(
                    operation_step.insert().values(
                        workspace_id=c.policy.workspace_id,
                        operation_id=identifier,
                        intent_revision=1,
                        step_key=f"configuration_check:{child}",
                        intent_event_id=intent_id,
                        command_kind="configuration_check",
                        contract_version="configuration-check-1",
                        inputs={},
                        state="running",
                        execution_generation=1,
                        attempt_number=1,
                        current_attempt_id=uuid4(),
                        effect_knowledge="none",
                    )
                )
            # Deferred foreign keys must not let the API preinsert receipts before its intent.
            with pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"), api_engine.begin() as db:
                original = (
                    db.execute(select(operation).where(operation.c.id == identifier))
                    .mappings()
                    .one()
                )
                fake_operation, fake_event = uuid4(), uuid4()
                db.execute(
                    operation.insert().values(
                        {
                            **original,
                            "id": fake_operation,
                            "current_intent_event_id": fake_event,
                            "client_request_key": uuid4(),
                        }
                    )
                )
                db.execute(
                    operation_step.insert().values(
                        workspace_id=c.policy.workspace_id,
                        operation_id=fake_operation,
                        intent_revision=1,
                        step_key=f"configuration_check:{child}",
                        intent_event_id=fake_event,
                        command_kind="configuration_check",
                        contract_version="configuration-check-1",
                        inputs={},
                        state="running",
                        execution_generation=1,
                        attempt_number=1,
                        current_attempt_id=uuid4(),
                        effect_knowledge="none",
                    )
                )
            worker.run(identifier)
            assert updates["policy"].call_count == updates["quota"].call_count == 1
            updates["budget"].assert_not_called()
            progress = f"/api/configuration/updates/{identifier}"
            held = client.get(progress).json()
            assert held["state"] == "needs_attention" and held["can_retry"]
            (held_step,) = directory.detail(c.policy.workspace_id, identifier).steps
            assert (held_step.state, held_step.attempt_number) == ("needs_attention", 1)
            with api_engine.connect() as db:
                state = db.execute(
                    select(operation.c.effect_knowledge).where(operation.c.id == identifier)
                ).scalar_one()
                assert state == "unknown"
            assert client.post(progress + "/retry", headers=headers).status_code == 202
            fake.objects["quota"].data.statements = values["quota_override_statements"]
            worker.run(identifier)
            worker.run(identifier)
            assert all(dispatch.call_count == 1 for dispatch in updates.values())
            assert client.get(progress).json()["state"] == "succeeded"
            (resumed_step,) = directory.detail(c.policy.workspace_id, identifier).steps
            assert (resumed_step.state, resumed_step.attempt_number) == ("verified", 2)
            edited = client.get(editor_path).json()
            assert (
                edited["values"]["policy_override_statements"]
                == values["policy_override_statements"]
            )
            assert (
                edited["values"]["quota_override_statements"] == values["quota_override_statements"]
            )
            with c.engine.connect() as db:
                row = db.execute(select(tenancy).where(tenancy.c.id == child)).mappings().one()
                target = capture_target(db, c.policy.workspace_id, row, fixture.policy)
            assert str(row["last_verified_configuration_id"]) == edited["configuration"]["id"]
            assert row["operation_id"] is None
            assert target.overrides.model_dump(mode="json") == edited["values"]

            # A real OCI 400 must release the child and preserve both prior configuration pins.
            retry_values = {**values, "policy_override_statements": ["Unsupported test statement"]}
            updates["policy"].side_effect = oci.exceptions.ServiceError(
                400, "InvalidParameter", {}, "synthetic"
            )

            # Every corrected submission gets its own preview and immutable history revision.
            def submit(values):
                current = client.get(editor_path).json()
                ctx = {
                    "tenancy_revision": current["tenancy_revision"],
                    "baseline_version_id": current["baseline"]["id"],
                    "configuration_id": current["configuration"]["id"],
                }
                preview = client.post(
                    "/api/configuration/overrides/preview",
                    headers=headers,
                    json={
                        "context": ctx,
                        "tenancy_id": str(child),
                        "values": values,
                    },
                )
                assert preview.status_code == 200 and preview.json()["ready_count"] == 1
                response = client.post(
                    "/api/configuration/overrides",
                    headers=headers,
                    json={
                        "tenancy_id": str(child),
                        "overrides": values,
                        "override_mode": True,
                        "override_context": ctx,
                        "preview_hash": preview.json()["preview_hash"],
                        "client_request_key": str(uuid4()),
                    },
                )
                assert response.status_code == 202, (response.json(), errors)
                return UUID(response.json()["operation_id"])

            rejected = submit(retry_values)
            with (
                pytest.raises(DBAPIError, match="OCI_CREDENTIAL_RESERVATION_UNVERIFIED"),
                management_worker.engine.begin() as db,
            ):
                db.execute(
                    update(tenancy)
                    .where(tenancy.c.id == child)
                    .values(
                        desired_configuration_id=UUID(edited["configuration"]["id"]),
                        operation_id=None,
                        updated_at=c.clock(),
                        revision=tenancy.c.revision + 1,
                    )
                )
            worker.run(rejected)
            worker.run(rejected)
            assert updates["policy"].call_count == 2
            restored = client.get(editor_path).json()
            assert restored["can_edit"] and restored["configuration"] == edited["configuration"]
            failure = client.get(f"/api/configuration/updates/{rejected}").json()
            assert failure["state"] == "failed" and not failure["can_retry"]
            assert failure["targets"][0]["safe_code"] == "CONFIGURATION_REJECTED"
            (rejected_step,) = directory.detail(c.policy.workspace_id, rejected).steps
            assert (rejected_step.state, rejected_step.attempt_number) == ("failed", 1)
            with c.engine.connect() as db:
                after = db.execute(select(tenancy).where(tenancy.c.id == child)).mappings().one()
            assert after["operation_id"] is None
            for field in (
                "desired_configuration_id",
                "last_verified_configuration_id",
                "configuration_verified_at",
                "verified_baseline_version_id",
            ):
                assert after[field] == row[field]

            # The rejected revision remains in history without blocking a newly reviewed submission.
            corrected = submit(values)
            worker.run(corrected)
            after = client.get(editor_path).json()
            assert (
                after["configuration"]["revision_number"]
                == edited["configuration"]["revision_number"] + 2
            )
            assert updates["policy"].call_count == 2

            if baseline_rollout:
                from otm.configuration.contracts import PublishBaseline, SaveBaselineDraft
                from otm.configuration.service import BaselineAuthoring
                from otm.providers.baseline_oci import OciBaselineQualifier

                author = BaselineAuthoring(c.store, OciBaselineQualifier(), publication_mode="oci")
                source = fixture.intent.baseline
                content = source.content.model_copy(
                    update={
                        "policy_statements": ("Allow group Test to read instances in tenancy",),
                        "tag_defaults": (
                            source.content.tag_defaults[0].model_copy(update={"value": "Updated"}),
                        ),
                    }
                )
                principal = c.sessions.authenticate(session.handle.get_secret_value())
                draft = author.save(
                    principal, SaveBaselineDraft(based_on_id=source.id, content=content)
                )
                successor = author.publish(
                    principal,
                    PublishBaseline(
                        baseline_id=draft.id,
                        expected_revision=draft.edit_revision,
                    ),
                )
                scoped = {"tenancy_id": str(child)} if repair_case == "baseline" else {}
                plan = client.post(
                    "/api/configuration/plans",
                    headers=headers,
                    json={
                        **scoped,
                        "client_request_key": str(uuid4()),
                    },
                )
                assert plan.status_code == 200, (plan.json(), errors)
                proposal = plan.json()
                assert proposal["preview"]["ready_count"] == 0
                assert proposal["preview"]["blockers"][0]["code"] == "OVERRIDE_REVIEW_REQUIRED"
                command = {
                    **scoped,
                    "client_request_key": str(uuid4()),
                    "plan_id": proposal["id"],
                    "preview_hash": proposal["preview"]["preview_hash"],
                }
                unresolved = client.post(
                    "/api/configuration/updates", headers=headers, json=command
                )
                assert unresolved.status_code == 409, unresolved.json()
                reviewed = client.post(
                    f"/api/configuration/plans/{proposal['id']}/reviews",
                    headers=headers,
                    json={
                        "tenancy_id": str(child),
                        "expected_revision": proposal["revision"],
                        "policy_choice": "keep_override",
                    },
                )
                assert (
                    reviewed.status_code == 200 and reviewed.json()["preview"]["ready_count"] == 1
                )
                command["preview_hash"] = reviewed.json()["preview"]["preview_hash"]
                admitted = client.post("/api/configuration/updates", headers=headers, json=command)
                assert admitted.status_code == 202, (admitted.json(), errors)

                # Independent GETs can only see the updated default after the exact OCI PUT.
                def update_default(identifier, details, **options):
                    assert identifier == bindings["default:Environment"].object_ocid
                    assert options["if_match"] == "actual-revision"
                    fake.objects["default:Environment"].data.value = details.value

                fake.identity.update_tag_default.side_effect = update_default
                operation_id = UUID(admitted.json()["operation_id"])
                worker.run(operation_id)
                worker.run(operation_id)
                progress = client.get(f"/api/configuration/updates/{operation_id}").json()
                assert progress["state"] == "succeeded", progress
                fake.identity.update_tag_default.assert_called_once()
                assert updates["policy"].call_count == 2
                assert fake.objects["default:Environment"].data.value == "Updated"
                with c.engine.connect() as db:
                    applied = (
                        db.execute(select(tenancy).where(tenancy.c.id == child)).mappings().one()
                    )
                assert (
                    applied["baseline_version_id"]
                    == applied["verified_baseline_version_id"]
                    == successor.id
                )
                assert applied["operation_id"] is None
                snapshot = applied["configuration_observation"]["oci_assignment"]
                assert set(snapshot["bindings"]) == set(bindings)
                assert snapshot["baseline_id"] == str(successor.id)
                updated = client.get(editor_path).json()
                assert updated["values"] == after["values"]
                return

            repair_budget(762, after["configuration"], policy_writes=2)
    finally:
        api_engine.dispose()
        with c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# Both choices use the real native admission, restricted roles and exact activation triggers.
# Verify legacy updates, two isolated grants and a new grant beside preserved legacy access.
@pytest.mark.parametrize(
    "profiles",
    [
        "legacy",
        "isolated",
        "mixed",
        "consolidated",
        "migrated",
        "transfer_keep",
        "transfer_remove",
        "transfer_keep_reverse_remove",
        "transfer_keep_then_remove_member",
    ],
)
def test_oci_shared_member_workload_policy(management_worker, monkeypatch, profiles):
    import ast

    from otm.providers import shared_compartments_oci, shared_member_policy_oci
    from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
    from otm.storage.operation_directory import SqlOperationDirectory
    from otm.storage.organization import SqlOrganizationStore
    from otm.tenancies.contracts import OrganizationAction
    from otm.tenancies.shared_member_oci import OciSharedMemberWorker
    from otm.tenancies.workflows_oci import OciOrganizationWorkflows

    w = management_worker
    fixture = activate_guarded(w, monkeypatch, kind="shared")
    x, c = w.x, w.x.c
    c.clock.return_value = max(c.clock(), fixture.y.worker.clock()) + timedelta(seconds=30)
    session = c.service.sign_in(login_command(c))
    principal = c.sessions.authenticate(session.handle.get_secret_value())
    child_id = fixture.genesis.tenancy_id
    child_ocid = fixture.y.child.tenancy_ocid
    compartment_ocid = "ocid1.compartment.oc1..syntheticworkload"
    policy_ocid = "ocid1.policy.oc1..syntheticmemberaccess"
    role = "otm_member_api_" + uuid4().hex[:12]
    with c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for node in ast.walk(ast.parse(runtime_grant_source())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                grant, _, grantees = node.value.rpartition(" TO ")
                if grant.startswith("GRANT ") and "otm_local_api" in grantees.split(","):
                    driver.execute(grant + " TO " + role)
    api_engine = create_engine(c.engine.url, connect_args={"options": "-c role=" + role})
    try:
        service = OciOrganizationWorkflows(
            SqlOrganizationStore(api_engine, c.sessions, c.clock),
            lambda: x.settings,
            lambda: x.provider,
            Mock(),
            Mock(),
        )
        identity, users = Mock(), Mock()
        inventory, stored, policies = [], {}, {}
        identity.list_compartments.side_effect = lambda *_, **__: NS(data=inventory, headers={})
        monkeypatch.setattr(shared_compartments_oci, "require_write_transport", Mock())
        monkeypatch.setattr(shared_member_policy_oci, "require_write_transport", Mock())

        # Persist a synthetic compartment exactly as returned by the native write.
        def make_compartment(details, **kwargs):
            value = NS(
                id=compartment_ocid,
                compartment_id=details.compartment_id,
                name=details.name,
                description=details.description,
                lifecycle_state="ACTIVE",
            )
            inventory.append(value)
            return NS(data=value)

        identity.create_compartment.side_effect = make_compartment
        identity.get_compartment.side_effect = lambda *_, **__: NS(data=inventory[0])

        # Capture the exact synthetic user binding without granting an administrative group.
        def make_user(request, *, before_send, capture_receipt, scope_verified):
            before_send()
            suffix = len(stored.get("users", [])) + 1
            user = ChildUserBinding(
                scope=ChildIdentityScope(
                    parent_tenancy_ocid=x.settings.oci.tenancy_ocid,
                    tenancy_ocid=child_ocid,
                    domain_ocid="ocid1.domain.oc1..syntheticdefault",
                ),
                purpose="member",
                scim_id=f"{suffix:032x}",
                user_ocid=f"ocid1.user.oc1..syntheticmember{suffix}",
                user_name=request.user_name,
                external_id=request.marker,
            )
            users.scope = user.scope
            assert scope_verified and request.contact.effective_email == "activation@example.test"
            stored.setdefault("users", []).append(user.user_ocid)
            stored.setdefault("full_capabilities", []).append(request.member_full_capabilities)
            capture_receipt(user)
            return user

        users.create.side_effect = make_user

        # Keep the exact policy OCID and independently expose its last committed statements.
        def make_policy(details, **kwargs):
            identifier = (
                policy_ocid
                if details.name == shared_member_policy_oci.NAME
                else f"ocid1.policy.oc1..syntheticmember{len(policies) + 1}"
            )
            policies[identifier] = NS(
                id=identifier,
                compartment_id=details.compartment_id,
                name=details.name,
                description=details.description,
                statements=details.statements,
                lifecycle_state="ACTIVE",
            )
            return NS(data=policies[identifier])

        # The second addition must update the same policy at the verified revision.
        def update_policy(identifier, details, *, if_match, retry_strategy):
            assert identifier == policy_ocid and if_match == "policy-etag"
            policies[identifier].statements = details.statements
            return NS(data=policies[identifier])

        identity.create_policy.side_effect = make_policy
        identity.update_policy.side_effect = update_policy
        identity.get_policy.side_effect = lambda identifier, **_: NS(
            data=policies[identifier], headers={"etag": "policy-etag"}
        )

        # Use provider doubles only at the scoped child client boundary.
        def clients(assignment, guard, *, domain):
            assert (
                assignment.home_region == "us-ashburn-1" and assignment.tenancy_ocid == child_ocid
            )
            guard()
            return identity, users if domain else None, guard

        service.shared_member_clients = clients
        worker = OciSharedMemberWorker(
            NS(
                engine=w.engine,
                workspace=c.policy.workspace_id,
                clock=c.clock,
                _locked=fixture.y.worker._locked,
            ),
            NS(
                policy=lambda: NS(policy=fixture.policy, execution_paused=False),
                oracle_mail=x.settings.activation_mail_policy,
                settings_loader=lambda: x.settings,
                shared_member_clients=clients,
            ),
        )
        candidates = []
        for person in c.store.head(principal).people:
            view = service.preview(principal, person.id)
            if person.id != x.person.id and "join_shared" in view.actions:
                candidates.append(person)
        assert len(candidates) >= 2
        for number, person in enumerate(candidates[:2]):
            legacy = profiles == "legacy" or (profiles in {"mixed", "migrated"} and number == 0)
            if legacy or profiles in {"isolated", "mixed"}:
                monkeypatch.setattr(
                    "otm.tenancies.workflows_oci.SHARED_MEMBER_PROFILE",
                    "workload-1" if legacy else "compartment-admin-2",
                )
            else:
                monkeypatch.setattr(
                    "otm.tenancies.workflows_oci.SHARED_MEMBER_PROFILE", "consolidated-admin-3"
                )
            if profiles == "migrated" and number == 1:
                policies[policy_ocid].statements = shared_member_policy_oci.consolidated_statements(
                    [(stored["users"][0], compartment_ocid)]
                )
            details = service.tenancy_detail(principal, child_id, include_compartments=True)
            assert {p.ocid for p in details.compartment_parents} == (
                {child_ocid, compartment_ocid} if number else {child_ocid}
            )
            view = service.preview(principal, person.id)
            choice = (
                {"existing_compartment_ocid": compartment_ocid}
                if number
                else {"parent_compartment_ocid": child_ocid, "compartment_name": "workload"}
            )
            command = OrganizationAction(
                client_request_key=uuid4(),
                context=view.context,
                person_id=person.id,
                action="join_shared",
                tenancy_id=child_id,
                **choice,
            )
            receipt = service.act(principal, command)
            assert receipt.state == "queued" and receipt.provider_mode == "oci"
            assert service.act(principal, command) == receipt
            # Guard both resolved lineage and the deferred-FK insertion-order attack.
            for unresolved in (False, True):
                with (
                    pytest.raises(DBAPIError, match="OCI_WORKER_REQUIRED"),
                    api_engine.begin() as db,
                ):
                    row = (
                        db.execute(
                            select(operation).where(
                                operation.c.id == receipt.operation_id,
                            )
                        )
                        .mappings()
                        .one()
                    )
                    db.execute(
                        operation_step.insert().values(
                            workspace_id=c.policy.workspace_id,
                            operation_id=receipt.operation_id,
                            intent_revision=1,
                            step_key="apply_lifecycle",
                            intent_event_id=uuid4()
                            if unresolved
                            else row["current_intent_event_id"],
                            command_kind="organization_action",
                            contract_version="organization-action-1",
                            inputs={},
                            state="verified",
                            execution_generation=1,
                            attempt_number=1,
                            current_attempt_id=uuid4(),
                            effect_knowledge="known",
                        )
                    )
            assert worker.handles(receipt.operation_id)
            worker._run(receipt.operation_id)
            worker.run(receipt.operation_id)
            with c.engine.connect() as db:
                row = (
                    db.execute(
                        select(operation).where(
                            operation.c.id == receipt.operation_id,
                        )
                    )
                    .mappings()
                    .one()
                )
                assert row["state"] == "succeeded", row["stage"]
                assert (
                    db.scalar(select(tenancy.c.operation_id).where(tenancy.c.id == child_id))
                    is None
                )
            assert (
                SqlOperationDirectory(api_engine)
                .detail(
                    c.policy.workspace_id,
                    receipt.operation_id,
                )
                .operation.provider_mode
                == "oci"
            )
        identity.create_compartment.assert_called_once()
        identity.delete_policy.assert_not_called()
        if profiles in {"consolidated", "migrated"} or profiles.startswith("transfer_"):
            assert stored["full_capabilities"] == (
                [None, True] if profiles == "migrated" else [True, True]
            )
            identity.create_policy.assert_called_once()
            identity.update_policy.assert_called_once()
            assert len(policies) == 1
            entry = policies[policy_ocid]
            assert (
                entry.name == shared_member_policy_oci.NAME and entry.compartment_id == child_ocid
            )
            assert tuple(entry.statements) == shared_member_policy_oci.consolidated_statements(
                [(user, compartment_ocid) for user in stored["users"]]
            )
            if profiles.startswith("transfer_"):
                from otm.providers.onboarding_access_oci import (
                    ChildAccessReceipt,
                    ChildAdministratorTargets,
                )
                from otm.tenancies import shared_member_oci as member_module

                keep = profiles.startswith("transfer_keep")
                reverse_remove = profiles == "transfer_keep_reverse_remove"
                target = candidates[0]
                selected_user = stored["users"][0]
                original_owner = service.preview(principal, x.person.id)
                assert "transfer_owner" in original_owner.actions
                monkeypatch.setattr(
                    "otm.tenancies.owner_transfer_plan_oci.owner_access.domain",
                    Mock(return_value=users.scope.domain_ocid),
                )

                # Synthetic provider receipts still pass through the real restricted worker writes.
                def provider_transfer(
                    dispatcher,
                    identifier,
                    intent,
                    child,
                    former,
                    subject,
                    receipts,
                    grants,
                    saved_policy,
                ):
                    assert saved_policy == policy_ocid and subject.user_ocid == selected_user
                    assert len(grants) == 2 and former["person_id"] == x.person.id
                    targets = ChildAdministratorTargets(
                        scope=subject.scope,
                        group_id="a" * 32,
                        role_id="b" * 32,
                        group_ocid="ocid1.group.oc1..syntheticadministrators",
                    )
                    for kind, provider_id in (
                        ("group", "ocid1.groupmembership.oc1..syntheticsuccessor"),
                        ("role", "c" * 32),
                    ):
                        dispatcher._checkpoint(identifier, kind, None, {"sent": True}, sending=True)
                        value = ChildAccessReceipt(
                            kind=kind, provider_id=provider_id, subject=subject, targets=targets
                        )
                        dispatcher._checkpoint(
                            identifier, kind, {"sent": True}, {"ack": value.model_dump(mode="json")}
                        )
                    dispatcher._checkpoint(
                        identifier, "recipient", None, {"ack": subject.model_dump(mode="json")}
                    )
                    dispatcher._checkpoint(identifier, "policy", None, {"sent": True}, sending=True)
                    policies[policy_ocid].statements = shared_member_policy_oci.member_statements(
                        stored["users"][1], compartment_ocid
                    )
                    dispatcher._checkpoint(
                        identifier, "policy", {"sent": True}, {"ack": policy_ocid}
                    )
                    if not keep:
                        for phase, verified in (
                            ("former_group", "ocid1.groupmembership.oc1..syntheticformer"),
                            ("former_role", "d" * 32),
                            ("outgoing", "e" * 32),
                        ):
                            dispatcher._checkpoint(
                                identifier, phase, None, {"sent": True}, sending=True
                            )
                            dispatcher._checkpoint(
                                identifier, phase, {"sent": True}, {"ack": verified}
                            )
                    dispatcher._publish_transfer(
                        identifier, subject, "ocid1.policy.oc1..syntheticsystemadmin"
                    )

                monkeypatch.setattr(member_module, "run_owner_transfer", provider_transfer)
                command = OrganizationAction(
                    client_request_key=uuid4(),
                    context=original_owner.context,
                    person_id=x.person.id,
                    tenancy_id=child_id,
                    action="transfer_owner",
                    recipient_person_id=target.id,
                    former_owner_disposition="keep_member" if keep else "remove",
                    confirm_shared=True,
                    confirm_destructive=not keep,
                )
                accepted = service.act(principal, command)
                assert accepted.provider_mode == "oci" and worker.handles(accepted.operation_id)
                worker._run(accepted.operation_id)
                worker.run(accepted.operation_id)
                with c.engine.connect() as db:
                    records = (
                        db.execute(
                            select(tenancy_membership).where(
                                tenancy_membership.c.tenancy_id == child_id
                            )
                        )
                        .mappings()
                        .all()
                    )
                    current_owners = [
                        record
                        for record in records
                        if record["role"] == "owner" and record["status"] == "active"
                    ]
                    assert [
                        (record["person_id"], record["user_ocid"]) for record in current_owners
                    ] == [(target.id, selected_user)]
                    old = next(record for record in records if record["person_id"] == x.person.id)
                    assert old["status"] == ("active" if keep else "removed")
                    assert old["cleanup_required"] is not keep
                    other = next(
                        record for record in records if record["person_id"] == candidates[1].id
                    )
                    assert (
                        other["compartment_ocid"] == compartment_ocid
                        and other["status"] == "active"
                    )
                    assert worker._previous(db, child_id, consolidated=True) == (
                        ((stored["users"][1], compartment_ocid),),
                        policy_ocid,
                    )
                completed = SqlOperationDirectory(api_engine).detail(
                    c.policy.workspace_id, accepted.operation_id
                )
                assert (
                    completed.operation.state == "succeeded"
                    and completed.operation.provider_mode == "oci"
                )
                identity.delete_compartment.assert_not_called()
                if keep:
                    # The guarded fixture's original setup steps are synthetic. The real query
                    # still authenticates the protected Keep event before resolving their IDs.
                    old_binding = ChildUserBinding(
                        scope=users.scope,
                        purpose="owner",
                        user_ocid=old["user_ocid"],
                        scim_id="7" * 32,
                        user_name=x.person.email,
                        external_id="synthetic-original",
                    )
                    old_targets = ChildAdministratorTargets(
                        scope=users.scope,
                        group_id="a" * 32,
                        role_id="b" * 32,
                        group_ocid="ocid1.group.oc1..syntheticadministrators",
                    )
                    monkeypatch.setattr(
                        "otm.tenancies.owner_transfer_source_oci.original_owner_access",
                        Mock(
                            return_value=(
                                old_binding,
                                ChildAccessReceipt(
                                    kind="group",
                                    subject=old_binding,
                                    targets=old_targets,
                                    provider_id="ocid1.groupmembership.oc1..syntheticoriginal",
                                ),
                                ChildAccessReceipt(
                                    kind="role",
                                    subject=old_binding,
                                    targets=old_targets,
                                    provider_id="8" * 32,
                                ),
                            )
                        ),
                    )

                    if profiles == "transfer_keep_then_remove_member":
                        # Check worker-only retirement independently of any owner publication.
                        def retire_retained(
                            dispatcher, identifier, _child, owner, retained, _receipts
                        ):
                            assert owner["person_id"] == target.id and retained[0] == old_binding
                            for phase, value in (
                                ("former_group", retained[1].provider_id),
                                ("former_role", retained[2].provider_id),
                                ("outgoing", old_binding.scim_id),
                            ):
                                dispatcher._checkpoint(
                                    identifier, phase, None, {"sent": True}, sending=True
                                )
                                dispatcher._checkpoint(
                                    identifier, phase, {"sent": True}, {"ack": value}
                                )
                            dispatcher._publish_removal(identifier, old_binding, None)

                        monkeypatch.setattr(
                            member_module, "run_retained_member_removal", retire_retained
                        )
                        preview = service.preview(principal, x.person.id)
                        assert "remove_member" in preview.actions
                        removal = service.act(
                            principal,
                            OrganizationAction(
                                client_request_key=uuid4(),
                                context=preview.context,
                                person_id=x.person.id,
                                tenancy_id=child_id,
                                action="remove_member",
                                confirm_destructive=True,
                            ),
                        )
                        worker._run(removal.operation_id)
                        assert (
                            SqlOperationDirectory(api_engine)
                            .detail(c.policy.workspace_id, removal.operation_id)
                            .operation.state
                            == "succeeded"
                        )
                        with c.engine.connect() as db:
                            retired = (
                                db.execute(
                                    select(tenancy_membership).where(
                                        tenancy_membership.c.id == old["id"],
                                    )
                                )
                                .mappings()
                                .one()
                            )
                            assert retired["status"] == "removed" and retired["cleanup_required"]
                            assert retired["compartment_ocid"] == old["compartment_ocid"]
                            assert worker._previous(db, child_id, consolidated=True) == (
                                ((stored["users"][1], compartment_ocid),),
                                policy_ocid,
                            )
                    else:
                        # A reverse transfer uses the original owner's protected Keep lineage and
                        # can restore that same account without a shared-policy write.
                        def reverse_transfer(
                            dispatcher,
                            identifier,
                            intent,
                            _child,
                            former,
                            binding,
                            _receipts,
                            _grants,
                            _policy_id,
                            *,
                            retained,
                        ):
                            assert retained[0] == binding and binding.user_ocid == old["user_ocid"]
                            assert former["user_ocid"] == selected_user
                            assert intent.associations[0].recipient_retained_owner
                            for phase, value in (
                                ("recipient", binding),
                                ("group", retained[1]),
                                ("role", retained[2]),
                            ):
                                dispatcher._checkpoint(
                                    identifier, phase, None, {"ack": value.model_dump(mode="json")}
                                )
                            if reverse_remove:
                                for phase, value in (
                                    (
                                        "former_group",
                                        "ocid1.groupmembership.oc1..syntheticsuccessor",
                                    ),
                                    ("former_role", "c" * 32),
                                    ("outgoing", "1" * 32),
                                ):
                                    dispatcher._checkpoint(
                                        identifier,
                                        phase,
                                        None,
                                        {"sent": True},
                                        sending=True,
                                    )
                                    dispatcher._checkpoint(
                                        identifier,
                                        phase,
                                        {"sent": True},
                                        {"ack": value},
                                    )
                            dispatcher._publish_transfer(
                                identifier, binding, "ocid1.policy.oc1..syntheticsystemadmin"
                            )

                        monkeypatch.setattr(member_module, "run_owner_transfer", reverse_transfer)
                        preview = service.preview(principal, target.id)
                        reverse = service.act(
                            principal,
                            OrganizationAction(
                                client_request_key=uuid4(),
                                context=preview.context,
                                person_id=target.id,
                                tenancy_id=child_id,
                                action="transfer_owner",
                                recipient_person_id=x.person.id,
                                former_owner_disposition="remove"
                                if reverse_remove
                                else "keep_member",
                                confirm_shared=True,
                                confirm_destructive=reverse_remove,
                            ),
                        )
                        worker._run(reverse.operation_id)
                        with c.engine.connect() as db:
                            restored = (
                                db.execute(
                                    select(tenancy_membership).where(
                                        tenancy_membership.c.tenancy_id == child_id,
                                        tenancy_membership.c.status == "active",
                                        tenancy_membership.c.role == "owner",
                                    )
                                )
                                .mappings()
                                .one()
                            )
                            assert restored["person_id"] == x.person.id
                            assert restored["user_ocid"] == old["user_ocid"]
                            assert worker._previous(db, child_id, consolidated=True) == (
                                ((stored["users"][1], compartment_ocid),),
                                policy_ocid,
                            )
            if profiles == "consolidated":
                from otm.tenancies import shared_member_oci as member_module

                deleted = []
                monkeypatch.setattr(
                    member_module, "require_member_identity", Mock(return_value="user-etag")
                )

                # Retire only the bound synthetic account after the worker commits the send fence.
                def delete_member(_users, binding, etag, fence, capture):
                    assert etag == "user-etag"
                    fence()
                    deleted.append(binding.user_ocid)
                    capture(binding.scim_id)

                monkeypatch.setattr(member_module, "delete_member_identity", delete_member)
                monkeypatch.setattr(member_module, "verify_member_absent", Mock())
                for number, person in enumerate(candidates[:2]):
                    view = service.preview(principal, person.id)
                    assert "remove_member" in view.actions
                    command = OrganizationAction(
                        client_request_key=uuid4(),
                        context=view.context,
                        person_id=person.id,
                        action="remove_member",
                        tenancy_id=child_id,
                        confirm_destructive=True,
                    )
                    accepted = service.act(principal, command)
                    assert accepted.provider_mode == "oci"
                    with (
                        pytest.raises(
                            DBAPIError, match="permission denied for table otm_tenancy_membership"
                        ),
                        api_engine.begin() as db,
                    ):
                        db.execute(
                            update(tenancy_membership)
                            .where(
                                tenancy_membership.c.tenancy_id == child_id,
                                tenancy_membership.c.person_id == person.id,
                            )
                            .values(status="removed", cleanup_required=True)
                        )
                    worker._run(accepted.operation_id)
                    worker.run(accepted.operation_id)
                    completed = SqlOperationDirectory(api_engine).detail(
                        c.policy.workspace_id, accepted.operation_id
                    )
                    assert completed.operation.state == "succeeded"
                    with c.engine.connect() as db:
                        member = (
                            db.execute(
                                select(tenancy_membership).where(
                                    tenancy_membership.c.person_id == person.id,
                                    tenancy_membership.c.tenancy_id == child_id,
                                )
                            )
                            .mappings()
                            .one()
                        )
                        assert member["status"] == "removed" and member["cleanup_required"]
                        assert member["compartment_ocid"] == compartment_ocid
                        assert (
                            db.scalar(
                                select(tenancy.c.operation_id).where(tenancy.c.id == child_id)
                            )
                            is None
                        )
                    assert deleted == stored["users"][: number + 1]
                    assert tuple(policies[policy_ocid].statements) == (
                        shared_member_policy_oci.consolidated_statements(
                            [(user, compartment_ocid) for user in stored["users"][number + 1 :]]
                        )
                        or shared_member_policy_oci.VACANT_STATEMENTS
                    )
                assert len(policies) == 1
                assert identity.update_policy.call_count == 3
                # A later addition reuses the same policy and replaces the expired statement.
                successor = candidates[0]
                view = service.preview(principal, successor.id)
                accepted = service.act(
                    principal,
                    OrganizationAction(
                        client_request_key=uuid4(),
                        context=view.context,
                        person_id=successor.id,
                        action="join_shared",
                        tenancy_id=child_id,
                        existing_compartment_ocid=compartment_ocid,
                    ),
                )
                worker._run(accepted.operation_id)
                assert tuple(policies[policy_ocid].statements) == (
                    shared_member_policy_oci.member_statements(stored["users"][2], compartment_ocid)
                )
                identity.create_policy.assert_called_once()
                assert identity.update_policy.call_count == 4
                identity.delete_compartment.assert_not_called()
                identity.delete_policy.assert_not_called()
        else:
            legacy_count = 2 if profiles == "legacy" else int(profiles in {"mixed", "migrated"})
            assert stored["full_capabilities"] == [None] * legacy_count + [True] * (
                2 - legacy_count
            )
            assert identity.create_policy.call_count == (1 if profiles == "legacy" else 2)
            assert identity.update_policy.call_count == int(profiles == "legacy")
            if legacy_count:
                assert len(policies[policy_ocid].statements) == 4
                for statement in policies[policy_ocid].statements:
                    assert all(user in statement for user in stored["users"][:legacy_count])
                    assert "all-resources" not in statement
                    assert all(user not in statement for user in stored["users"][legacy_count:])
            individual = [entry for key, entry in policies.items() if key != policy_ocid]
            for entry, user in zip(individual, stored["users"][legacy_count:], strict=True):
                assert entry.name.startswith("otm-shared-member-")
                assert entry.compartment_id == child_ocid
                assert tuple(entry.statements) == shared_member_policy_oci.member_statements(
                    user, compartment_ocid
                )
    finally:
        api_engine.dispose()
        with c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# Restricted worker permissions must switch the managed identity and durable rotation as one unit.
@pytest.mark.parametrize(("verified", "inherited"), [(True, False), (True, True), (False, False)])
def test_automation_replacement_cutover(management_worker, monkeypatch, verified, inherited):
    from concurrent.futures import ThreadPoolExecutor

    from otm.configuration.drift import ConfigurationChecks
    from otm.configuration.drift_contracts import ConfigurationCheckRequest
    from otm.configuration.rollout_contracts import ConfigurationOperationTarget
    from otm.providers.automation_replacement_oci import AutomationReplacementProof
    from otm.storage.operation_directory import SqlOperationDirectory
    from otm.tenancies.automation_recovery import (
        AutomationReplacementRequest,
        OciAutomationRecovery,
    )
    from otm.tenancies.automation_replacement_records import scheduled_rotation
    from otm.tenancies.automation_replacement_worker import AutomationReplacementWorker
    from otm.tenancies.credential_runtime_oci import OciCredentialRuntime
    from otm.tenancies.presence import PresenceChecks
    from otm.tenancies.presence_context import capture_snapshot
    from otm.tenancies.presence_contracts import PresenceCheckRequest
    from otm.tenancies.presence_source import load_oci_presence_source
    from otm.tenancies.recovery_password_contracts import RecoveryPasswordIntent
    from otm.tenancies.recovery_password_records import location_of
    from otm.tenancies.recovery_password_worker import RecoveryPasswordWorker
    from otm.tenancies.required_users import required_user_records
    from otm.tenancies.signing_key_records import current_key
    from otm.tenancies.signing_key_worker import SigningKeyWorker
    from otm.tenancies.signing_keys import SigningKeys, require_signing_admission

    w = management_worker
    fixture = activate_guarded(w, monkeypatch)
    original, c = fixture.genesis, w.x.c
    child_id = original.tenancy_id
    queue = fixture.enqueuer
    c.clock.return_value = max(c.clock(), fixture.y.worker.clock()) + timedelta(seconds=30)
    session = c.service.sign_in(login_command(c))
    principal = c.sessions.authenticate(session.handle.get_secret_value())
    clock = c.clock
    policy = NS(policy=fixture.policy, execution_paused=False, provider_mode="oci")
    runtime = NS(clock=clock, policy=Mock(return_value=policy), signing=Mock())
    keys = SigningKeys(c.store, runtime.policy, queue, provider_mode="oci")
    service = OciAutomationRecovery(keys, runtime)
    worker = SigningKeyWorker(
        w.engine, fixture.policy.workspace_id, clock, runtime.policy, Mock(), queue, Mock()
    )
    worker.automation_replacement = AutomationReplacementWorker(worker, runtime)
    finish = worker.automation_replacement.finish

    # Report the exact synthetic cutover exception before it becomes a safe operator status.
    def assert_publish(connection, row, *, succeeded):
        if verified and not succeeded:
            raise
        return finish(connection, row, succeeded=succeeded)

    monkeypatch.setattr(worker.automation_replacement, "finish", assert_publish)

    with w.engine.connect() as connection:
        _, head = keys.rows(connection, fixture.policy.workspace_id, child_id)
        recovery_head = (
            connection.execute(
                select(recovery_credential).where(
                    recovery_credential.c.workspace_id == fixture.policy.workspace_id,
                    recovery_credential.c.tenancy_id == child_id,
                )
            )
            .mappings()
            .one()
        )
        recovery_intent = RecoveryPasswordIntent(
            workspace_id=fixture.policy.workspace_id,
            phase="rotation",
            credential_id=recovery_head["id"],
            generation=1,
            location=location_of(recovery_head),
            target=ConfigurationOperationTarget(
                tenancy_ocid=location_of(recovery_head).target.tenancy_ocid,
                display_name="Synthetic",
            ),
            onboarding_operation_id=original.operation_id,
            expected_current="1",
            exposure_generation=1,
            due_at=clock() + timedelta(hours=4),
        )
        initial_key = current_key(head)
        initial_rotation = head["rotation_operation_id"]
        initial_due = scheduled_rotation(
            connection, fixture.policy.workspace_id, initial_rotation
        ).intent.due_at
    runtime.source = Mock(return_value=(original, dict(head)))
    signer = original.signer
    subject = signer.subject.model_copy(
        update={
            "scim_id": "f" * 32,
            "user_ocid": "ocid1.user.oc1..replacement",
            "external_id": "manual-replacement",
        }
    )
    proof = AutomationReplacementProof(
        prior=initial_key,
        user=subject,
        external_id=None,
        group=signer.group.model_copy(update={"subject": subject}),
        role=signer.role.model_copy(
            update={"subject": subject, "via_administrators": True if inherited else None}
        ),
        root_policy_ocid="ocid1.policy.oc1..synthetic",
    )
    verify = Mock(return_value=proof, side_effect=None if verified else ValueError("Unverified"))
    monkeypatch.setattr(
        "otm.tenancies.automation_replacement_worker.verify_automation_replacement", verify
    )
    digest = service.context(principal, child_id)[-1]
    command = AutomationReplacementRequest(
        preview_hash=digest,
        user_ocid=subject.user_ocid,
        acknowledged=True,
        client_request_key=uuid4(),
    )
    admission = service.start_replacement(principal, child_id, command)
    assert (
        service.start_replacement(principal, child_id, command).operation_id
        == admission.operation_id
    )
    worker.run(admission.operation_id)
    worker.run(admission.operation_id)
    verify.assert_called_once()
    with w.engine.begin() as connection:
        child, current = keys.rows(connection, fixture.policy.workspace_id, child_id)
        recorded = required_user_records(connection, fixture.policy.workspace_id, child)
        outcome = connection.scalar(
            select(operation.c.state).where(operation.c.id == admission.operation_id)
        )
        old_state = connection.scalar(
            select(operation.c.state).where(operation.c.id == initial_rotation)
        )
        if not verified:
            assert outcome == "failed" and old_state == "waiting"
            assert (
                current_key(current) == initial_key
                and current["rotation_operation_id"] == initial_rotation
            )
            return
        assert outcome == "succeeded" and old_state == "cancelled"
        assert recorded.users[0].identity.user_ocid == subject.user_ocid
        assert recorded.users[1].identity.user_ocid == original.recovery.subject.user_ocid
        assert current_key(current).version.secret_version == initial_key.version.secret_version
        assert current_key(current).version.fingerprint == initial_key.version.fingerprint
        assert current_key(current).retire_at == initial_key.retire_at
        successor = scheduled_rotation(
            connection, fixture.policy.workspace_id, current["rotation_operation_id"]
        )
        assert successor.intent.subject.provider_ocid == subject.user_ocid
        assert successor.intent.due_at == initial_due
        assert successor.intent.connection_revision == 2
        assert worker.current(
            connection, worker.locked(connection, current["rotation_operation_id"])
        )
        snapshot = capture_snapshot(
            connection,
            fixture.policy.workspace_id,
            child,
            fixture.policy,
            None,
            provider_mode="oci",
        )
        assert snapshot.subjects[0].provider_ocid == subject.user_ocid
        # A window already awaiting its original deadline resolves the verified new signer.
        recovery_worker = RecoveryPasswordWorker(
            w.engine,
            fixture.policy.workspace_id,
            clock,
            runtime.policy,
            Mock(),
            Mock(),
            Mock(),
            Mock(),
            provider_mode="oci",
        )
        machine = recovery_worker.context(connection, recovery_intent, uuid4(), uuid4())
        assert machine.connection_id == successor.intent.connection_id
        assert machine.connection_revision == successor.intent.connection_revision
        effective = load_oci_presence_source(connection, snapshot)
        # Resolve the production signing source through the new exact principal and same genesis.
        credential_runtime = OciCredentialRuntime.__new__(OciCredentialRuntime)
        credential_runtime.policy = runtime.policy
        credential_runtime.engine = w.engine
        credential_runtime.workspace = fixture.policy.workspace_id
        resolved, resolved_head = credential_runtime.source(
            successor.intent.subject, connection=connection
        )
        assert resolved == effective and current_key(resolved_head) == successor.intent.old
        assert bool(resolved.signer.role.via_administrators) == inherited
        with pytest.raises(ValueError, match="OCI_MANAGEMENT_BINDING_CHANGED"):
            credential_runtime.source(initial_key.version.target, connection=connection)

        assert (
            effective.signer.subject == subject and effective.signer.credential == signer.credential
        )

    detail = SqlOperationDirectory(c.engine).detail(
        fixture.policy.workspace_id, admission.operation_id
    )
    assert detail.operation.state == "succeeded"
    assert any(event.summary == "Automation account replaced" for event in detail.events)
    assert initial_key.version.secret_reference not in detail.model_dump_json()

    # Column grants enable only a proved cutover, not arbitrary updates of existing credentials.
    params = {"workspace": fixture.policy.workspace_id, "child": child_id}
    for statement, code in (
        (
            "UPDATE public.otm_user_presence_connection SET revision=revision+1 "
            "WHERE workspace_id=:workspace AND tenancy_id=:child AND state='active'",
            "PRESENCE_CONNECTION_IMMUTABLE",
        ),
        (
            "UPDATE public.otm_signing_credential SET target='{}'::jsonb "
            "WHERE workspace_id=:workspace AND tenancy_id=:child",
            "SIGNING_CREDENTIAL_ANCHOR_IMMUTABLE",
        ),
    ):
        with pytest.raises(DBAPIError, match=code), w.engine.begin() as connection:
            connection.execute(text(statement), params)

    # Both browser follow-ups can independently admit child-scoped checks after release of the
    # replacement reservation. Replaying the configuration request must return its first receipt.
    presence_queue, configuration_queue = Mock(), Mock()
    presence = PresenceChecks(
        c.store,
        policy=fixture.policy,
        policy_loader=runtime.policy,
        enqueuer=presence_queue,
        provider_mode="oci",
    )
    configuration = ConfigurationChecks(
        c.store,
        policy=fixture.policy,
        policy_loader=runtime.policy,
        enqueuer=configuration_queue,
        provider_mode="oci",
    )
    presence.signing_guard = configuration.signing_guard = require_signing_admission
    config_request = ConfigurationCheckRequest(
        tenancy_id=child_id, client_request_key=admission.operation_id
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        user_check = pool.submit(
            presence.start, principal, child_id, PresenceCheckRequest(client_request_key=uuid4())
        )
        config_check = pool.submit(configuration.start, principal, config_request)
        assert user_check.result().state == "queued"
        config_receipt = config_check.result()
        assert config_receipt.state == "queued"
    assert configuration.start(principal, config_request) == config_receipt
    presence_queue.enqueue.assert_called_once()
    configuration_queue.enqueue.assert_called_once()


# Real API reservations and restricted worker writes preserve adopted provenance for both actions.
@pytest.mark.parametrize(
    "action",
    [
        "remove_member",
        "transfer_keep",
        "transfer_remove",
        "proof_failed",
        "offboard",
        "offboard_failed",
    ],
)
def test_oci_adopted_account_lifecycle(management_worker, monkeypatch, action):
    from otm.email_policy import MailPolicy
    from otm.notifications.service import LifecycleNotifier, list_for_operation
    from otm.providers.onboarding_access_oci import ChildAccessReceipt
    from otm.storage.organization import SqlOrganizationStore
    from otm.tenancies import owner_transfer_worker_oci as transfer
    from otm.tenancies.contracts import AssociationChoice, OrganizationAction
    from otm.tenancies.offboarding_oci import OciOffboardingWorker
    from otm.tenancies.shared_member_oci import OciSharedMemberWorker
    from otm.tenancies.workflows_oci import OciOrganizationWorkflows

    w = management_worker
    c = activate_guarded(w, monkeypatch, kind="shared", imported=True)
    x, login = w.x, w.x.c
    login.clock.return_value = max(login.clock(), c.y.worker.clock()) + timedelta(seconds=30)
    session = login.service.sign_in(login_command(login))
    principal = login.sessions.authenticate(session.handle.get_secret_value())
    owner, member = c.facts["import_manifest"].members
    scope = c.genesis.signer.subject.scope
    identity, users = Mock(), Mock(scope=scope)
    events = []

    # The runtime imposes the real database guard while retaining a disposable OCI boundary.
    def clients(assignment, guard, *, domain):
        assert assignment.tenancy_id == c.genesis.tenancy_id and domain
        guard()
        return identity, users, guard

    service = OciOrganizationWorkflows(
        SqlOrganizationStore(login.engine, login.sessions, login.clock),
        lambda: x.settings,
        lambda: x.provider,
        Mock(),
        Mock(),
    )
    service.shared_member_clients = clients
    worker = OciSharedMemberWorker(
        NS(
            engine=w.engine,
            workspace=login.policy.workspace_id,
            clock=login.clock,
            _locked=c.y.worker._locked,
            notifications=LifecycleNotifier(
                MailPolicy(email_override="capture@example.test"), Mock()
            ),
        ),
        NS(
            policy=lambda: NS(policy=c.policy, execution_paused=False),
            oracle_mail=x.settings.activation_mail_policy,
            settings_loader=lambda: x.settings,
            shared_member_clients=clients,
            source=Mock(return_value=(c.genesis, None)),
            _configuration_signer=Mock(),
        ),
    )

    # Return the exact active local directory user with no OTM-generated external marker.
    def get_user(scim_id, **kwargs):
        record = next(
            m.access.identity for m in (owner, member) if m.access.identity.scim_id == scim_id
        )
        return NS(
            data=NS(
                id=scim_id,
                ocid=record.user_ocid,
                user_name=record.user_name,
                external_id=None,
                tenancy_ocid=scope.tenancy_ocid,
                domain_ocid=scope.domain_ocid,
                active=True,
                delete_in_progress=False,
                urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=NS(
                    is_federated_user=False
                ),
            )
        )

    users.client.get_user.side_effect = get_user

    # Model one successful scoped cascade and both independent absence reads.
    def delete_user(scim_id, **kwargs):
        if action != "remove_member":
            assert "proof" in events
        assert kwargs["force_delete"] is True
        events.append(("deleted", scim_id))
        return NS(status=204)

    users.client.delete_user.side_effect = delete_user
    users.identity.get_user.side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "test"
    )
    users.client.list_users.return_value = NS(data=NS(total_results=0, resources=[]))
    writer = Mock()
    monkeypatch.setattr(transfer, "ChildAccessWriter", Mock(return_value=writer))
    monkeypatch.setattr(
        transfer,
        "verify_root_administration_policy",
        Mock(return_value="ocid1.policy.oc1..syntheticadmin"),
    )

    # Supply existing independently scoped assignments to exercise inline proof and no-write Keep.
    def existing(_writer, subject, targets, kind, guard):
        guard()
        return ChildAccessReceipt(
            kind=kind,
            subject=subject,
            targets=targets,
            provider_id="ocid1.groupmembership.oc1..syntheticshare"
            if kind == "group"
            else "c" * 32,
        )

    # A rejected promotion proof must not get as far as any change to the former owner.
    def prove(_writer, subject, group, role, **kwargs):
        expected = owner if action == "remove_member" else member
        assert subject.user_ocid == expected.access.identity.user_ocid
        assert group.kind == "group" and role.kind == "role"
        if action == "proof_failed":
            raise ValueError("OCI_OWNER_TRANSFER_PROOF_CHANGED")
        events.append("proof")

    monkeypatch.setattr(transfer, "existing_adopted_administrator_grant", existing)
    monkeypatch.setattr(transfer, "prove_owner_access", prove)
    remove = action == "remove_member"
    offboard = action in {"offboard", "offboard_failed"}
    if offboard:
        from test_organization_fixtures import example_records
        from test_organization_storage_postgres import intake

        login.clock.return_value += timedelta(seconds=1)
        departed = next(
            person for person in login.store.head(principal).people if person.id == owner.person_id
        )
        login.store.ingest(
            principal,
            intake(
                login,
                "offboard-adopted-owner",
                rows=tuple(row for row in example_records() if row.email != departed.email),
            ),
        )
    view = service.preview(principal, member.person_id if remove else owner.person_id)
    request = "offboard_person" if offboard else "remove_member" if remove else "transfer_owner"
    assert request in view.actions
    receipt = service.act(
        principal,
        OrganizationAction(
            client_request_key=uuid4(),
            context=view.context,
            action=request,
            person_id=member.person_id if remove else owner.person_id,
            tenancy_id=c.genesis.tenancy_id,
            recipient_person_id=None if remove or offboard else member.person_id,
            former_owner_disposition=None
            if remove or offboard
            else "keep_member"
            if action == "transfer_keep"
            else "remove",
            plan=(
                AssociationChoice(
                    association_id=view.associations[0].id,
                    action="transfer",
                    recipient_person_id=member.person_id,
                    former_owner_disposition="remove",
                ),
            )
            if offboard
            else (),
            confirm_shared=True,
            confirm_destructive=action != "transfer_keep",
        ),
    )
    if action == "proof_failed":
        with pytest.raises(ValueError, match="OCI_OWNER_TRANSFER_PROOF_CHANGED"):
            worker._run(receipt.operation_id)
        users.client.delete_user.assert_not_called()
        return
    child_operation = receipt.operation_id
    if offboard:
        with w.engine.connect() as db:
            row = (
                db.execute(select(operation).where(operation.c.id == receipt.operation_id))
                .mappings()
                .one()
            )
            (child_operation,) = load_intent(
                db, row, onboarding_only=False
            ).intent.oci_offboarding_children
    if action == "offboard_failed":
        # Force a definitive preflight refusal and let the native shared worker settle it.
        with monkeypatch.context() as override:
            override.setattr(worker, "_run", Mock(side_effect=ValueError("TEST_PREFLIGHT")))
            worker.run(child_operation)
        parent = OciOffboardingWorker(worker.authority, service)
        parent.run(receipt.operation_id)
        parent.run(receipt.operation_id)
        with w.engine.connect() as db:
            assert not list_for_operation(db, login.policy.workspace_id, child_operation)
            (notice,) = list_for_operation(db, login.policy.workspace_id, receipt.operation_id)
            assert notice.event == "terminal_failure"
            assert notice.recipient == "capture@example.test"
            assert notice.state == "pending"
        users.client.delete_user.assert_not_called()
        return

    worker._run(child_operation)
    if offboard:
        OciOffboardingWorker(worker.authority, service).run(receipt.operation_id)
        assert service.preview(principal, owner.person_id).directory_status == "offboarded"
    with w.engine.connect() as db:
        rows = (
            db.execute(
                select(tenancy_membership).where(
                    tenancy_membership.c.tenancy_id == c.genesis.tenancy_id
                )
            )
            .mappings()
            .all()
        )
        state = db.scalar(select(operation.c.state).where(operation.c.id == receipt.operation_id))
    assert state == "succeeded"
    active_owner = next(r for r in rows if r["status"] == "active" and r["role"] == "owner")
    assert active_owner["user_ocid"] == (owner if remove else member).access.identity.user_ocid
    assert active_owner["imported_access"] == (owner if remove else member).access.model_dump(
        mode="json"
    )
    assert [e for e in events if isinstance(e, tuple)] == (
        []
        if action == "transfer_keep"
        else [("deleted", (member if remove else owner).access.identity.scim_id)]
    )
    identity.update_policy.assert_not_called()
    identity.delete_compartment.assert_not_called()
    writer.grant_verified_administrator.assert_not_called()
