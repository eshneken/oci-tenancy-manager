"""Completed OCI setup is readable under the API role without write locks or mutable-state trust."""

import json
from types import SimpleNamespace as NS
from uuid import uuid4, uuid5

import pytest
from psycopg import sql
from sqlalchemy import create_engine, select, update
from test_finalization_oci import finalization_case
from test_oci_creation_admission_postgres import oci_admission
from test_oci_pending_registry_postgres import observed_case
from test_organization_storage_postgres import factors, login_case, organization_case

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_identity_oci import ChildUserRequest
from otm.providers.onboarding_retirement_oci import (
    RETIREMENT_KEYS,
    ChildRetirementInput,
    ChildRetirementReceipt,
)
from otm.storage.operation_directory import SqlOperationDirectory
from otm.storage.read_snapshot import read_snapshot
from otm.storage.tables import operation, operation_step
from otm.tenancies.finalization_oci import completed_finalization
from otm.tenancies.finalization_oci_contracts import OciFinalizationEvidence
from otm.tenancies.management_oci import OciManagementGenesis
from otm.tenancies.management_registration_oci import management_identifiers
from otm.tenancies.setup_oci import OciChildSetupSteps
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan

pytestmark = pytest.mark.postgres
__all__ = ["oci_admission", "organization_case", "login_case", "factors"]


