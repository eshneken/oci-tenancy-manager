"""Real worker-role registration and activation must commit without relaxing OCI provenance."""

import json
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4, uuid5

import pytest
from psycopg import sql
from sqlalchemy import create_engine, event, func, select, update
from sqlalchemy.exc import DBAPIError
from test_finalization_oci import finalization_case
from test_oci_creation_admission_postgres import oci_admission
from test_oci_pending_registry_postgres import observed_case
from test_organization_storage_postgres import factors, login_case, organization_case

from otm.operations.contracts import InspectionPolicy, IntentEventData, canonical_hash
from otm.providers.onboarding_access_oci import public_fingerprint
from otm.providers.onboarding_identity_oci import ChildUserRequest
from otm.providers.onboarding_retirement_oci import (
    RETIREMENT_KEYS,
    ChildRetirementInput,
    ChildRetirementReceipt,
)
from otm.storage.enqueue import SIGNING_KEY_TASK, InspectionEnqueuer, workspace_queue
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
from otm.tenancies.setup_oci import OciChildSetupSteps
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan

pytestmark = pytest.mark.postgres
__all__ = ["oci_admission", "organization_case", "login_case", "factors"]


# Use the deployed worker's grants rather than an owner connection that could conceal privilege
# errors. Extract only its constant GRANT statements; no local services or OCI calls are started.
@pytest.fixture
def management_worker(oci_admission):
    import ast
    from pathlib import Path

    x = oci_admission
    role = "otm_management_worker_" + uuid4().hex[:12]
    source = Path("src/otm/local_development.py").read_text()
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
    worker = create_engine(x.c.engine.url, connect_args={"options": "-c role=" + role})
    try:
        yield NS(x=x, engine=worker, role=role)
    finally:
        worker.dispose()
        with x.c.engine.begin() as connection:
            driver = connection.connection.driver_connection
            driver.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            driver.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# Synthetic provider facts stand in for network calls only. Genuine admission, immutable worker
# audit records, SQL triggers, native queue admission, registration and activation remain real.
def guarded_case(w, monkeypatch, *, age_days=0):
    x = w.x
    y = observed_case(x)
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
                effect_knowledge="known",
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
        for purpose in ("automation", "recovery", "owner"):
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
        record(
            connection,
            "oci:verify_handoff",
            {
                "safe_code": "OCI_HANDOFF_VERIFIED",
                "proof": handoff.model_dump(mode="json"),
            },
            "oci-handoff-1",
        )
        command = rebind(p.command.model_dump(mode="json"))
        consent_data = p.consent["data"]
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


# Provider retirement calls are synthetic; their typed exact-target receipts are immutable and
# subsequently reauthenticated by the production activation method and real database guards.
def retirement_receipts(c):
    with c.w.engine.begin() as connection:
        for name in RETIREMENT_KEYS:
            from otm.secrets.vault_writer_oci import SecretReference

            reference = SecretReference.model_validate_json(json.dumps(c.bootstrap["reference"]))
            inputs = ChildRetirementInput(
                logical_key=name,
                handoff=c.handoff,
                protected=(c.genesis.signer.subject, c.genesis.recovery.subject, c.owner),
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
def activate_guarded(management_worker, monkeypatch, *, age_days=0):
    c = guarded_case(management_worker, monkeypatch, age_days=age_days)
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
            retirement_checks=RETIREMENT_KEYS,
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
            if mode == "pre_send_expiry":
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
    if mode in {"normal", "expiry", "ack_key", "ack_user", "ack_secret", "not_sent_bootstrap_user"}:
        assert sends == list(RETIREMENT_KEYS)
        assert baselines.count(False) == (2 if mode == "expiry" else 1)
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
