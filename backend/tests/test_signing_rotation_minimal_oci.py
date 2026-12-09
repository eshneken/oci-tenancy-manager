"""Count exact rotation boundaries with real custody, provider and engine under synthetic OCI."""

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from test_signing_staging_recovery import composed_case, restart

from otm.providers.read_backoff_oci import SigningPropagationPending
from otm.providers.signing_key_rotation import ManagedSigningKey
from otm.secrets.contracts import VaultUnavailable
from otm.tenancies.signing_key_engine import SigningKeyRotationEngine


# Retain an actual staged envelope and committed upload receipt, replacing only SDK responses.
def minimal_case(monkeypatch):
    c = composed_case(monkeypatch)
    restart(c).run(c.context.operation_id)
    restart(c).run(c.context.operation_id)
    candidate = c.checkpoint.candidate
    c.checkpoint = c.checkpoint.model_copy(
        update={
            "phase": "verify",
            "upload_dispatched": True,
            "uploaded": ManagedSigningKey(
                version=candidate, provider_key_id=candidate.fingerprint, uploaded_at=c.clock()
            ),
        }
    )
    v = c.vault_case
    c.version = NS(
        secret_id=candidate.secret_reference,
        version_number=3,
        stages=["PENDING"],
        name=str(c.context.operation_id),
        time_of_deletion=None,
    )
    v.metadata.get_secret_version.return_value = NS(data=c.version)

    # The one CURRENT update changes server state before its durable owner yields for readback.
    def promote(_secret_id, details, **_options):
        assert details.current_version_number == 3
        v.secret.current_version_number = 3
        return v.response

    v.metadata.update_secret.side_effect = promote
    c.row = NS(
        user_id=c.binding.user_ocid,
        fingerprint=candidate.fingerprint,
        lifecycle_state="ACTIVE",
        time_created=c.clock(),
    )
    c.identity.list_api_keys.return_value = NS(data=[c.row], headers={})
    c.old_row = NS(
        user_id=c.binding.user_ocid,
        fingerprint=c.old.version.fingerprint,
        lifecycle_state="ACTIVE",
        time_created=c.old.uploaded_at,
    )
    c.before_retire = NS(data=[c.old_row, c.row], headers={})
    c.machine = SigningKeyRotationEngine(
        c.provider,
        c.provider,
        c.clock,
        load_rotation_material=c.provider.rotation_material,
        settle_rotation_inventory=c.provider.settled_inventory,
        promote_rotation=c.provider.promote_rotation,
    )

    # Checkpoint and activation callbacks preserve every fence while simulating a fresh delivery.
    def save(state):
        c.checkpoint = state
        return True

    c.save = save
    for client in (v.metadata, v.bundles, c.identity, c.client):
        client.reset_mock()
    return c


# One successful proof feeds the two-read preflight; pointer replay authenticates no child.
def test_proof_promotion_and_retirement_exact_minimal_calls(monkeypatch):
    c = minimal_case(monkeypatch)
    v = c.vault_case
    with pytest.raises(SigningPropagationPending):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.phase == "activate" and c.checkpoint.promote_dispatched
    assert v.metadata.get_secret.call_count == 2  # Custody ownership, then CURRENT/ETag.
    v.bundles.get_secret_bundle.assert_called_once()
    v.metadata.get_secret_version.assert_called_once()
    v.metadata.list_secret_versions.assert_not_called()
    c.identity.get_domain.assert_called_once()
    c.client.get_user.assert_called_once()
    v.metadata.update_secret.assert_called_once()
    c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.phase == "retire"
    assert v.metadata.get_secret.call_count == 3
    c.identity.get_domain.assert_called_once()
    c.client.get_user.assert_called_once()
    v.bundles.get_secret_bundle.assert_called_once()
    c.identity.list_api_keys.side_effect = [c.before_retire, NS(data=[c.row], headers={})]
    c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.phase == "complete"
    assert v.metadata.get_secret.call_count == 4
    assert v.bundles.get_secret_bundle.call_count == 2
    c.identity.delete_api_key.assert_called_once()
    assert c.identity.list_api_keys.call_count == 2
    c.identity.get_domain.assert_called_once()
    c.client.get_user.assert_called_once()
    c.identity.list_policies.assert_not_called()