# Rebind independently typed synthetic source fixtures to a genuinely admitted SQL operation.
# Provider facts are synthetic; audit inserts, constraints and readers use production code.
def completion_case(x, monkeypatch):
    y = observed_case(x)
    tenancy_id = y.registry.run(y.identifier)
    p = finalization_case(monkeypatch)
    with x.c.engine.begin() as connection:
        row = dict(
            connection.execute(select(operation).where(operation.c.id == y.identifier))
            .mappings()
            .one()
        )
    mapping = {
        str(p.identifier): str(y.identifier),
        p.worker.workspace: x.c.policy.workspace_id,
        str(p.genesis.tenancy_id): str(tenancy_id),
        str(p.genesis.intent_event_id): str(row["current_intent_event_id"]),
        p.handoff.scope.parent_tenancy_ocid: y.child.parent_tenancy_ocid,
        p.handoff.scope.tenancy_ocid: y.child.tenancy_ocid,
    }
    for purpose in ("automation", "recovery", "bootstrap"):
        mapping[str(uuid5(p.identifier, purpose + "-credential"))] = str(
            uuid5(y.identifier, purpose + "-credential")
        )
    for key, value in management_identifiers(p.identifier).items():
        mapping[str(value)] = str(management_identifiers(y.identifier)[key])

    # Values are replaced only by exact identity, preserving public key bytes and original receipts.
    def rebind(value):
        if isinstance(value, dict):
            return {key: rebind(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rebind(item) for item in value]
        return mapping.get(value, value) if isinstance(value, str) else value

    raw = rebind(p.genesis.model_dump(mode="json"))
    request = ChildUserRequest.model_validate_json(json.dumps(raw["signer"]["request"]))
    mapping[p.genesis.signer.request.marker] = request.marker
    raw = rebind(p.genesis.model_dump(mode="json"))
    raw["signer"]["child"] = y.child.model_dump(mode="json")
    genesis = OciManagementGenesis.model_validate_json(json.dumps(raw))
    handoff = p.handoff.model_copy(update={"child": y.child, "scope": genesis.signer.subject.scope})
    protected = (
        genesis.signer.subject,
        genesis.recovery.subject,
        p.owner.model_copy(update={"scope": handoff.scope}),
    )
    kernel = OciChildSetupSteps(y.worker)
    events = []
    with x.c.engine.begin() as connection:
        registration = y.worker._audit(connection, row, genesis)
        for name in RETIREMENT_KEYS:
            reference = genesis.signer.credential.model_copy(
                update={
                    "binding": genesis.signer.credential.binding.model_copy(
                        update={
                            "purpose": "bootstrap-key",
                            "credential_id": uuid5(y.identifier, "bootstrap-credential"),
                        }
                    )
                }
            )
            inputs = ChildRetirementInput(
                logical_key=name,
                handoff=handoff,
                protected=protected,
                reference=reference if name == "bootstrap_secret" else None,
                deletion_at=p.worker.clock() + __import__("datetime").timedelta(days=14)
                if name == "bootstrap_secret"
                else None,
            )
            plan = ChildSetupPlan(
                step_key="oci:retire:" + name,
                scope=handoff.scope,
                inputs=inputs,
                input_hash=canonical_hash(inputs.model_dump(mode="json")),
            )
            target = (
                reference.secret_ocid
                if name == "bootstrap_secret"
                else handoff.bootstrap_user_ocid
                + "/"
                + __import__(
                    "otm.providers.onboarding_access_oci", fromlist=["public_fingerprint"]
                ).public_fingerprint(handoff.public_key)
                if name == "bootstrap_key"
                else handoff.bootstrap_scim_id
                if name == "bootstrap_user"
                else handoff.activation_scim_id
            )
            receipt = ChildRetirementReceipt(
                logical_key=name,
                scope=handoff.scope,
                resource_id=target,
                deletion_at=inputs.deletion_at,
            )
            attempt = uuid4()
            proof = ChildSetupEvidence(
                safe_code="OCI_SETUP_VERIFIED",
                operation_id=y.identifier,
                attempt_id=attempt,
                operation_revision=row["revision"],
                plan=plan,
                receipt=receipt,
            )
            event = y.worker._audit(connection, row, proof)
            events.append(event)
            connection.execute(
                operation_step.insert().values(
                    workspace_id=x.c.policy.workspace_id,
                    operation_id=y.identifier,
                    intent_revision=row["current_intent_revision"],
                    intent_event_id=row["current_intent_event_id"],
                    step_key=plan.step_key,
                    command_kind="oci_onboarding",
                    contract_version="oci-setup-1",
                    inputs=plan.model_dump(mode="json"),
                    state="verified",
                    execution_generation=1,
                    attempt_number=1,
                    current_attempt_id=attempt,
                    effect_knowledge="known",
                    last_outcome=proof.model_dump(mode="json"),
                    verified_at=x.c.clock(),
                    evidence_event_id=event,
                )
            )
        completed = OciFinalizationEvidence(
            safe_code="OCI_SETUP_COMPLETED",
            operation_id=y.identifier,
            intent_event_id=row["current_intent_event_id"],
            tenancy_id=tenancy_id,
            operation_revision=row["revision"],
            checked_at=x.c.clock(),
            registration_event_id=registration,
            signing_key_hash="a" * 64,
            consent_event_id=uuid4(),
            retirement_checks=RETIREMENT_KEYS,
            retirement_event_ids=tuple(events),
        )
        event = y.worker._audit(connection, row, completed)
        connection.execute(
            operation_step.insert().values(
                workspace_id=x.c.policy.workspace_id,
                operation_id=y.identifier,
                intent_revision=row["current_intent_revision"],
                intent_event_id=row["current_intent_event_id"],
                step_key="retire_temporary",
                command_kind="onboarding",
                contract_version="oci-finalization-1",
                inputs={},
                state="verified",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=uuid4(),
                effect_knowledge="none",
                last_outcome=completed.model_dump(mode="json"),
                verified_at=x.c.clock(),
                evidence_event_id=event,
            )
        )
        connection.execute(
            update(operation)
            .where(operation.c.id == y.identifier)
            .values(state="succeeded", completed_at=x.c.clock())
        )
    return NS(
        kernel=kernel,
        row={**row, "state": "succeeded"},
        intent=NS(pending_tenancy_id=tenancy_id, oci_import_child=None),
        proof=completed,
        identifier=y.identifier,
    )


# The actual restricted API role and READ ONLY snapshot exercise both historical receipt reads and
# Operation Detail's completed-step decoder; SELECT FOR UPDATE would fail this test immediately.
def test_completed_setup_readers_work_in_restricted_readonly_snapshot(oci_admission, monkeypatch):
    x = oci_admission
    c = completion_case(x, monkeypatch)
    role = "otm_completion_reader_" + uuid4().hex[:12]
    with x.c.engine.begin() as connection:
        driver = connection.connection.driver_connection
        driver.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        driver.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        driver.execute(
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(
                sql.Identifier(role)
            )
        )
    api = create_engine(x.c.engine.url, connect_args={"options": "-c role=" + role})
    try:
        with read_snapshot(api) as connection:
            assert completed_finalization(c.kernel, connection, c.row, c.intent) == c.proof
        result = SqlOperationDirectory(api).detail(x.c.policy.workspace_id, c.identifier)
        assert result.operation.state == "succeeded"
        assert (
            next(s for s in result.steps if s.step_key == "retire_temporary").safe_code
            == "OCI_SETUP_COMPLETED"
        )
    finally:
        api.dispose()
        with x.c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# Exercise the installed SQL retirement contract independently of the provider's Python branch.
# A matching email alone or either missing administrator receipt must never waive cleanup.
def test_activation_owner_sql_retirement_contract(oci_admission):
    from psycopg.errors import RaiseException
    from psycopg.types.json import Jsonb

    handoff = dict(
        scope={"tenancy": "child"},
        activation_user_ocid="activation",
        activation_scim_id="subject",
        bootstrap_user_ocid="bootstrap",
        bootstrap_scim_id="temporary",
        administrator_targets={"group": "admins", "role": "administrator"},
    )
    email = "owner@example.test"
    subject = dict(
        purpose="owner",
        adopted=True,
        user_name=email,
        scope=handoff["scope"],
        user_ocid="activation",
        scim_id="subject",
    )
    request = dict(
        purpose="owner",
        owner_profile="email-1",
        user_name=email,
        contact={"original_email": email, "effective_email": email},
    )
    step = dict(receipt=subject, plan={"inputs": {"activation": subject, "request": request}})
    group = dict(
        kind="group", subject=subject, targets=handoff["administrator_targets"], provider_id="g"
    )
    role = dict(group, kind="role", provider_id="r", via_administrators=True)
    short = ["bootstrap_key", "bootstrap_user", "bootstrap_secret"]
    with oci_admission.c.engine.begin() as connection:
        driver = connection.connection.driver_connection

        # Isolate rejected proofs in savepoints so each case exercises the same installed guard.
        def keys(action="create_tenancy", proof=handoff, owner=step, member=group, grant=role):
            with driver.transaction():
                return driver.execute(
                    "SELECT public.otm_oci_retirement_keys(%s,%s,%s,%s,%s)",
                    (action, Jsonb(proof), Jsonb(owner), Jsonb(member), Jsonb(grant)),
                ).fetchone()[0]

        assert keys() == keys("import_tenancy", owner=None) == short
        distinct = dict(subject, adopted=False, user_ocid="another", scim_id="another")
        assert keys(owner={"receipt": distinct}) == list(RETIREMENT_KEYS)
        for changed in (
            {"proof": dict(handoff, activation_user_ocid="other")},
            {"proof": dict(handoff, activation_scim_id="other")},
            {"proof": dict(handoff, scope={"tenancy": "different"})},
            {"member": None},
            {"grant": dict(role, subject=distinct)},
            {"owner": dict(step, receipt=dict(subject, adopted=False))},
            {"owner": dict(step, plan={})},
        ):
            with pytest.raises(RaiseException, match="OCI_COMPLETION_RETIREMENT_CHANGED"):
                keys(**changed)
