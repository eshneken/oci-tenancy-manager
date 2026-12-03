"""Bootstrap dispatch survives accepted writes and failed readback without rotating the key."""

import json
from datetime import UTC, datetime
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from oci.exceptions import ServiceError
from sqlalchemy.sql.dml import Insert, Update
from test_creation_dispatch import creation_case, result
from test_vault_writer_oci import writer_case

from otm.operations.contracts import canonical_hash
from otm.secrets.vault_writer_oci import SecretReference
from otm.tenancies.bootstrap_oci import (
    BootstrapMaterial,
    BootstrapPreparationBlocked,
    OciBootstrapPreparation,
    generate_bootstrap_material,
)
from otm.tenancies.bootstrap_oci_contracts import BootstrapPreparationEvidence


# Retain actual compiled SQL payloads while a tiny state double exposes transaction boundaries.
def bootstrap_case():
    c = creation_case()
    c.step, c.child_step, c.events, c.writes = None, None, {}, []
    c.other_steps = []
    authority = Mock()
    authority.engine, authority.workspace = c.engine, "synthetic"
    authority.clock.return_value = datetime(2026, 11, 30, tzinfo=UTC)
    authority._locked.return_value = c.row
    authority._intent.return_value = c.intent
    c.writer = Mock()
    c.writer.find.return_value = None
    c.writer.scope = writer_case().scope
    c.factory = Mock(side_effect=generate_bootstrap_material)
    c.preparer = OciBootstrapPreparation(authority, c.writer, key_factory=c.factory)
    c.authority = authority

    # Match immutable audit rows to their real typed payload and digest, without storing material.
    def audit(connection, row, evidence):
        identifier = uuid4()
        c.events[identifier] = {
            "data": evidence.model_dump(mode="json"),
            "data_hash": canonical_hash(evidence.model_dump(mode="json")),
            "actor_subject": "otm-worker:oci-onboarding",
            "actor_snapshot": {"kind": "worker", "subject": "oci-onboarding"},
        }
        return identifier

    authority._audit.side_effect = audit

    # Select doubles preserve the real SQL command boundaries and every persisted input for review.
    def execute(statement):
        values = statement.compile().params
        if isinstance(statement, Insert):
            c.writes.append(values)
            c.step = dict(values)
            return Mock()
        if isinstance(statement, Update):
            if statement.table.name == "otm_operation":
                c.row.update(
                    {k: v for k, v in values.items() if k not in {"workspace_id_1", "id_1"}}
                )
                return Mock()
            c.writes.append(values)
            c.step.update(
                {
                    k: v
                    for k, v in values.items()
                    if k
                    not in {
                        "workspace_id_1",
                        "operation_id_1",
                        "step_key_1",
                        "intent_revision_1",
                        "current_attempt_id_1",
                    }
                }
            )
            return Mock()
        table = statement.get_final_froms()[0].name
        if list(statement.selected_columns.keys()) == ["step_key", "effect_knowledge"]:
            return Mock(
                mappings=Mock(
                    return_value=Mock(
                        all=Mock(return_value=([c.step] if c.step else []) + c.other_steps)
                    )
                )
            )
        if table == "audit_event":
            return result(c.events[values["id_1"]])
        if table == "otm_operation":
            return result(c.row)
        return result(c.child_step if values.get("step_key_1") == "oci:create_child" else c.step)

    c.connection.execute.side_effect = execute

    # A genuine provider response has an exact binding and version; all network calls are replaced.
    def create(binding, value, token):
        assert not c.in_transaction
        return SecretReference(
            binding=binding, secret_ocid=writer_case().secret.id, version_number=1
        )

    c.writer.create.side_effect = create
    return c


# A successful run persists metadata only and never turns its public-key GET into a secret read.
def test_prepare_once_and_public_read_only():
    c = bootstrap_case()
    ready = c.preparer.run(c.identifier)
    assert ready.safe_code == "OCI_BOOTSTRAP_VERIFIED"
    c.writer.create.assert_called_once()
    assert all("PRIVATE KEY" not in json.dumps(values, default=str) for values in c.writes)
    assert ready.preparation.material_digest
    c.factory.reset_mock()
    assert c.preparer.run(c.identifier) == ready
    c.factory.assert_not_called()
    c.writer.find.assert_not_called()
    with patch("otm.storage.read_snapshot.read_snapshot", lambda _: c.engine.begin()):
        assert c.preparer.public("synthetic", c.identifier).startswith("-----BEGIN PUBLIC KEY-----")
    c.writer.material.assert_not_called()


