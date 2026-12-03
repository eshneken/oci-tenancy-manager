"""OCI credential composition preserves exact source, version, worker attempt and egress fences."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_local_oci_creation import composition_case
from test_management_registration_oci import registration_case

from otm.operations.contracts import IntentEventData, canonical_hash
from otm.providers.recovery_password import PasswordLocation
from otm.providers.required_user_contracts import RequiredUserReadContext
from otm.tenancies.credential_runtime_oci import OciCredentialRuntime
from otm.tenancies.management_registration_oci import management_target, register_child_management
from otm.tenancies.signing_key_contracts import SigningKeyEvidence
from otm.tenancies.signing_key_engine import SigningRotationState
from otm.tenancies.signing_key_records import current_key


# Real registration contracts back an isolated runtime; no SDK transport or saved database is used.
def credential_runtime_case(monkeypatch):
    c = registration_case(monkeypatch)
    configured = composition_case(monkeypatch)
    c.loader = Mock(return_value=configured.settings)
    c.runtime = OciCredentialRuntime(
        c.steps, c.original.vault, c.loader, Mock(), c.worker.clock, Mock(), Mock(), Mock()
    )
    c.genesis, c.genesis_event = register_child_management(
        c.steps, c.identifier, c.runtime.policy().policy, c.enqueuer
    )
    c.head = c.tables["otm_signing_credential"][0]
    c.key = current_key(c.head)
    c.target = management_target(c.genesis, "automation")
    c.location = PasswordLocation(
        credential_id=c.genesis.recovery.reference.binding.credential_id,
        secret_reference=c.genesis.recovery.reference.secret_ocid,
        target=management_target(c.genesis, "recovery"),
    )
    c.factory = Mock(return_value=c.original.writer)
    monkeypatch.setattr(
        "otm.tenancies.credential_runtime_oci.configured_child_identity_writer", c.factory
    )
    return c


# Authority changes invalidate maintenance; disabling new creation preserves obligations.
@pytest.mark.parametrize("damage", [None, "disabled", "mode", "parent", "policy"])
def test_runtime_policy_distinguishes_admission_pause_and_authority_change(monkeypatch, damage):
    c = credential_runtime_case(monkeypatch)
    settings = c.loader.return_value
    if damage == "disabled":
        settings = settings.model_copy(
            update={"oci_creation": settings.oci_creation.model_copy(update={"enabled": False})}
        )
    elif damage == "mode":
        settings = settings.model_copy(update={"provider_mode": "simulated"})
    elif damage == "parent":
        settings = settings.model_copy(
            update={
                "oci": settings.oci.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
            }
        )
    elif damage == "policy":
        settings = settings.model_copy(
            update={
                "oci_creation": settings.oci_creation.model_copy(
                    update={"policy_revision": uuid4()}
                )
            }
        )
    c.loader.return_value = settings
    if damage in {None, "disabled"}:
        assert c.runtime.policy().provider_mode == "oci"
        assert c.runtime.policy().execution_paused is False
    else:
        with pytest.raises(ValueError, match="CONFIGURATION_CHANGED"):
            c.runtime.policy()


# Credential heads cannot redirect a registered principal or an original Vault secret.
@pytest.mark.parametrize("damage", [None, "target", "hash", "connection", "source"])
def test_runtime_source_and_original_versions_are_exact(monkeypatch, damage):
    c = credential_runtime_case(monkeypatch)
    target = c.target
    if damage == "target":
        target = target.model_copy(update={"provider_ocid": "ocid1.user.oc1..other"})
    elif damage == "hash":
        c.head["target_hash"] = "0" * 64
    elif damage == "connection":
        c.tables["otm_user_presence_connection"][0]["created_operation_id"] = uuid4()
    elif damage == "source":
        c.tables["otm_user_presence_connection"][0]["source_evidence_event_id"] = uuid4()
    if damage is not None:
        with pytest.raises(ValueError, match="BINDING_CHANGED"):
            c.runtime.source(target)
        return
    proof, head = c.runtime.source(target)
    assert proof == c.genesis and head == c.head
    assert c.runtime.signing_genesis(target) == (
        c.genesis.signer.credential,
        c.genesis.signer.material_digest,
        c.genesis.signer.material_created_at,
    )
    password, request = c.runtime.password_genesis(c.location)
    assert password.version == str(c.genesis.recovery.reference.version_number)
    assert password.operation_id == c.genesis.operation_id
    assert request == c.genesis.recovery_input.request
    assert c.runtime.password_binding(c.location) == c.genesis.recovery.reference
    changed = c.location.model_copy(
        update={"secret_reference": c.location.secret_reference + "other"}
    )
    with pytest.raises(ValueError, match="GENESIS_CHANGED"):
        c.runtime.password_genesis(changed)
    with pytest.raises(ValueError, match="GENESIS_CHANGED"):
        c.runtime.password_binding(changed)


# Routine password work cannot use a rotating or expired API signer, even if OCI still accepts it.
@pytest.mark.parametrize("damage", [None, "rotating", "expired"])
def test_password_machine_client_selects_current_exact_usable_key(monkeypatch, damage):
    c = credential_runtime_case(monkeypatch)
    if damage == "rotating":
        c.head["state"] = "rotating"
    elif damage == "expired":
        c.runtime.clock = lambda: c.key.retire_at
    if damage is not None:
        with pytest.raises(ValueError):
            c.runtime.password_users(c.location.target, Mock())
        c.factory.assert_not_called()
        return
    users, recovery = c.runtime.password_users(c.location.target, Mock())
    assert users is c.original.writer and recovery == c.genesis.recovery.subject
    assert c.factory.call_args.args[1].api_key.endswith(c.key.version.fingerprint)
    assert c.factory.call_args.args[0] == c.genesis.signer.subject.scope


# A fully typed persisted attempt is needed before provider reads or writes may select a key.
def signing_context_case(monkeypatch):
    c = credential_runtime_case(monkeypatch)
    c.job = c.tables["otm_operation"][0]
    frozen_row = next(
        r for r in c.tables["audit_event"] if r["id"] == c.job["current_intent_event_id"]
    )
    c.frozen = IntentEventData.model_validate_json(__import__("json").dumps(frozen_row["data"]))
    c.job["state"] = "running"
    c.context = RequiredUserReadContext(
        workspace_id=c.worker.workspace,
        operation_id=c.job["id"],
        step_key="signing_key:" + str(c.head["id"]),
        attempt_id=uuid4(),
        intent_revision=1,
        execution_generation=1,
        connection_id=c.genesis.connection_id,
        connection_revision=1,
    )
    c.checkpoint = SigningRotationState(old=c.key, stage_dispatched=True)
    evidence = SigningKeyEvidence(
        operation_id=c.job["id"],
        credential_id=c.head["id"],
        tenancy_id=c.genesis.tenancy_id,
        phase="rotation",
        state="progress",
        safe_code="SIGNING_KEY_PROGRESS",
        checkpoint=c.checkpoint,
        checked_at=c.worker.clock(),
    )
    event = dict(
        id=uuid4(),
        workspace_id=c.worker.workspace,
        operation_id=c.job["id"],
        kind="signing_key_outcome",
        contract_version="signer-1",
        data=evidence.model_dump(mode="json"),
        data_hash=canonical_hash(evidence.model_dump(mode="json")),
        actor_subject="otm-worker:signing-key",
        actor_snapshot={"kind": "worker", "subject": "signing-key"},
    )
    c.tables["audit_event"].append(event)
    c.step = dict(
        workspace_id=c.worker.workspace,
        operation_id=c.job["id"],
        step_key=c.context.step_key,
        current_attempt_id=c.context.attempt_id,
        execution_generation=1,
        intent_revision=1,
        last_outcome=evidence.model_dump(mode="json"),
        evidence_event_id=event["id"],
    )
    c.tables["otm_operation_step"].append(c.step)
    c.values = (c.job, c.frozen, c.child, c.head)
    c.runtime.signing_worker.locked = Mock(return_value=c.values)
    c.runtime.signing_worker.current = Mock(return_value=True)
    return c


# Same payload hashes from another actor, attempt or connection cannot grant provider egress.
@pytest.mark.parametrize("damage", [None, "current", "attempt", "state", "hash", "actor"])
def test_signing_runtime_rechecks_worker_provenance_and_attempt(monkeypatch, damage):
    c = signing_context_case(monkeypatch)
    if damage == "current":
        c.runtime.signing_worker.current.return_value = False
    elif damage == "attempt":
        c.step["current_attempt_id"] = uuid4()
    elif damage == "state":
        c.job["state"] = "waiting"
    elif damage == "hash":
        c.tables["audit_event"][-1]["data_hash"] = "0" * 64
    elif damage == "actor":
        c.tables["audit_event"][-1]["actor_subject"] = "actor:synthetic"
    if damage:
        with pytest.raises(ValueError, match="AUTHORITY_CHANGED"):
            c.runtime.signing_context(c.connection, c.context)
    else:
        assert c.runtime.signing_context(c.connection, c.context)[1] == c.checkpoint
        assert c.runtime.authorize_signing(c.context, c.key.version, "stage") is True
        assert c.runtime.authorize_signing(c.context, c.key.version, "upload") is False
        assert c.runtime.authorize_signing(c.context, c.key.version, "retire") is False
        assert c.runtime.authorize_signing(c.context, c.key.version, "unrelated") is False
        material = c.runtime.signing.material(c.key.version)
        assert c.runtime.signing_clients(material, c.context)[0] is c.original.writer


# Password callbacks authenticate the same persisted machine attempt and frozen CURRENT value;
# mutation authority cannot be substituted by a stale caller or another subject.
@pytest.mark.parametrize(
    "damage", [None, "missing", "state", "target", "current", "attempt", "context"]
)
def test_password_runtime_fences_every_machine_callback(monkeypatch, damage):
    from types import SimpleNamespace as NS

    from test_recovery_password_oci import rotation_case

    c = credential_runtime_case(monkeypatch)
    r = rotation_case(install=True)
    values = (
        {"state": "running"},
        NS(intent=NS(location=r.location, expected_current="1")),
        Mock(),
        Mock(),
    )
    machine = Mock()
    c.runtime.password_worker = machine
    machine.locked.return_value = values
    machine.current.return_value = True
    machine.same_context.return_value = True
    machine.context.return_value = r.context
    if damage == "missing":
        machine.locked.return_value = None
    elif damage == "state":
        values[0]["state"] = "waiting"
    elif damage == "target":
        values[1].intent.location = c.location
    elif damage == "current":
        machine.current.return_value = False
    elif damage == "attempt":
        machine.same_context.return_value = False
    elif damage == "context":
        machine.context.return_value = r.context.model_copy(update={"attempt_id": uuid4()})
    if damage:
        with pytest.raises(ValueError, match="AUTHORITY_CHANGED"):
            c.runtime.authorize_password(r.context, r.location)
    else:
        assert c.runtime.password_context(c.connection, r.context, r.location) == values
        assert c.runtime.authorize_password(r.context, r.location) is True
        assert c.runtime.expected_password_current(r.context, r.location) == "1"


# Vault egress occurs only for the current dispatched claim; promotion needs the enriched exact
# installation receipt, rather than the presence of a mutable audit pointer.
@pytest.mark.parametrize(
    "action,qualified", [("stage", False), ("promote", False), ("promote", True), ("other", True)]
)
def test_password_custody_promotion_reauthenticates_installation(monkeypatch, action, qualified):
    from test_recovery_password_oci import rotation_case

    c = credential_runtime_case(monkeypatch)
    r = rotation_case(install=True)
    c.runtime.password_context = Mock()
    c.tables["otm_operation_step"].append(
        dict(
            workspace_id=c.worker.workspace,
            operation_id=r.context.operation_id,
            command_kind="recovery_password",
            state="running",
            effect_knowledge="unknown",
            inputs={
                "machine_context": r.context.model_dump(mode="json"),
                "candidate": r.version.model_dump(mode="json"),
            },
        )
    )
    proof = Mock(
        revision="installed" if qualified else None,
        password_set_at=r.clock() if qualified else None,
    )
    saved = Mock(return_value=proof)
    monkeypatch.setattr("otm.tenancies.password_receipts_oci.installation_event", saved)
    assert c.runtime.authorize_password_custody(r.location, r.context.operation_id, action) is (
        action == "stage" or action == "promote" and qualified
    )
    if action == "promote":
        saved.assert_called_once()
    else:
        saved.assert_not_called()


# Current journals authorize only their own phase; even a valid key cannot issue another mutation.
@pytest.mark.parametrize("phase", ["stage", "upload", "retire"])
def test_signing_egress_checks_exact_dispatched_phase(monkeypatch, phase):
    c = signing_context_case(monkeypatch)
    candidate = c.key.version.model_copy(
        update={"generation": 2, "created_operation_id": c.job["id"]}
    )
    checkpoint = SigningRotationState(
        old=c.key,
        phase=phase,
        candidate=candidate if phase != "stage" else None,
        stage_dispatched=phase == "stage",
        upload_dispatched=phase == "upload",
        retire_dispatched=phase == "retire",
        uploaded=c.key.model_copy(update={"version": candidate}) if phase == "retire" else None,
    )
    c.runtime.signing_context = Mock(return_value=(c.values, checkpoint))
    version = candidate if phase == "upload" else c.key.version
    assert c.runtime.authorize_signing(c.context, version, phase) is True
    other = c.key.version if phase == "upload" else candidate
    assert c.runtime.authorize_signing(c.context, other, phase) is False