# Retry only a throttled postdelete page; a lost delete response reconciles without replay.
@pytest.mark.parametrize("fault", ["429", "timeout", "stale", "revoked", "wrong_user", "extra"])
def test_retirement_readback_preserves_one_delete(monkeypatch, fault):
    c = minimal_case(monkeypatch)
    c.checkpoint = c.checkpoint.model_copy(update={"phase": "retire", "promote_dispatched": True})
    after = NS(data=[c.row], headers={})
    if fault == "timeout":
        c.identity.delete_api_key.side_effect = oci._vendor.requests.exceptions.Timeout("synthetic")
        c.identity.list_api_keys.side_effect = [c.before_retire, after, after]
    if fault == "429":
        c.identity.list_api_keys.side_effect = [
            c.before_retire,
            oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
            after,
        ]
    elif fault == "stale":
        old = NS(
            user_id=c.binding.user_ocid,
            fingerprint=c.old.version.fingerprint,
            lifecycle_state="ACTIVE",
            time_created=c.old.uploaded_at,
        )
        c.identity.list_api_keys.side_effect = [
            NS(data=rows, headers={}) for rows in ([old, c.row], [old, c.row], [c.row])
        ]
    elif fault == "revoked":
        c.identity.list_api_keys.side_effect = oci.exceptions.ServiceError(
            429, "Throttle", {}, "synthetic"
        )
        c.provider.authorize_read.side_effect = [None, None, None, ValueError("revoked")]
    elif fault == "wrong_user":
        c.row.user_id = "ocid1.user.oc1..foreign"
    elif fault == "extra":
        extra = NS(
            user_id=c.binding.user_ocid,
            fingerprint=":".join(["fe"] * 16),
            lifecycle_state="ACTIVE",
            time_created=c.clock(),
        )
        c.identity.list_api_keys.return_value = NS(data=[c.row, extra], headers={})
    if fault in {"revoked", "wrong_user", "extra"}:
        with pytest.raises(ValueError):
            c.machine.step(c.checkpoint, c.context, c.save, c.save)
        assert c.checkpoint.phase == "retire"
    else:
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
        assert c.checkpoint.phase == "complete"
    assert c.identity.delete_api_key.call_count == int(
        fault not in {"revoked", "wrong_user", "extra"}
    )
    c.identity.get_domain.assert_not_called()
    c.client.get_user.assert_not_called()
    c.vault_case.metadata.update_secret.assert_not_called()
    if fault == "timeout":
        c.checkpoint = c.checkpoint.model_copy(update={"phase": "retire"})
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
        c.identity.delete_api_key.assert_called_once()


# Exact version metadata and final authority remain essential even when immutable bytes are reused.
@pytest.mark.parametrize(
    "damage",
    ["token", "secret", "version", "deletion", "stage", "etag", "expired", "authority_delay"],
)
def test_minimal_promotion_preflight_rejects_changed_facts(monkeypatch, damage):
    c = minimal_case(monkeypatch)
    if damage == "token":
        c.version.name = "different-operation"
    elif damage == "secret":
        c.version.secret_id += "x"
    elif damage == "version":
        c.version.version_number = 99
    elif damage == "deletion":
        c.version.time_of_deletion = c.clock()
    elif damage == "stage":
        c.version.stages = ["PREVIOUS"]
    elif damage == "etag":
        c.vault_case.response.headers = {}
    elif damage == "authority_delay":
        # SQL locks may delay a valid authorization; this must not renew the proof deadline.
        def delayed_authority(*_args):
            c.now[0] += timedelta(seconds=31)
            return True

        c.provider.authorize.side_effect = delayed_authority
    else:
        original = c.vault_case.metadata.get_secret_version.return_value

        # Simulate slow preflight after the proof succeeded, without renewing its deadline.
        def delayed(*_args, **_options):
            c.now[0] += timedelta(seconds=31)
            return original

        c.vault_case.metadata.get_secret_version.side_effect = delayed
    with pytest.raises((VaultUnavailable, KeyError)):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    c.vault_case.metadata.update_secret.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# Legacy genesis labels remain narrowly accepted only for the first managed successor's old head.
@pytest.mark.parametrize("legacy", ["accepted", "foreign", "wrong_binding", "newer"])
def test_confirmed_vault_promotion_legacy_anchor(monkeypatch, legacy):
    c = minimal_case(monkeypatch)
    v = c.vault_case
    reference = c.provider.reference(c.checkpoint.candidate).model_copy(
        update={"version_number": 5}
    )
    prior = reference.model_copy(update={"version_number": 3})
    anchor = reference.model_copy(update={"version_number": 1})
    c.version.version_number = 5
    if legacy == "foreign":
        v.secret.current_version_number = 2
    elif legacy == "wrong_binding":
        anchor = anchor.model_copy(update={"secret_ocid": anchor.secret_ocid + "x"})
    elif legacy == "newer":
        anchor = anchor.model_copy(update={"version_number": 3})
    v.metadata.update_secret.side_effect = None
    expected = SigningPropagationPending if legacy == "accepted" else VaultUnavailable
    with pytest.raises(expected):
        v.writer.promote(
            reference,
            prior,
            c.context.operation_id,
            None,
            confirmed_version=True,
            legacy_current=anchor,
            read_guard=Mock(),
            before_send=Mock(),
            defer_visibility=True,
        )
    assert v.metadata.update_secret.call_count == int(legacy == "accepted")
    v.bundles.get_secret_bundle.assert_not_called()
    v.metadata.list_secret_versions.assert_not_called()