# Accepted-but-unreadable custody remains pending across fresh dispatch calls, with no second write.
def test_uncertain_write_reconciles_exact_original_commitment():
    c = bootstrap_case()
    c.writer.create.side_effect = TimeoutError("synthetic provider detail")
    assert c.preparer.run(c.identifier) is None
    assert c.step["effect_knowledge"] == "unknown"
    payload = BootstrapPreparationEvidence.model_validate_json(json.dumps(c.step["last_outcome"]))
    c.writer.find.side_effect = [
        RuntimeError("429"),
        None,
        SecretReference(
            binding=payload.preparation.binding,
            secret_ocid=writer_case().secret.id,
            version_number=1,
        ),
    ]
    assert c.preparer.run(c.identifier) is None
    ready = c.preparer.run(c.identifier)
    assert ready.safe_code == "OCI_BOOTSTRAP_VERIFIED"
    assert c.step["effect_knowledge"] == "known"
    c.writer.create.assert_called_once()
    assert c.factory.call_count == 1
    c.writer.find.assert_called_with(
        payload.preparation.binding,
        payload.preparation.request_key,
        payload.preparation.material_digest,
    )


# Supersession during the wait stops private reads and cannot downgrade another worker's success.
def test_reconcile_stops_before_next_read_when_another_worker_settles(monkeypatch):
    c = bootstrap_case()
    c.writer.create.side_effect = TimeoutError()
    assert c.preparer.run(c.identifier) is None
    expected = c.preparer._evidence(c.connection, c.step)
    reference = SecretReference(
        binding=expected.preparation.binding,
        secret_ocid=writer_case().secret.id,
        version_number=1,
    )
    c.writer.find.reset_mock()

    # The competing delivery publishes only the original binding; no replacement secret is sent.
    def settled_during_wait(seconds):
        c.preparer.publish(expected, reference)

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", settled_during_wait)
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_ATTEMPT_CHANGED"):
        c.preparer.reconcile(c.identifier)
    assert c.writer.find.call_count == 1
    assert c.step["state"] == "verified" and c.row["state"] == "queued"
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_ATTEMPT_CHANGED"):
        c.preparer.publish(
            expected,
            None,
            projection_revision=expected.operation_revision,
            diagnostic={"read_failure": "object_pending"},
        )
    assert c.step["state"] == "verified" and c.row["state"] == "queued"
    c.writer.create.assert_called_once()


# A cancelled operation can retain a late receipt but never has its operation state reopened.
def test_late_bootstrap_receipt_preserves_cancellation():
    c = bootstrap_case()
    original = c.writer.create.side_effect

    # Change operation state between the external mutation and the database receipt transaction.
    def cancel(*args):
        c.row["state"] = "cancelled"
        return original(*args)

    c.writer.create.side_effect = cancel
    assert c.preparer.run(c.identifier).safe_code == "OCI_BOOTSTRAP_VERIFIED"
    assert c.row["state"] == "cancelled"


# Stale authority is rechecked after a claim and before any possible Vault create request.
def test_revocation_before_egress_sends_nothing():
    c = bootstrap_case()
    c.authority._intent.side_effect = [c.intent, c.intent, RuntimeError("revoked")]
    assert c.preparer.run(c.identifier).safe_code == "OCI_BOOTSTRAP_NOT_SENT"
    c.writer.create.assert_not_called()
    assert c.step["effect_knowledge"] == c.row["effect_knowledge"] == "none"
    assert c.row["state"] == "needs_attention"
    c.authority._intent.side_effect = None
    assert c.preparer.run(c.identifier).safe_code == "OCI_BOOTSTRAP_NOT_SENT"
    c.writer.find.assert_not_called()
    assert c.factory.call_count == 1


# The persisted public key and digest must come from one actual sufficiently strong RSA key.
def test_key_pair_and_scope_validation():
    c = bootstrap_case()
    a, b = generate_bootstrap_material(), generate_bootstrap_material()
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_KEY_PAIR_CHANGED"):
        c.preparer.claim(c.identifier, BootstrapMaterial(a.private_pem, b.public_pem))
    assert "PRIVATE KEY" not in repr(a)
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_WORKSPACE_CHANGED"):
        c.preparer.public("foreign", c.identifier)
    c.row["state"] = "cancelled"
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_OPERATION_NOT_ACTIVE"):
        c.preparer.claim(c.identifier, a)


