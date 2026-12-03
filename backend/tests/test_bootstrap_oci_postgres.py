"""Real PostgreSQL retains an uncertain Vault preparation across restart and concurrent delivery."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from sqlalchemy import select, text, update
from test_creation_dispatch_postgres import dispatch_case, factors, login_case, organization_case
from test_vault_writer_oci import writer_case

from otm.audit.contracts import AuditQuery
from otm.secrets.vault_writer_oci import SecretReference, VaultMutationUncertain
from otm.storage.audit_directory import SqlAuditDirectory
from otm.storage.tables import operation, operation_step, org_workspace
from otm.tenancies.bootstrap_oci import (
    STEP,
    BootstrapPreparationBlocked,
    OciBootstrapPreparation,
)

pytestmark = pytest.mark.postgres
__all__ = ["dispatch_case", "factors", "login_case", "organization_case"]


# Independent lock acquisition inside a provider double proves external I/O holds no workspace lock.
def assert_no_transaction(c):
    with c.engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout='250ms'"))
        connection.execute(
            select(org_workspace)
            .where(org_workspace.c.id == c.policy.workspace_id)
            .with_for_update()
        ).one()


# A new dispatcher instance reconciles the original marker/token/digest instead of sending again.
@pytest.mark.parametrize("held", [False, True])
def test_vault_write_survives_lost_readback_and_restart(dispatch_case, held):
    x, c = dispatch_case, dispatch_case.c
    writer = Mock()
    writer.scope = writer_case().scope
    created = {}

    # Emulate accepted Vault mutation followed by rate-limited readback, never a rejected write.
    def create(binding, value, request_key):
        assert_no_transaction(c)
        created["reference"] = SecretReference(
            binding=binding, secret_ocid=writer_case().secret.id, version_number=1
        )
        created["token"] = request_key
        raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN")

    # The provider still sees the persisted exact request token after the original worker is lost.
    def find(binding, request_key, digest):
        assert_no_transaction(c)
        assert binding == created["reference"].binding and request_key == created["token"]
        assert len(digest) == 64
        return created["reference"]

    writer.create.side_effect, writer.find.side_effect = create, find
    visible = False

    # Exhaust the bounded first read window, then permit a later worker to settle the same write.
    def delayed_find(*args):
        return find(*args) if visible else None

    writer.find.side_effect = delayed_find
    first = OciBootstrapPreparation(x.worker, writer)
    assert first.run(x.identifier) is None
    assert writer.find.call_count == 8
    visible = True
    if held:
        with c.engine.begin() as connection:
            connection.execute(
                update(operation)
                .where(operation.c.id == x.identifier)
                .values(state="needs_attention", revision=operation.c.revision + 1)
            )
    with c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == x.identifier))
            .mappings()
            .one()
        )
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier, operation_step.c.step_key == STEP
                )
            )
            .mappings()
            .one()
        )
    assert row["effect_knowledge"] == step["effect_knowledge"] == "unknown"
    assert step["attempt_number"] == 1
    assert "PRIVATE KEY" not in json.dumps(dict(step), default=str)
    restarted = OciBootstrapPreparation(x.worker, writer)
    assert restarted.run(x.identifier).safe_code == "OCI_BOOTSTRAP_VERIFIED"
    assert restarted.public(c.policy.workspace_id, x.identifier).startswith(
        "-----BEGIN PUBLIC KEY-----"
    )
    writer.create.assert_called_once()
    with c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == x.identifier))
            .mappings()
            .one()
        )
    assert row["state"] == "queued" and row["effect_knowledge"] == "known"
    entries = SqlAuditDirectory(c.engine).directory(
        c.policy.workspace_id, AuditQuery(category="operations")
    )
    # Claim, uncertain write, exhausted read diagnostics and verified recovery all remain audited.
    assert sum(e.actor_name == "OCI onboarding worker" for e in entries.items) == 4
    assert "material_digest" not in entries.model_dump_json()


# Two real claim transactions can generate candidates, but only one can mutate Vault.
def test_concurrent_bootstrap_dispatch_creates_once(dispatch_case):
    x, c = dispatch_case, dispatch_case.c
    writer = Mock()
    writer.scope = writer_case().scope
    writer.find.return_value = None

    # Exact returned metadata is tied to the one claimed operation's binding.
    def create(binding, value, token):
        assert_no_transaction(c)
        return SecretReference(
            binding=binding, secret_ocid=writer_case().secret.id, version_number=1
        )

    writer.create.side_effect = create
    preparer = OciBootstrapPreparation(x.worker, writer)

    # A superseded delivery is ignored by the outer worker, preserving the winner's projection.
    def deliver(identifier):
        try:
            return preparer.run(identifier)
        except BootstrapPreparationBlocked as failure:
            assert str(failure) == "BOOTSTRAP_ATTEMPT_CHANGED"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(deliver, [x.identifier, x.identifier]))
    assert any(result is not None for result in results)
    writer.create.assert_called_once()
    with c.engine.connect() as connection:
        steps = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier, operation_step.c.step_key == STEP
                )
            )
            .mappings()
            .all()
        )
    assert len(steps) == 1 and steps[0]["attempt_number"] == 1
    assert steps[0]["state"] == "verified"
    with c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == x.identifier))
            .mappings()
            .one()
        )
    assert row["state"] == "queued" and row["effect_knowledge"] == "known"


# Overlapping adjacent jobs serialize by phase and cannot project known over an unresolved effect.
def test_child_waits_for_custody_and_bootstrap_replay_cannot_mask_child(dispatch_case):
    from threading import Event
    from types import SimpleNamespace

    from otm.providers.creation_oci import ChildCreationBlocked

    x, c = dispatch_case, dispatch_case.c
    writer = Mock()
    writer.scope = writer_case().scope
    writer.find.return_value = None
    entered, release = Event(), Event()

    # Hold the fake network response open after the claim commits, allowing a real competing claim.
    def create(binding, value, token):
        assert_no_transaction(c)
        entered.set()
        assert release.wait(5)
        return SecretReference(
            binding=binding, secret_ocid=writer_case().secret.id, version_number=1
        )

    writer.create.side_effect = create
    preparer = OciBootstrapPreparation(x.worker, writer)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(preparer.run, x.identifier)
        try:
            assert entered.wait(5)
            with pytest.raises(ChildCreationBlocked, match="OCI_BOOTSTRAP_NOT_VERIFIED"):
                x.worker.claim(x.identifier)
            x.client.create_child_tenancy.assert_not_called()
        finally:
            release.set()
        assert future.result().safe_code == "OCI_BOOTSTRAP_VERIFIED"
    x.client.create_child_tenancy.return_value = SimpleNamespace(
        status=202, headers={"opc-work-request-id": "synthetic-request"}
    )
    x.worker.run(x.identifier)
    with c.engine.connect() as connection:
        before = dict(
            connection.execute(select(operation).where(operation.c.id == x.identifier))
            .mappings()
            .one()
        )
    assert before["effect_knowledge"] == "unknown" and before["state"] == "waiting"
    assert preparer.run(x.identifier).safe_code == "OCI_BOOTSTRAP_VERIFIED"
    with c.engine.connect() as connection:
        after = dict(
            connection.execute(select(operation).where(operation.c.id == x.identifier))
            .mappings()
            .one()
        )
    assert after == before
    writer.create.assert_called_once()
    x.client.create_child_tenancy.assert_called_once()


# New signer observations reuse immutable audit and actual row locking; no SDK runs under SQL locks.
def test_permanent_signer_observations_order_failures_and_render_public_audit(
    dispatch_case, monkeypatch
):
    from test_onboarding_signer_oci import signer_case

    from otm.operations.contracts import canonical_hash
    from otm.providers.onboarding_signer_oci import ChildSignerProof
    from otm.tenancies.setup_oci import ChildSetupBlocked, OciChildSetupSteps
    from otm.tenancies.signer_oci import OciAutomationSigner

    x, c = dispatch_case, dispatch_case.c
    signer = signer_case(monkeypatch, created_at=c.clock())
    selected = signer.candidate
    service = OciAutomationSigner(OciChildSetupSteps(x.worker))
    # Receipt authorization has its own tests; this case isolates PostgreSQL audit/CAS behavior.
    service.selection = Mock(return_value=(selected, "a" * 64))

    # Use a fresh independent connection to prove the external read owns no workspace transaction.
    def inspect(candidate):
        assert_no_transaction(c)
        return ChildSignerProof(
            candidate_hash=canonical_hash(candidate.model_dump(mode="json")), checked_at=c.clock()
        ), signer.writer

    assert service.run(x.identifier, inspect=inspect) is signer.writer
    with c.engine.begin() as connection:
        row = x.worker._locked(connection, x.identifier)
        assert service.require(connection, row).safe_code == "OCI_AUTOMATION_VERIFIED"
    entries = SqlAuditDirectory(c.engine).directory(
        c.policy.workspace_id, AuditQuery(category="operations")
    )
    assert any(e.actor_name == "OCI onboarding worker" for e in entries.items)
    from otm.storage.operation_directory import SqlOperationDirectory

    detail = SqlOperationDirectory(c.engine).detail(c.policy.workspace_id, x.identifier)
    assert any(e.safe_code == "OCI_AUTOMATION_VERIFIED" for e in detail.events)
    assert "candidate_hash" not in entries.model_dump_json()
    assert selected.request.contact.original_email not in entries.model_dump_json()
    with pytest.raises(ChildSetupBlocked, match="OCI_AUTOMATION_UNVERIFIED"):
        service.run(x.identifier, inspect=Mock(side_effect=TimeoutError("private provider detail")))
    detail = SqlOperationDirectory(c.engine).detail(c.policy.workspace_id, x.identifier)
    assert any(e.safe_code == "OCI_AUTOMATION_UNVERIFIED" for e in detail.events)
    assert "candidate_hash" not in detail.model_dump_json()
    with c.engine.begin() as connection:
        row = x.worker._locked(connection, x.identifier)
        assert row["state"] == "queued" and row["revision"] == 3
        with pytest.raises(ChildSetupBlocked, match="OCI_AUTOMATION_NOT_VERIFIED"):
            service.require(connection, row)


# Cancellation during a real out-of-transaction probe prevents both audit publication and reopening.
def test_permanent_signer_cannot_publish_after_concurrent_cancellation(dispatch_case, monkeypatch):
    from sqlalchemy import update
    from test_onboarding_signer_oci import signer_case

    from otm.operations.contracts import canonical_hash
    from otm.providers.onboarding_signer_oci import ChildSignerProof
    from otm.storage.tables import audit_event
    from otm.tenancies.setup_oci import ChildSetupBlocked, OciChildSetupSteps
    from otm.tenancies.signer_oci import OciAutomationSigner

    x, c = dispatch_case, dispatch_case.c
    service = OciAutomationSigner(OciChildSetupSteps(x.worker))
    signer = signer_case(monkeypatch, created_at=c.clock())
    service.selection = Mock(return_value=(signer.candidate, "a" * 64))

    # A second transaction wins the existing operation lock before the successful probe returns.
    def inspect(candidate):
        with c.engine.begin() as connection:
            connection.execute(
                update(operation)
                .where(operation.c.id == x.identifier)
                .values(state="cancelled", revision=2)
            )
        return ChildSignerProof(
            candidate_hash=canonical_hash(candidate.model_dump(mode="json")), checked_at=c.clock()
        ), signer.writer

    with pytest.raises(ChildSetupBlocked, match="OCI_SIGNER_ATTEMPT_CHANGED"):
        service.run(x.identifier, inspect=inspect)
    with c.engine.connect() as connection:
        assert (
            connection.scalar(select(operation.c.state).where(operation.c.id == x.identifier))
            == "cancelled"
        )
        assert not connection.execute(
            select(audit_event.c.id).where(
                audit_event.c.operation_id == x.identifier,
                audit_event.c.contract_version == "oci-signer-1",
            )
        ).all()


# Real storage preserves a password-change acknowledgement across restart; SDK calls hold no locks.
def test_recovery_installation_postgres_acknowledgement_survives_read_failure(dispatch_case):
    from uuid import uuid5

    from test_recovery_password_install_oci import install_case

    from otm.tenancies.identity_setup_oci import install_recovery_credential
    from otm.tenancies.setup_oci import OciChildSetupSteps
    from otm.tenancies.setup_oci_inputs import ChildUserInput

    x, c = dispatch_case, dispatch_case.c
    p = install_case()
    c.clock.return_value = p.clock()
    payload = p.inputs.model_dump(mode="json")
    payload["request"].update(workspace_id=c.policy.workspace_id, operation_id=str(x.identifier))
    payload["credential"]["binding"].update(
        workspace_id=c.policy.workspace_id,
        credential_id=str(uuid5(x.identifier, "recovery-credential")),
    )
    p.inputs = ChildUserInput.model_validate_json(json.dumps(payload))
    p.request = p.inputs.request
    p.user.external_id = p.request.marker
    p.subject = p.writer._binding(p.user, p.request)
    with c.engine.begin() as connection:
        connection.execute(
            update(operation).where(operation.c.id == x.identifier).values(wait_reason="oci_setup")
        )
    kernel = OciChildSetupSteps(x.worker)
    # Exact graph/approval authorization has independent tests; this isolates SQL durability.
    kernel.authorize = Mock(return_value=x.worker._intent)
    original = p.client.base_client.call_api.side_effect
    fail_read = True

    # A second SQL connection proves no operation/workspace lock is held over the SDK boundary.
    def call(path, method, **kwargs):
        assert_no_transaction(c)
        if method == "GET" and p.puts and fail_read:
            raise TimeoutError()
        return original(path, method, **kwargs)

    p.client.base_client.call_api.side_effect = call
    assert (
        install_recovery_credential(kernel, x.identifier, p.writer, p.inputs, p.subject, p.vault)
        is None
    )
    with c.engine.connect() as connection:
        stored = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier,
                    operation_step.c.step_key == "oci:set_recovery_password",
                )
            )
            .mappings()
            .one()
        )
        assert stored["last_outcome"]["safe_code"] == "OCI_SETUP_RECEIPTED"
        assert stored["effect_knowledge"] == "unknown"
    fail_read = False
    restarted = OciChildSetupSteps(x.worker)
    restarted.authorize = kernel.authorize
    assert (
        install_recovery_credential(
            restarted, x.identifier, p.writer, p.inputs, p.subject, p.vault
        ).revision
        == "installed-version"
    )
    assert len(p.puts) == 1
    entries = SqlAuditDirectory(c.engine).directory(
        c.policy.workspace_id, AuditQuery(category="operations")
    )
    assert p.password.get_secret_value() not in entries.model_dump_json()


# A real retry transaction queues a verified prefix, so a fresh signer can claim the next phase.
def test_verified_prefix_retry_can_advance_to_recovery_custody(dispatch_case, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace as NS
    from uuid import uuid4

    from sqlalchemy import update
    from test_onboarding_access_oci import access_case
    from test_onboarding_signer_oci import signer_case

    from otm.operations.contracts import ActorIdentity, canonical_hash
    from otm.providers.onboarding_signer_oci import ChildSignerProof
    from otm.storage.tables import audit_event
    from otm.tenancies.identity_setup_oci import grant_child_access
    from otm.tenancies.onboarding_contracts import OnboardingCommand
    from otm.tenancies.onboarding_oci import OciOnboarding
    from otm.tenancies.setup_oci import ChildSetupBlocked, OciChildSetupSteps
    from otm.tenancies.setup_oci_inputs import ChildUserInput
    from otm.tenancies.signer_oci import OciAutomationSigner

    x, c = dispatch_case, dispatch_case.c
    a = access_case()
    with c.engine.begin() as connection:
        connection.execute(
            update(operation).where(operation.c.id == x.identifier).values(wait_reason="oci_setup")
        )
    steps = OciChildSetupSteps(x.worker)
    # Receipt/approval target checks have separate tests; retain real SQL claims and evidence here.
    steps.authorize = Mock()
    frozen = ChildUserInput(request=a.request)
    assert (
        grant_child_access(
            steps, x.identifier, a.writer, frozen, a.binding, a.targets, "key", public_key=a.pem
        )
        is not None
    )
    selected = signer_case(monkeypatch, created_at=c.clock())
    signer = OciAutomationSigner(steps)
    signer.selection = Mock(return_value=(selected.candidate, "a" * 64))
    with pytest.raises(ChildSetupBlocked):
        signer.run(x.identifier, inspect=Mock(side_effect=TimeoutError()))
    with c.engine.begin() as connection:
        connection.execute(
            update(operation)
            .where(operation.c.id == x.identifier)
            .values(state="needs_attention", wait_reason="oci_setup")
        )
        row = x.worker._locked(connection, x.identifier)
        actor = ActorIdentity.model_validate(row["initiating_actor_snapshot"])
        revision = row["revision"]

    # Session/CSRF has separate coverage; this case isolates the command's SQL state boundary.
    @contextmanager
    def write(principal):
        with c.engine.begin() as connection:
            yield connection, c.policy.workspace_id, c.clock()

    store = NS(engine=c.engine, _write=write, _workspace=Mock())
    queue = Mock()
    control = OciOnboarding(store, x.worker, Mock(), queue, Mock())
    control.view = Mock(return_value=NS(available_actions=("retry_oci",)))
    control.act(
        NS(actor=actor),
        x.identifier,
        OnboardingCommand(client_request_key=uuid4(), revision=revision, action="retry_oci"),
    )
    with c.engine.begin() as connection:
        row = x.worker._locked(connection, x.identifier)
        assert row["state"] == "queued" and row["effect_knowledge"] == "known"
    assert (
        signer.run(
            x.identifier,
            inspect=lambda candidate: (
                ChildSignerProof(
                    candidate_hash=canonical_hash(candidate.model_dump(mode="json")),
                    checked_at=c.clock(),
                ),
                selected.writer,
            ),
        )
        is selected.writer
    )
    vault = Mock(scope=writer_case().scope)
    vault.create.side_effect = lambda binding, value, token: SecretReference(
        binding=binding, secret_ocid=writer_case().secret.id, version_number=1
    )
    preparation = OciBootstrapPreparation(x.worker, vault, purpose="recovery-password")
    with c.engine.begin() as connection:
        frozen_intent = x.worker._intent(
            connection, x.worker._locked(connection, x.identifier), writing=False
        )
    preparation._authorize = Mock(return_value=frozen_intent)
    assert preparation.run(x.identifier).safe_code == "OCI_BOOTSTRAP_VERIFIED"
    with c.engine.connect() as connection:
        assert (
            connection.scalar(
                select(operation_step.c.state).where(
                    operation_step.c.operation_id == x.identifier,
                    operation_step.c.step_key == "oci:prepare_recovery",
                )
            )
            == "verified"
        )
        assert (
            connection.scalar(
                select(audit_event.c.id).where(
                    audit_event.c.operation_id == x.identifier,
                    audit_event.c.contract_version == "oci-signer-1",
                    audit_event.c.data["safe_code"].astext == "OCI_AUTOMATION_VERIFIED",
                )
            )
            is not None
        )
    vault.create.assert_called_once()


# Readable allocations persist, while a pre-upgrade opaque event replays without rewriting evidence.
@pytest.mark.parametrize("legacy", [False, True, "readable"])
def test_secret_name_binding_persists_and_replays_across_restart(dispatch_case, legacy):
    from contextlib import nullcontext
    from unittest.mock import patch

    from otm.secrets.vault_writer_oci import SecretBinding

    x, c = dispatch_case, dispatch_case.c
    writer = Mock(scope=writer_case().scope)
    writer.create.side_effect = lambda binding, value, token: SecretReference(
        binding=binding, secret_ocid=writer_case().secret.id, version_number=1
    )
    preparation = OciBootstrapPreparation(x.worker, writer)

    # Strip only descriptive fields absent in each historical format; all SQL guards stay real.
    def historical_binding(**values):
        return SecretBinding(
            **{
                key: value
                for key, value in values.items()
                if key
                not in ({"name_version", "tenancy_name"} if legacy is True else {"name_version"})
            }
        )

    with (
        patch("otm.tenancies.bootstrap_oci.SecretBinding", side_effect=historical_binding)
        if legacy
        else nullcontext()
    ):
        first = preparation.run(x.identifier)
    with c.engine.connect() as connection:
        before = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier, operation_step.c.step_key == STEP
                )
            )
            .mappings()
            .one()
        )
    expected_name = None if legacy is True else "otmsynthetic"
    assert first.preparation.binding.tenancy_name == expected_name
    assert ("tenancy_name" in before["inputs"]["binding"]) is (legacy is not True)
    writer.create.reset_mock()
    restarted = OciBootstrapPreparation(x.worker, writer)
    assert restarted.run(x.identifier) == first
    with c.engine.connect() as connection:
        after = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.operation_id == x.identifier, operation_step.c.step_key == STEP
                )
            )
            .mappings()
            .one()
        )
    assert after["inputs"] == before["inputs"] and after["last_outcome"] == before["last_outcome"]
    assert after["evidence_event_id"] == before["evidence_event_id"]
    writer.create.assert_not_called()


# A real held custody mismatch stops native polling and retains the one immutable dispatch.
def test_bootstrap_binding_mismatch_holds_without_requeue(dispatch_case):
    from otm.tenancies.creation_worker_oci import OciCreationWorker

    x, c = dispatch_case, dispatch_case.c
    writer = Mock()
    writer.scope = writer_case().scope
    writer.create.side_effect = VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN")
    writer.find.side_effect = ValueError("VAULT_SECRET_BINDING_CHANGED")
    preparer = OciBootstrapPreparation(x.worker, writer)
    assert preparer.run(x.identifier) is None
    with c.engine.connect() as connection:
        row = (
            connection.execute(select(operation).where(operation.c.id == x.identifier))
            .mappings()
            .one()
        )
        step = (
            connection.execute(
                select(operation_step).where(operation_step.c.operation_id == x.identifier)
            )
            .mappings()
            .one()
        )
    assert row["state"] == "needs_attention" and row["wait_reason"] == "oci_bootstrap"
    assert row["effect_knowledge"] == step["effect_knowledge"] == "unknown"
    assert step["last_outcome"]["read_failure"] == "binding_mismatch"
    queue = Mock()
    OciCreationWorker(x.worker, preparer, writer, Mock(), queue, Mock(), Mock()).again(x.identifier)
    queue.enqueue.assert_not_called()
    writer.create.assert_called_once()
    writer.find.assert_called_once()