# The reduced custody path cannot be selected by unguarded or non-signing callers.
@pytest.mark.parametrize("missing", ["guard", "authority", "token", "purpose", "deadline"])
def test_confirmed_promotion_requires_signing_authority(monkeypatch, missing):
    c = minimal_case(monkeypatch)
    replacement = c.machine.replacement(c.checkpoint, c.context)
    if missing == "deadline":
        with pytest.raises(ValueError, match="PROOF_REQUIRED"):
            c.provider.promote_rotation(replacement)
        c.vault_case.metadata.get_secret_version.assert_not_called()
        return
    reference = c.provider.reference(c.checkpoint.candidate)
    if missing == "purpose":
        reference = reference.model_copy(
            update={
                "binding": reference.binding.model_copy(update={"purpose": "recovery-password"})
            }
        )
    with pytest.raises(VaultUnavailable):
        c.vault_case.writer.promote(
            reference,
            reference.model_copy(update={"version_number": 1}),
            "invalid-token" if missing == "token" else c.context.operation_id,
            None,
            confirmed_version=True,
            read_guard=None if missing == "guard" else Mock(),
            before_send=None if missing == "authority" else Mock(),
        )
    c.vault_case.metadata.update_secret.assert_not_called()


# A native-only path must reject swapped signer/subject bindings before the exact destructive call.
@pytest.mark.parametrize("damage", ["factory", "signer", "subject", "old_id", "authority"])
def test_native_retirement_rejects_changed_bindings(monkeypatch, damage):
    c = minimal_case(monkeypatch)
    candidate = c.provider.material(c.checkpoint.candidate)
    old = c.old
    if damage == "factory":
        c.provider.native_client = None
    elif damage == "signer":
        c.provider.native_client = Mock(return_value=(c.identity, c.binding))
        c.identity.base_client.signer = object()
    elif damage == "subject":
        original = c.provider.native_client

        # A valid signer cannot authorize deletion for a substituted independently bound user.
        def changed_subject(material, context):
            identity, subject = original(material, context)
            return identity, subject.model_copy(update={"user_name": "different"})

        c.provider.native_client = changed_subject
    elif damage == "old_id":
        old = c.old.model_copy(update={"provider_key_id": "unrelated"})
    else:
        c.authorize.return_value = False
    assert c.provider.retire(old, candidate, c.context).effect == "none"
    c.identity.delete_api_key.assert_not_called()
    c.client.get_user.assert_not_called()
    c.identity.get_domain.assert_not_called()


# Preflight throttling retries only the version GET and retains the already successful child proof.
def test_promotion_preflight_retry_does_not_repeat_successful_proof(monkeypatch):
    c = minimal_case(monkeypatch)
    c.vault_case.metadata.get_secret_version.side_effect = [
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
        NS(data=c.version),
    ]
    with pytest.raises(SigningPropagationPending):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.vault_case.metadata.get_secret_version.call_count == 2
    assert c.vault_case.metadata.get_secret.call_count == 2
    c.vault_case.bundles.get_secret_bundle.assert_called_once()
    c.identity.get_domain.assert_called_once()
    c.client.get_user.assert_called_once()
    c.vault_case.metadata.update_secret.assert_called_once()