# Tampering with immutable outcome or input scope blocks even read-only secret reconciliation.
@pytest.mark.parametrize("case", ["digest", "actor", "scope", "attempt", "inputs", "data"])
def test_reconciliation_rejects_tampered_evidence(case):
    c = bootstrap_case()
    c.writer.create.side_effect = TimeoutError()
    c.preparer.run(c.identifier)
    c.writer.find.reset_mock()
    event = c.events[c.step["evidence_event_id"]]
    if case == "digest":
        event["data_hash"] = "wrong"
    elif case == "actor":
        event["actor_subject"] = "foreign"
    elif case == "scope":
        c.writer.scope = c.writer.scope.model_copy(update={"key_ocid": "ocid1.key.oc1..other"})
    elif case == "attempt":
        c.step["current_attempt_id"] = UUID(int=55)
    elif case == "inputs":
        c.step["inputs"] = {}
    else:
        c.step["last_outcome"] = {}
    with pytest.raises(BootstrapPreparationBlocked):
        c.preparer.reconcile(c.identifier)
    c.writer.find.assert_not_called()


# The write claim remains unique across intent revisions and public evidence stays hidden pending.
def test_duplicate_claim_and_pending_public_metadata():
    c = bootstrap_case()
    material = generate_bootstrap_material()
    claim = c.preparer.claim(c.identifier, material)
    c.row["current_intent_revision"] = 2
    assert c.preparer.claim(c.identifier, generate_bootstrap_material()) is None
    with pytest.raises(BootstrapPreparationBlocked):
        c.preparer.before_send(claim)
    with patch("otm.storage.read_snapshot.read_snapshot", lambda _: c.engine.begin()):
        assert c.preparer.public("synthetic", c.identifier) is None
    c.writer.create.assert_not_called()


# Forged request identity, workspace or custody role is rejected before a claim can be persisted.
@pytest.mark.parametrize(
    "field,value",
    [
        ("operation_id", UUID(int=99)),
        ("request_key", UUID(int=99)),
        ("credential_id", UUID(int=99)),
        ("workspace_id", "foreign"),
        ("purpose", "automation-key"),
    ],
)
def test_bootstrap_intent_rejects_retargeting(field, value):
    from otm.tenancies.bootstrap_oci_contracts import BootstrapPreparation

    c = bootstrap_case()
    prepared = c.preparer._preparation(c.identifier, generate_bootstrap_material())
    values = prepared.model_dump()
    if field in {"credential_id", "workspace_id", "purpose"}:
        values["binding"][field] = value
    else:
        values[field] = value
    with pytest.raises(ValueError, match="BOOTSTRAP_CUSTODY_BINDING_CHANGED"):
        BootstrapPreparation.model_validate(values)


# A proof cannot claim completion without an exact same-binding version or invent another protocol.
def test_bootstrap_evidence_is_closed_and_reference_bound():
    c = bootstrap_case()
    expected = c.preparer.claim(c.identifier, generate_bootstrap_material())
    data = expected.model_dump()
    for changes in (
        {"safe_code": "OCI_BOOTSTRAP_VERIFIED"},
        {"contract_version": "foreign"},
        {"safe_code": "foreign"},
    ):
        with pytest.raises(ValueError):
            BootstrapPreparationEvidence.model_validate({**data, **changes})
    wrong = SecretReference(
        binding=expected.preparation.binding.model_copy(update={"workspace_id": "foreign"}),
        secret_ocid=writer_case().secret.id,
        version_number=1,
    )
    with pytest.raises(ValueError, match="BOOTSTRAP_REFERENCE_CHANGED"):
        c.preparer.publish(expected, wrong)


# Pending or absent metadata cannot produce a public handoff key or trigger private generation.
def test_absent_and_pending_reads_have_no_effects():
    c = bootstrap_case()
    assert c.preparer.reconcile(c.identifier) is None
    with patch("otm.storage.read_snapshot.read_snapshot", lambda _: c.engine.begin()):
        assert c.preparer.public("synthetic", c.identifier) is None
    c.factory.assert_not_called()
    c.writer.create.assert_not_called()


