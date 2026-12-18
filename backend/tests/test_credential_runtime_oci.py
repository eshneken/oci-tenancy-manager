"""OCI credential composition preserves exact source, version, worker attempt and egress fences."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest
from test_local_oci_creation import composition_case
from test_management_registration_oci import registration_case

from otm.operations.contracts import IntentEventData, canonical_hash
from otm.providers.recovery_password import PasswordLocation
from otm.providers.required_user_contracts import RequiredUserReadContext
from otm.recovery_console import RecoveryConsoleSettings
from otm.tenancies import presence_source
from otm.tenancies.credential_runtime_oci import OciCredentialRuntime
from otm.tenancies.management_registration_oci import management_target, register_child_management
from otm.tenancies.presence_source import oci_presence_details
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


# A fresh rotation read checks both the enclosing attempt and its exact signer on every retry.
def test_password_machine_client_preserves_guard_until_directory_egress(monkeypatch):
    c = credential_runtime_case(monkeypatch)
    guard = Mock()
    c.runtime.password_users(c.location.target, Mock(), read_guard=guard)
    options = c.factory.call_args.kwargs
    assert options["stable_scope"] is True
    options["read_guard"]()
    guard.assert_called_once()
    c.head["state"] = "rotating"
    with pytest.raises(ValueError, match="OCI_RECOVERY_SIGNER_CHANGED"):
        options["read_guard"]()


# Bind both account reads to one original connection and one selected signing generation.
@pytest.mark.parametrize("damage", [None, "wrong_connection", "rotating", "changed_after_pin"])
def test_presence_read_signer_is_shared_and_rechecked(monkeypatch, damage):
    c = credential_runtime_case(monkeypatch)
    snapshot = Mock(subjects=(c.target, c.location.target))
    context = Mock(connection_id=c.genesis.connection_id)
    guard = Mock()
    if damage == "wrong_connection":
        context.connection_id = uuid4()
    if damage == "rotating":
        c.head["state"] = "rotating"
    if damage in {"wrong_connection", "rotating"}:
        with pytest.raises(ValueError, match="PRESENCE_SIGNER_CHANGED"):
            c.runtime.presence_inspection(snapshot, c.genesis, context, guard)
        c.factory.assert_not_called()
        return

    inspection = c.runtime.presence_inspection(snapshot, c.genesis, context, guard)
    assert inspection.subjects == snapshot.subjects
    assert c.factory.call_args.kwargs["read_guard"] is inspection.guard
    c.factory.assert_called_once()
    if damage == "changed_after_pin":
        c.head["state"] = "rotating"
        with pytest.raises(ValueError, match="PRESENCE_SIGNER_CHANGED"):
            inspection.guard()
    else:
        inspection.guard()
    assert guard.call_count == (damage is None)


# The detailed refresh uses only verified step evidence already bound to this child's genesis.
def test_presence_details_pin_setup_sources(monkeypatch):
    c = credential_runtime_case(monkeypatch)
    good = Mock(safe_code="OCI_SETUP_VERIFIED", receipt=c.genesis.signer.role)
    good.plan.scope = c.genesis.signer.subject.scope
    bad = Mock(safe_code="OCI_SETUP_UNCERTAIN")
    query = Mock()
    query.execute.return_value.mappings.return_value = [
        {"step_key": "oci:access:recovery:group"},
        {"step_key": "oci:access:recovery:role"},
        {"step_key": "oci:console:policy"},
    ]
    steps = Mock(workspace=c.steps.workspace)
    steps.evidence.side_effect = [bad, good, good]
    assignments, console = oci_presence_details(query, steps, c.genesis)
    assert ("recovery", "group") not in assignments
    assert assignments[("recovery", "role")] == c.genesis.signer.role
    assert console == good
    assert c.genesis.operation_id in query.execute.call_args.args[0].compile().params.values()


# Repairs share one verified automation connection, and only its bound Console evidence may run.
@pytest.mark.parametrize("damage", [None, "wrong_receipt"])
def test_recovery_network_uses_bound_automation_role(monkeypatch, damage):
    c = credential_runtime_case(monkeypatch)
    desired = RecoveryConsoleSettings(allowed_cidrs=["192.0.2.0/24"])
    c.loader.return_value = c.loader.return_value.model_copy(update={"recovery_console": desired})
    command = SimpleNamespace(
        target=c.location.target,
        context=SimpleNamespace(connection_id=c.genesis.connection_id),
        desired=desired,
    )
    evidence = SimpleNamespace(
        operation_id=uuid4() if damage else c.genesis.operation_id,
        safe_code="OCI_SETUP_VERIFIED",
        plan=SimpleNamespace(
            inputs=SimpleNamespace(
                recovery=c.genesis.recovery.subject,
                policy_fingerprint=desired.fingerprint,
                ownerless=None,
            )
        ),
    )
    read_role = Mock()
    monkeypatch.setattr(
        "otm.providers.onboarding_access_oci.ChildAccessWriter._read_direct_assignment", read_role
    )
    guard = Mock()
    if damage:
        with pytest.raises(ValueError, match="NETWORK_AUTHORITY_UNVERIFIED"):
            c.runtime.recovery_network(command, evidence, c.worker.clock, guard=guard)
        read_role.assert_not_called()
        return
    facade = c.runtime.recovery_network(command, evidence, c.worker.clock, guard=guard)
    read_role.assert_called_once_with(c.genesis.signer.role)
    first = facade.provider.writer_factory()
    second = facade.provider.writer_factory()
    assert first is not second and first.client is second.client
    assert first.recovery == c.genesis.recovery.subject
    assert first.desired == desired
    assert first.administrator_targets == c.genesis.signer.role.targets
    guard.reset_mock()
    first.read_guard()
    guard.assert_called_once()


# A missing console receipt or receipt for another recovery user never enables repair.
@pytest.mark.parametrize("receipt", [None, "foreign", "exact"])
def test_recovery_network_source_requires_exact_console_receipt(monkeypatch, receipt):
    c = credential_runtime_case(monkeypatch)
    source = Mock(return_value=c.genesis)
    monkeypatch.setattr(presence_source, "load_oci_presence_source", source)
    console = (
        None
        if receipt is None
        else SimpleNamespace(
            plan=SimpleNamespace(
                inputs=SimpleNamespace(
                    recovery=c.genesis.recovery.subject if receipt == "exact" else object()
                )
            )
        )
    )
    details = Mock(return_value=({}, console))
    monkeypatch.setattr(presence_source, "oci_presence_details", details)
    contract = Mock()
    monkeypatch.setattr(presence_source, "OciNetworkSource", contract)
    snapshot = SimpleNamespace(subjects=(None, SimpleNamespace(binding_generation=1)))
    if receipt == "exact":
        assert (
            presence_source.load_oci_network_source(c.connection, c.steps, snapshot)
            is contract.return_value
        )
        contract.assert_called_once_with(recovery_console=console)
    else:
        with pytest.raises(ValueError, match="NETWORK_SOURCE_INVALID"):
            presence_source.load_oci_network_source(c.connection, c.steps, snapshot)
        contract.assert_not_called()
    source.assert_called_once_with(c.connection, snapshot)
    details.assert_called_once_with(c.connection, c.steps, c.genesis)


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
@pytest.mark.parametrize(
    "damage", [None, "current", "attempt", "state", "hash", "actor", "revision"]
)
def test_signing_runtime_rechecks_worker_provenance_and_attempt(monkeypatch, damage):
    c = signing_context_case(monkeypatch)
    if damage == "current":
        c.runtime.signing_worker.current.return_value = False
    elif damage == "attempt":
        c.step["current_attempt_id"] = uuid4()
    elif damage == "revision":
        c.job["current_intent_revision"] = 2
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


# Pending 401 treatment is available only for the exact uploaded candidate in verification phases.
@pytest.mark.parametrize("ready", [False, True])
def test_candidate_auth_pending_requires_verified_upload(monkeypatch, ready):
    c = signing_context_case(monkeypatch)
    candidate = c.key.version.model_copy(
        update={"generation": 2, "created_operation_id": c.job["id"]}
    )
    checkpoint = SigningRotationState(
        old=c.key,
        phase="verify" if ready else "upload",
        candidate=candidate,
        uploaded=c.key.model_copy(update={"version": candidate}) if ready else None,
    )
    c.runtime.signing_context = Mock(return_value=(c.values, checkpoint))
    c.runtime.authorize_signing_read = Mock()
    c.runtime.source = Mock(return_value=(c.genesis, c.head))
    c.runtime.clients = Mock(return_value=c.original.writer)
    material = Mock(version=candidate)
    if ready:
        assert (
            c.runtime.signing_clients(material, c.context, candidate_auth_pending=True)[0]
            is c.original.writer
        )
        assert c.runtime.clients.call_args.kwargs["candidate_auth_pending"] is True
    else:
        with pytest.raises(ValueError, match="CANDIDATE_CHANGED"):
            c.runtime.signing_clients(material, c.context, candidate_auth_pending=True)
        c.runtime.clients.assert_not_called()


# Vault pointer mutation requires the exact activation attempt, uploaded candidate and live old key.
@pytest.mark.parametrize("damage", [None, "phase", "dispatch", "candidate", "expired"])
def test_signing_current_promotion_egress_authority(monkeypatch, damage):
    c = signing_context_case(monkeypatch)
    candidate = c.key.version.model_copy(
        update={"generation": 2, "created_operation_id": c.job["id"]}
    )
    checkpoint = SigningRotationState(
        old=c.key,
        phase="verify" if damage == "phase" else "activate",
        candidate=candidate,
        uploaded=c.key.model_copy(update={"version": candidate}),
        promote_dispatched=damage != "dispatch",
    )
    c.runtime.signing_context = Mock(return_value=(c.values, checkpoint))
    if damage == "expired":
        c.runtime.clock = lambda: c.key.retire_at
    version = c.key.version if damage == "candidate" else candidate
    assert c.runtime.authorize_signing(c.context, version, "promote") is (damage is None)


# Retirement constructs fresh native-only clients at the frozen child's home region without GETs.
def test_native_retirement_clients_are_fresh_and_scoped(monkeypatch):
    import oci

    c = signing_context_case(monkeypatch)
    c.runtime.authorize_signing_read = Mock()
    c.runtime.source = Mock(return_value=(c.genesis, c.head))
    material = c.runtime.signing.material(c.key.version)
    factory = Mock(side_effect=[Mock(), Mock()])
    transport = Mock(side_effect=lambda client, *, retry_guard: client)
    monkeypatch.setattr("otm.tenancies.credential_runtime_oci.oci.identity.IdentityClient", factory)
    monkeypatch.setattr("otm.tenancies.credential_runtime_oci.configure_write_transport", transport)
    first, subject = c.runtime.signing_native_client(material, c.context)
    second, repeated = c.runtime.signing_native_client(material, c.context)
    assert first is not second
    assert subject == repeated == c.genesis.signer.group.subject
    left, right = factory.call_args_list
    assert left.args[0]["region"] == c.genesis.signer.child.requested_home_region
    assert left.kwargs["signer"] is not right.kwargs["signer"]
    assert left.kwargs["signer"].api_key == "/".join(
        (
            material.version.target.tenancy_ocid,
            material.version.target.provider_ocid,
            material.version.fingerprint,
        )
    )
    assert isinstance(left.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
    c.factory.assert_not_called()
    transport.call_args.kwargs["retry_guard"]()
    c.runtime.authorize_signing_read.assert_called_with(c.context, material.version)


# Eligible cleanup follows the old head's exact predecessor receipt and keeps the one-send fence.
@pytest.mark.parametrize(
    "mode",
    [
        "initial",
        "schedule",
        "replay",
        "pending",
        "exhausted",
        "rejected",
        "refused_checkpoint",
        "bad_digest",
        "wrong_receipt",
    ],
)
def test_cleanup_signing_version_uses_completed_predecessor(monkeypatch, mode):
    from unittest.mock import MagicMock

    from otm.providers.read_backoff_oci import SigningPropagationPending

    c = signing_context_case(monkeypatch)
    predecessor = c.key
    old = predecessor.model_copy(
        update={
            "version": predecessor.version.model_copy(
                update={
                    "generation": 2,
                    "secret_version": "4",
                    "created_operation_id": uuid4(),
                    "fingerprint": ":".join(["de"] * 16),
                }
            )
        }
    )
    current = old.version.model_copy(
        update={
            "generation": 3,
            "secret_version": "7",
            "created_operation_id": c.context.operation_id,
            "fingerprint": ":".join(["ad"] * 16),
        }
    )
    prior = SigningRotationState(
        old=predecessor,
        phase="complete",
        candidate=old.version,
        uploaded=old,
        retire_dispatched=True,
    )
    evidence = SigningKeyEvidence(
        operation_id=old.version.created_operation_id,
        credential_id=old.version.credential_id,
        tenancy_id=old.version.target.tenancy_id,
        phase="rotation",
        state="verified",
        safe_code="SIGNING_KEY_ROTATED",
        checkpoint=prior,
        current=predecessor if mode == "wrong_receipt" else old,
        checked_at=c.worker.clock(),
    )
    payload = evidence.model_dump(mode="json")
    state = SigningRotationState(
        old=predecessor if mode == "initial" else old,
        phase="complete",
        candidate=current,
        uploaded=old.model_copy(update={"version": current}),
        vault_cleanup_dispatched=mode == "replay",
        propagation_attempts=6 if mode == "exhausted" else 0,
    )
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    result = connection.execute.return_value.mappings.return_value
    result.one.return_value = {
        "data": payload,
        "data_hash": "0" * 64 if mode == "bad_digest" else canonical_hash(payload),
    }
    c.runtime.engine = engine
    c.runtime.authorize_signing_read = Mock()
    c.runtime.signing.reference = Mock(side_effect=lambda version: version.secret_version)
    c.runtime.vault = Mock()
    checkpoint = Mock(return_value=mode != "refused_checkpoint")

    # Simulate asynchronous Vault acceptance or rejection after the actual callback fence.
    def schedule(*_args, before_send, **_options):
        if before_send is not None:
            before_send()
        if mode in {"pending", "exhausted"}:
            raise SigningPropagationPending()
        if mode == "rejected":
            raise ValueError("binding changed")

    c.runtime.vault.schedule_retired_version.side_effect = schedule
    if mode == "pending":
        with pytest.raises(SigningPropagationPending):
            c.runtime.cleanup_signing_version(state, c.context, checkpoint)
        checkpoint.assert_called_once()
        assert checkpoint.call_args.args[0].vault_cleanup_dispatched
        return
    finished = c.runtime.cleanup_signing_version(state, c.context, checkpoint)
    assert finished.phase == "complete"
    if mode == "initial":
        assert finished.vault_cleanup_result is None
    elif mode in {"schedule", "replay"}:
        assert finished.vault_cleanup_result == "scheduled"
        assert finished.vault_cleanup_dispatched
        assert c.runtime.vault.schedule_retired_version.call_args.args == (
            predecessor.version.secret_version,
            "4",
            "7",
        )
        assert checkpoint.call_count == int(mode == "schedule")
    else:
        assert finished.vault_cleanup_result == "unverified"
    if mode in {"initial", "bad_digest", "wrong_receipt"}:
        c.runtime.vault.schedule_retired_version.assert_not_called()


# Current signer, assignment and positive child scope gate every native baseline read.
@pytest.mark.parametrize("damage", [None, "target", "rotation", "child", "writer"])
def test_runtime_observes_assigned_baseline_with_fresh_native_scope(monkeypatch, damage):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from test_onboarding_baseline_oci import baseline_case, binding

    c = credential_runtime_case(monkeypatch)
    b = baseline_case()
    c.runtime.source = Mock(return_value=(c.genesis, c.head))
    c.runtime.signing.material = Mock(return_value=Mock())
    c.runtime.client_identity = Mock(return_value=({"region": "us-phoenix-1"}, Mock()))
    target = c.target
    if damage == "target":
        target = target.model_copy(update={"user_name": "foreign"})
    elif damage == "rotation":
        c.head["state"] = "rotating"
    b.scope = b.scope.model_copy(update={"tenancy_ocid": c.target.tenancy_ocid})
    b.writer.scope = b.scope
    bindings = tuple(binding(b, key) for key in b.writer.keys())
    for key, response in b.objects.items():
        response.data.compartment_id = b.scope.tenancy_ocid
        response.data.freeform_tags = {"otm-binding": b.writer.marker(key)}
        response.data.targets = [b.scope.tenancy_ocid]
    b.identity.get_tenancy.return_value = SimpleNamespace(
        data=SimpleNamespace(
            id=c.target.tenancy_ocid if damage != "child" else "foreign",
        )
    )
    module = "otm.tenancies.credential_runtime_oci"
    monkeypatch.setattr(module + ".read_snapshot", lambda _: nullcontext(Mock()))
    monkeypatch.setattr(
        module + ".registered_baseline_receipts",
        Mock(return_value=(b.scope, b.writer.baseline, bindings)),
    )
    monkeypatch.setattr(module + ".oci.identity.IdentityClient", Mock(return_value=b.identity))
    monkeypatch.setattr(module + ".oci.limits.QuotasClient", Mock(return_value=b.quotas))
    monkeypatch.setattr(module + ".oci.budget.BudgetClient", Mock(return_value=b.budgets))
    guard = Mock()
    if damage == "writer":
        transport = Mock()
        monkeypatch.setattr(module + ".configure_write_transport", transport)
        c.runtime._configuration_signer = Mock(return_value=target)
        writer, inventory, current = c.runtime.configuration_writer(
            target, b.writer.baseline.id, guard
        )
        assert writer.baseline == b.writer.baseline and current is not guard
        assert inventory == {item.logical_key: item for item in bindings}
        assert [call.args[0] for call in transport.call_args_list] == [
            b.identity,
            b.quotas,
            b.budgets,
        ]
        b.identity.get_tenancy.assert_called_once()
        assert all(not getter.called for getter in b.getters.values())
    elif damage:
        with pytest.raises(ValueError, match="OCI_BASELINE_(SIGNER|CHILD)_CHANGED"):
            c.runtime.observe_assigned_baseline(target, b.writer.baseline.id, guard)
        assert all(not getter.called for getter in b.getters.values())
    else:
        assert c.runtime.observe_assigned_baseline(target, b.writer.baseline.id, guard) == (
            bindings,
            {key: True for key in b.writer.keys()},
        )
        c.runtime.signing.material.assert_called_once()
        b.identity.get_tenancy.assert_called_once()


# The configuration worker routes its exact sealed assignment to the permanent signer.
@pytest.mark.parametrize("foreign", [False, True])
def test_configuration_observations_binds_assignment_to_genesis(monkeypatch, foreign):
    from contextlib import nullcontext
    from types import SimpleNamespace

    c = credential_runtime_case(monkeypatch)
    connection = Mock()
    connection.execute.return_value.mappings.return_value.one.return_value = c.head
    monkeypatch.setattr(
        "otm.tenancies.credential_runtime_oci.read_snapshot",
        lambda _: nullcontext(connection),
    )
    monkeypatch.setattr(
        "otm.tenancies.credential_runtime_oci.read_management_genesis",
        Mock(return_value=c.genesis),
    )
    c.runtime.observe_assigned_baseline = Mock(return_value=((), {}))
    assignment = SimpleNamespace(
        tenancy_id=c.target.tenancy_id,
        tenancy_ocid=c.target.tenancy_ocid if not foreign else "ocid1.tenancy.oc1..foreign",
        parent_tenancy_ocid=c.target.parent_tenancy_ocid,
        organization_id=c.target.organization_id,
        baseline_id=uuid4(),
    )
    guard = Mock()
    if foreign:
        with pytest.raises(ValueError, match="OCI_BASELINE_ASSIGNMENT_CHANGED"):
            c.runtime.configuration_observations(assignment, guard)
        c.runtime.observe_assigned_baseline.assert_not_called()
    else:
        assert c.runtime.configuration_observations(assignment, guard) == ((), {})
        c.runtime.observe_assigned_baseline.assert_called_once_with(
            c.target, assignment.baseline_id, guard, assignment=assignment
        )


# A live picker uses native IAM while the worker shares the same current version with its domain.
@pytest.mark.parametrize(
    "domain, damage",
    [
        (True, None),
        (False, None),
        (True, "region"),
        (False, "rotating"),
    ],
)
def test_shared_member_runtime_uses_bound_current_signer(monkeypatch, domain, damage):
    from types import SimpleNamespace as NS

    c = credential_runtime_case(monkeypatch)
    assignment = NS(
        tenancy_id=c.target.tenancy_id,
        tenancy_ocid=c.target.tenancy_ocid,
        parent_tenancy_ocid=c.target.parent_tenancy_ocid,
        organization_id=c.target.organization_id,
        home_region=c.genesis.signer.child.requested_home_region,
    )
    c.runtime._configuration_signer = Mock(return_value=c.target)
    c.runtime.signing.material = Mock(return_value=Mock())
    c.runtime.client_identity = Mock(return_value=({"region": assignment.home_region}, Mock()))
    c.runtime.clients = Mock(return_value=NS(identity=Mock()))
    native = Mock()
    monkeypatch.setattr("otm.tenancies.credential_runtime_oci.oci.identity.IdentityClient", native)
    guard = Mock()
    if damage == "region":
        assignment.home_region = "us-phoenix-1"
        with pytest.raises(ValueError, match="REGION_CHANGED"):
            c.runtime.shared_member_clients(assignment, guard, domain=domain)
        c.runtime.signing.material.assert_not_called()
        return
    identity, users, current = c.runtime.shared_member_clients(assignment, guard, domain=domain)
    assert identity is (c.runtime.clients.return_value.identity if domain else native.return_value)
    assert bool(users) is domain
    assert c.runtime.signing.material.call_args.args == (c.key.version,)
    if damage == "rotating":
        c.head["state"] = "rotating"
        with pytest.raises(ValueError, match="SIGNER_CHANGED"):
            current()
    else:
        current()


# Termination uses the bound child principal and home region to construct its write-only client.
@pytest.mark.parametrize("damage", [None, "parent", "foreign", "signer", "config", "region"])
def test_termination_runtime_builds_client_for_exact_child(monkeypatch, damage):
    c = credential_runtime_case(monkeypatch)
    assignment = SimpleNamespace(
        tenancy_id=c.target.tenancy_id,
        tenancy_ocid=c.target.tenancy_ocid,
        parent_tenancy_ocid=c.target.parent_tenancy_ocid,
        organization_id=c.target.organization_id,
        home_region=c.genesis.signer.child.requested_home_region,
    )
    material, selector = Mock(), Mock()
    config = {"region": assignment.home_region, "tenancy": assignment.tenancy_ocid}
    c.runtime._configuration_signer = Mock(return_value=c.target)
    c.runtime.signing.material = Mock(return_value=material)
    c.runtime.client_identity = Mock(return_value=(config, selector))
    construct, harden = Mock(), Mock()
    base = "otm.tenancies.credential_runtime_oci."
    monkeypatch.setattr(base + "oci.tenant_manager_control_plane.OrganizationClient", construct)
    monkeypatch.setattr(base + "configure_write_transport", harden)
    guard = Mock()
    selector.api_key = assignment.tenancy_ocid + "/user/fingerprint"
    if damage == "parent":
        assignment.tenancy_ocid = assignment.parent_tenancy_ocid
    if damage == "foreign":
        assignment.parent_tenancy_ocid = "ocid1.tenancy.oc1..foreign"
    if damage == "signer":
        selector.api_key = assignment.parent_tenancy_ocid + "/user/fingerprint"
    if damage == "config":
        config["tenancy"] = assignment.parent_tenancy_ocid
    if damage == "region":
        config["region"] = "other"
    if damage:
        early = damage in ("parent", "foreign")
        with pytest.raises(ValueError, match="PARENT_FORBIDDEN" if early else "SIGNER_MISMATCH"):
            c.runtime.termination_client(assignment, guard)
        construct.assert_not_called()
        if early:
            c.runtime.signing.material.assert_not_called()
        return
    client, current = c.runtime.termination_client(assignment, guard)
    assert client is harden.return_value
    c.runtime.client_identity.assert_called_once_with(material, c.genesis)
    assert construct.call_args.args == (config,)
    assert construct.call_args.kwargs["signer"] is selector
    assert isinstance(construct.call_args.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
    harden.assert_called_once_with(construct.return_value, retry_guard=current)
    c.head["state"] = "rotating"
    with pytest.raises(ValueError, match="SIGNER_CHANGED"):
        current()