# Exhausted readback preserves the one deletion receipt through another worker delivery.
def test_retirement_exhaustion_replays_reads_without_delete(monkeypatch):
    c = minimal_case(monkeypatch)
    c.checkpoint = c.checkpoint.model_copy(update={"phase": "retire"})
    c.identity.list_api_keys.side_effect = [
        c.before_retire,
        *[oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic") for _ in range(4)],
    ]
    with pytest.raises(oci.exceptions.ServiceError):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.retire_dispatched
    assert c.identity.list_api_keys.call_count == 5
    c.identity.delete_api_key.assert_called_once()
    c.identity.list_api_keys.side_effect = None
    c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.phase == "complete"
    assert c.identity.list_api_keys.call_count == 6
    c.identity.delete_api_key.assert_called_once()


# Pointer visibility alone advances a previously dispatched update; drift never causes a rewrite.
@pytest.mark.parametrize("current", [1, 3, 99])
def test_current_reconciliation_is_one_read_even_without_child_access(monkeypatch, current):
    c = minimal_case(monkeypatch)
    c.checkpoint = c.checkpoint.model_copy(update={"phase": "activate", "promote_dispatched": True})
    c.vault_case.secret.current_version_number = current
    c.client.get_user.side_effect = AssertionError("must not reauthenticate")
    c.identity.get_domain.side_effect = AssertionError("must not reauthenticate")
    if current == 3:
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
        assert c.checkpoint.phase == "retire"
    else:
        with pytest.raises((SigningPropagationPending, ValueError)):
            c.machine.step(c.checkpoint, c.context, c.save, c.save)
    c.vault_case.metadata.get_secret.assert_called_once()
    c.vault_case.bundles.get_secret_bundle.assert_not_called()
    c.vault_case.metadata.get_secret_version.assert_not_called()
    c.vault_case.metadata.update_secret.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# An ambiguous or denied CURRENT mutation cannot be resent or permit retirement on replay.
@pytest.mark.parametrize("failure", ["timeout", "throttle", "denied", "tls"])
def test_current_write_failure_preserves_read_only_reconciliation(monkeypatch, failure):
    c = minimal_case(monkeypatch)
    errors = {
        "timeout": oci._vendor.requests.exceptions.Timeout("synthetic"),
        "throttle": oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
        "denied": oci.exceptions.ServiceError(403, "Denied", {}, "synthetic"),
        "tls": oci._vendor.requests.exceptions.SSLError("synthetic"),
    }
    c.vault_case.metadata.update_secret.side_effect = errors[failure]
    expected = SigningPropagationPending if failure in {"timeout", "throttle"} else VaultUnavailable
    with pytest.raises(expected):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.promote_dispatched and c.checkpoint.phase == "activate"
    c.vault_case.metadata.update_secret.assert_called_once()
    with pytest.raises(SigningPropagationPending):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    c.vault_case.metadata.update_secret.assert_called_once()
    c.identity.delete_api_key.assert_not_called()
    c.identity.get_domain.assert_called_once()
    c.client.get_user.assert_called_once()


# Retirement cannot interpret substituted custody or incomplete inventory as confirmed deletion.
@pytest.mark.parametrize("damage", ["custody", "inventory"])
def test_retirement_fresh_boundaries_reject_incomplete_evidence(monkeypatch, damage):
    c = minimal_case(monkeypatch)
    c.checkpoint = c.checkpoint.model_copy(update={"phase": "retire", "retire_dispatched": True})
    if damage == "custody":
        material = c.provider.material(c.old.version)
        c.machine.load_rotation_material = Mock(return_value=material)
    else:
        material = c.provider.material(c.checkpoint.candidate)
        facts = c.provider.settled_inventory(
            material, c.context, c.machine.replacement(c.checkpoint, c.context), "retire"
        )
        c.machine.settle_rotation_inventory = Mock(
            return_value=facts.model_copy(update={"complete": False})
        )
    with pytest.raises(ValueError):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.phase == "retire"
    c.identity.delete_api_key.assert_not_called()
    c.vault_case.metadata.update_secret.assert_not_called()


# A newly activated key can authenticate to Domains while native key inventory still returns 401.
@pytest.mark.parametrize("dispatched", [False, True])
def test_retirement_key_api_401_queues_without_duplicate_delete(monkeypatch, dispatched):
    c = minimal_case(monkeypatch)
    c.checkpoint = c.checkpoint.model_copy(
        update={"phase": "retire", "retire_dispatched": dispatched}
    )
    after = NS(data=[c.row], headers={})
    c.identity.list_api_keys.side_effect = [
        oci.exceptions.ServiceError(401, "NotAuthenticated", {}, "synthetic"),
        *([] if dispatched else [c.before_retire]),
        after,
    ]
    with pytest.raises(SigningPropagationPending):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert c.checkpoint.retire_dispatched is dispatched
    c.identity.list_api_keys.assert_called_once()
    c.identity.delete_api_key.assert_not_called()
    assert c.machine.step(c.checkpoint, c.context, c.save, c.save).phase == "complete"
    assert c.identity.delete_api_key.call_count == int(not dispatched)


# A proven local rejection can release its dispatch fence; an ambiguous SDK result cannot.
def test_retirement_releases_fence_only_for_proven_no_send(monkeypatch):
    c = minimal_case(monkeypatch)
    c.checkpoint = c.checkpoint.model_copy(update={"phase": "retire"})
    c.identity.list_api_keys.side_effect = [
        c.before_retire,
        c.before_retire,
        NS(data=[c.row], headers={}),
    ]
    c.authorize.side_effect = [False, True]
    with pytest.raises(ValueError, match="RETIREMENT_UNVERIFIED"):
        c.machine.step(c.checkpoint, c.context, c.save, c.save)
    assert not c.checkpoint.retire_dispatched
    c.identity.delete_api_key.assert_not_called()
    assert c.machine.step(c.checkpoint, c.context, c.save, c.save).phase == "complete"
    c.identity.delete_api_key.assert_called_once()