# A concurrent dispatch that wins the claim forces the losing worker onto read-only observation.
def test_lost_claim_and_missing_or_changed_step_are_fenced():
    c = bootstrap_case()
    with (
        patch.object(c.preparer, "claim", return_value=None),
        patch.object(c.preparer, "reconcile", return_value=None) as read,
    ):
        assert c.preparer.run(c.identifier) is None
    read.assert_called_once()
    c.writer.create.assert_not_called()
    expected = c.preparer.claim(c.identifier, generate_bootstrap_material())
    c.step["state"] = "needs_attention"
    with pytest.raises(BootstrapPreparationBlocked):
        c.preparer.before_send(expected)
    c.step["current_attempt_id"] = UUID(int=99)
    with pytest.raises(BootstrapPreparationBlocked):
        c.preparer.publish(expected, None)
    c.step = None
    with pytest.raises(BootstrapPreparationBlocked):
        c.preparer.publish(expected, None)


# Child attempts permanently fence earlier bootstrap claims, even if intent revisions change.
def test_bootstrap_cannot_overwrite_child_attempt():
    c = bootstrap_case()
    c.child_step = {"state": "needs_attention", "effect_knowledge": "unknown"}
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_PHASE_ALREADY_PASSED"):
        c.preparer.run(c.identifier)
    c.writer.create.assert_not_called()
    assert c.step is None and c.row["revision"] == 1


# No-send evidence cannot later be converted to a verified secret or permit a second mutation.
def test_no_send_is_terminal_and_late_failure_preserves_cancel():
    c = bootstrap_case()
    expected = c.preparer.claim(c.identifier, generate_bootstrap_material())
    c.row.update(state="cancelled", revision=99)
    blocked = c.preparer.publish(expected, None, not_sent=True)
    assert blocked.safe_code == "OCI_BOOTSTRAP_NOT_SENT" and c.row["state"] == "cancelled"
    assert c.preparer.publish(expected, None) == blocked
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_REFERENCE_CHANGED"):
        c.preparer.publish(
            expected,
            SecretReference(
                binding=expected.preparation.binding,
                secret_ocid=writer_case().secret.id,
                version_number=1,
            ),
            not_sent=True,
        )


# Uncertain egress can never be relabeled no-send, and changed projection revisions are rejected.
def test_pending_write_cannot_be_reclassified_as_not_sent():
    c = bootstrap_case()
    expected = c.preparer.claim(c.identifier, generate_bootstrap_material())
    c.preparer.publish(expected, None)
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_ATTEMPT_CHANGED"):
        c.preparer.publish(expected, None, not_sent=True)
    with pytest.raises(BootstrapPreparationBlocked, match="BOOTSTRAP_ATTEMPT_CHANGED"):
        c.preparer.publish(expected.model_copy(update={"operation_revision": 99}), None)
    assert c.step["effect_knowledge"] == "unknown"


# Permanent credentials reuse claim-once custody but have distinct tokens and no password public
# key.
@pytest.mark.parametrize("purpose", ["automation-key", "recovery-password"])
def test_permanent_custody_is_distinct_and_guarded(purpose):
    c = bootstrap_case()
    c.preparer = OciBootstrapPreparation(c.authority, c.writer, purpose=purpose)
    with patch(
        "otm.tenancies.setup_oci.OciChildSetupSteps.credential_authorize", return_value=c.intent
    ) as guard:
        proof = c.preparer.run(c.identifier)
        assert proof.preparation.binding.purpose == purpose
        assert proof.preparation.request_key != __import__("uuid").uuid5(
            c.identifier, "bootstrap-secret"
        )
        assert (proof.preparation.public_key is None) == (purpose == "recovery-password")
        assert c.preparer.run(c.identifier) == proof
        assert guard.call_args.kwargs["purpose"] == purpose
    c.writer.create.assert_called_once()
    assert "PRIVATE KEY" not in json.dumps(c.step, default=str)


# Recovery password generation is strong and redacted, and cannot accept a key pair as its payload.
def test_recovery_material_has_no_public_or_serialized_secret():
    from otm.tenancies.bootstrap_oci import generate_recovery_material

    c = bootstrap_case()
    c.preparer = OciBootstrapPreparation(c.authority, c.writer, purpose="recovery-password")
    material = generate_recovery_material()
    assert 32 <= len(material.private_pem.get_secret_value()) <= 40
    assert material.public_pem is None and material.private_pem.get_secret_value() not in repr(
        material
    )
    with pytest.raises(BootstrapPreparationBlocked, match="RECOVERY_PASSWORD_REQUIRED"):
        c.preparer._preparation(c.identifier, generate_bootstrap_material())
    with pytest.raises(ValueError, match="OCI_CREDENTIAL_PURPOSE_REQUIRED"):
        OciBootstrapPreparation(c.authority, c.writer, purpose="other")


# Retain the start of local key generation; reconciliation cannot renew material lifetime.
def test_material_lifetime_starts_before_generation_and_survives_reconciliation():
    from datetime import timedelta

    c = bootstrap_case()
    started = c.authority.clock()
    factory = c.factory.side_effect

    # Model expensive RSA generation without sleeping or deriving a later renewal date.
    def generate():
        value = factory()
        c.authority.clock.return_value += timedelta(seconds=3)
        return value

    c.factory.side_effect = generate
    proof = c.preparer.run(c.identifier)
    assert proof.preparation.material_created_at == started
    c.authority.clock.return_value += timedelta(hours=1)
    assert c.preparer.run(c.identifier).preparation.material_created_at == started
    c.writer.create.assert_called_once()


# All three fresh allocations derive their readable names from the authorized immutable SDK intent.
@pytest.mark.parametrize("purpose", ["bootstrap-key", "automation-key", "recovery-password"])
def test_fresh_credential_freezes_original_tenancy_name(purpose):
    c = bootstrap_case()
    selected = OciBootstrapPreparation(c.authority, c.writer, purpose=purpose)
    with patch(
        "otm.tenancies.setup_oci.OciChildSetupSteps.credential_authorize", return_value=c.intent
    ):
        proof = selected.run(c.identifier)
    assert proof.preparation.binding.tenancy_name == c.intent.oci_creation_request.name
    expected = f"otm-{purpose}-{c.intent.oci_creation_request.name}"
    if purpose == "bootstrap-key":
        expected += "-" + proof.reference.binding.credential_id.hex[:12]
    assert proof.reference.binding.name == expected
    assert c.writer.create.call_args.args[0] == proof.preparation.binding


# Rehydrating retained evidence never allocates a second secret or rewrites an opaque old locator.
def test_retained_legacy_preparation_roundtrip_keeps_wire_bytes():
    c = bootstrap_case()
    ready = c.preparer.run(c.identifier)
    data = ready.model_dump(mode="json")
    data["preparation"]["binding"].pop("tenancy_name")
    data["reference"]["binding"].pop("tenancy_name")
    data["preparation"]["binding"].pop("name_version", None)
    data["reference"]["binding"].pop("name_version", None)
    legacy = BootstrapPreparationEvidence.model_validate_json(json.dumps(data))
    assert legacy.model_dump(mode="json") == data
    assert legacy.reference.binding.tenancy_name is None
    assert legacy.reference.binding.name.startswith("otm-bootstrap-key-")


# Replay the verified legacy object after upgrades without allocating a replacement.
def test_verified_legacy_step_is_reused_without_new_key_or_secret():
    c = bootstrap_case()
    ready = c.preparer.run(c.identifier)
    data = ready.model_dump(mode="json")
    data["preparation"]["binding"].pop("tenancy_name")
    data["reference"]["binding"].pop("tenancy_name")
    data["preparation"]["binding"].pop("name_version", None)
    data["reference"]["binding"].pop("name_version", None)
    c.step["inputs"] = data["preparation"]
    c.step["last_outcome"] = data
    event = c.events[c.step["evidence_event_id"]]
    event["data"] = data
    event["data_hash"] = canonical_hash(data)
    c.writer.create.reset_mock()
    c.factory.reset_mock()
    result = c.preparer.run(c.identifier)
    assert result.model_dump(mode="json") == data
    assert result.reference.binding.tenancy_name is None
    c.writer.create.assert_not_called()
    c.factory.assert_not_called()


# An async Vault create can resume the exact held phase without creating another secret.
@pytest.mark.parametrize("purpose", ["bootstrap-key", "automation-key", "recovery-password"])
@pytest.mark.parametrize("stale", [False, True, "revision"])
def test_vault_readback_resumes_only_the_current_held_revision(purpose, stale):
    c = bootstrap_case()
    c.preparer = OciBootstrapPreparation(
        c.authority, c.writer, key_factory=c.factory, purpose=purpose
    )
    c.preparer._authorize = Mock(return_value=c.intent)
    if purpose == "recovery-password":
        from otm.tenancies.bootstrap_oci import generate_recovery_material

        c.factory.side_effect = generate_recovery_material
    c.writer.create.side_effect = TimeoutError("synthetic async create")
    assert c.preparer.run(c.identifier) is None
    c.row.update(state="needs_attention", revision=c.row["revision"] + 1)
    held_revision = c.row["revision"]
    proof = BootstrapPreparationEvidence.model_validate_json(json.dumps(c.step["last_outcome"]))

    # The read returns the original commitment and can model a concurrent phase change.
    def find(*args):
        if stale:
            c.row.update(
                revision=held_revision + 1,
                stage="Newer phase" if stale is True else c.preparer.stage,
            )
        return SecretReference(
            binding=proof.preparation.binding, secret_ocid=writer_case().secret.id, version_number=1
        )

    c.writer.find.side_effect = find
    assert c.preparer.reconcile(c.identifier).safe_code == "OCI_BOOTSTRAP_VERIFIED"
    assert c.step["state"] == "verified" and c.step["effect_knowledge"] == "known"
    if stale:
        assert c.row["state"] == "needs_attention"
        if stale is True:
            assert c.row["stage"] == "Newer phase"
        else:
            c.writer.find.side_effect = None
            c.writer.find.return_value = SecretReference(
                binding=proof.preparation.binding,
                secret_ocid=writer_case().secret.id,
                version_number=1,
            )
            c.preparer.reconcile(c.identifier)
            assert c.row["state"] == "queued" and c.row["effect_knowledge"] == "known"
    else:
        assert c.row["state"] == "queued" and c.row["effect_knowledge"] == "known"
        if purpose != "bootstrap-key":
            assert c.row["stage"] == c.preparer.stage
    c.writer.create.assert_called_once()


# A verified automation secret cannot settle a recovery-secret or unrelated pending mutation.
@pytest.mark.parametrize(
    "other_key,knowledge",
    [
        ("oci:prepare_recovery", "unknown"),
        ("oci:prepare_recovery", "known"),
        ("oci:access:automation:key", "unknown"),
    ],
)
def test_custody_projection_is_bound_to_the_exact_active_purpose(other_key, knowledge):
    c = bootstrap_case()
    c.preparer = OciBootstrapPreparation(
        c.authority, c.writer, key_factory=c.factory, purpose="automation-key"
    )
    c.preparer._authorize = Mock(return_value=c.intent)
    c.writer.create.side_effect = TimeoutError("synthetic pending")
    c.preparer.run(c.identifier)
    proof = BootstrapPreparationEvidence.model_validate_json(json.dumps(c.step["last_outcome"]))
    c.row.update(state="needs_attention", revision=c.row["revision"] + 1)
    c.other_steps = [{"step_key": other_key, "effect_knowledge": knowledge}]
    c.writer.find.return_value = SecretReference(
        binding=proof.preparation.binding, secret_ocid=writer_case().secret.id, version_number=1
    )
    c.preparer.reconcile(c.identifier)
    assert c.row["state"] == "needs_attention" and c.row["effect_knowledge"] == "unknown"
    c.writer.create.assert_called_once()


# A binding failure is a held unknown write, not propagation or permission to issue another create.
@pytest.mark.parametrize(
    "failure",
    [
        ValueError("VAULT_SECRET_BINDING_CHANGED"),
        ServiceError(400, "InvalidParameter", {}, "invalid"),
    ],
)
def test_unrecoverable_bootstrap_readback_stops_worker_polling(failure):
    from otm.tenancies.creation_worker_oci import OciCreationWorker

    c = bootstrap_case()
    c.writer.create.side_effect = TimeoutError()
    c.writer.find.side_effect = failure
    assert c.preparer.run(c.identifier) is None
    assert c.row["state"] == "needs_attention"
    assert c.row["stage"] == "OCI bootstrap custody reconciliation needs attention"
    assert c.row["effect_knowledge"] == "unknown"
    assert c.step["last_outcome"]["safe_code"] == "OCI_BOOTSTRAP_READBACK_PENDING"
    assert c.step["effect_knowledge"] == "unknown"
    queue = Mock()
    worker = OciCreationWorker(c.authority, c.preparer, c.writer, Mock(), queue, Mock(), Mock())
    worker.again(c.identifier)
    queue.enqueue.assert_not_called()
    c.writer.create.assert_called_once()
    c.factory.assert_called_once()
