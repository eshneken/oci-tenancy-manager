"""OCI signing rotation keeps exact private versions and one dispatch across simulated failures."""

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import ANY, Mock
from uuid import uuid4

import oci
import pytest
from pydantic import SecretStr
from test_onboarding_signer_oci import signer_case

from otm.providers.required_user_contracts import RequiredUserReadContext, RequiredUserTarget
from otm.providers.signing_key_rotation import (
    ManagedSigningKey,
    SigningKeyMaterial,
    SigningKeyReplacement,
    SigningKeyVersion,
)
from otm.providers.signing_key_rotation_oci import OciSigningKeys
from otm.tenancies.signing_key_engine import SigningKeyRotationEngine, SigningRotationState


# Real in-memory key pairs and typed receipts exercise production adapters without live resources.
def oci_rotation_case(monkeypatch):
    c = signer_case(monkeypatch)
    a = c.candidate
    c.target = RequiredUserTarget(
        workspace_id=c.request.workspace_id,
        tenancy_id=uuid4(),
        purpose="automation",
        subject_binding_id=uuid4(),
        binding_generation=1,
        identity_domain_binding_id=uuid4(),
        domain_ocid=c.scope.domain_ocid,
        scim_resource_id=c.binding.scim_id,
        provider_ocid=c.binding.user_ocid,
        user_name=c.binding.user_name,
        organization_id=a.child.organization_id,
        parent_tenancy_ocid=c.scope.parent_tenancy_ocid,
        tenancy_ocid=c.scope.tenancy_ocid,
    )
    version = SigningKeyVersion(
        credential_id=a.credential.binding.credential_id,
        created_operation_id=c.request.operation_id,
        generation=1,
        target=c.target,
        secret_reference=a.credential.secret_ocid,
        secret_version="1",
        fingerprint=a.key.fingerprint,
        material_created_at=a.material_created_at,
    )
    c.old = ManagedSigningKey(
        version=version, provider_key_id=a.key.provider_id, uploaded_at=a.key.uploaded_at
    )
    c.context = RequiredUserReadContext(
        workspace_id=c.target.workspace_id,
        operation_id=uuid4(),
        step_key="signing-key",
        attempt_id=uuid4(),
        intent_revision=1,
        execution_generation=1,
        connection_id=uuid4(),
        connection_revision=1,
    )
    c.values, c.tokens = {1: c.material.private_pem}, {}
    c.vault.material.side_effect = lambda ref, **_options: c.values[ref.version_number]
    c.vault.reference.return_value = a.credential
    c.vault.find_version.side_effect = lambda binding, secret, token: c.tokens.get(token)

    # Vault assigns numbers; the adapter cannot assume that its candidate is CURRENT or old + 1.
    def stage(reference, value, token, *, before_send):
        before_send()
        number = max(c.values) + 2
        found = a.credential.model_copy(update={"version_number": number})
        c.values[number], c.tokens[token] = value, found
        return found

    c.vault.stage_version.side_effect = stage
    c.now = [c.clock() + timedelta(hours=1)]
    c.clock = lambda: c.now[0]
    c.authorize = Mock(return_value=True)

    # Each call constructs an actual signer solely from the exact requested private version.
    def clients(material, context, *, read_guard=None, candidate_auth_pending=False):
        signer = oci.signer.Signer(
            c.scope.tenancy_ocid,
            c.binding.user_ocid,
            material.version.fingerprint,
            None,
            private_key_content=material.private_pem.get_secret_value(),
        )
        c.identity.base_client.signer = c.client.base_client.signer = signer
        c.writer.verify_scope(read_guard=read_guard, candidate_auth_pending=candidate_auth_pending)
        return c.writer, c.request, (a.group, a.role)

    # Native retirement reuses the authenticated binding without domain discovery or SCIM reads.
    def native_client(material, context):
        c.identity.base_client.signer = oci.signer.Signer(
            c.scope.tenancy_ocid,
            c.binding.user_ocid,
            material.version.fingerprint,
            None,
            private_key_content=material.private_pem.get_secret_value(),
        )
        return c.identity, c.binding

    monkeypatch.setattr(
        "otm.providers.signing_key_rotation_oci.require_write_transport", c.writer.transport_guard
    )
    c.provider = OciSigningKeys(
        c.vault,
        Mock(return_value=(a.credential, a.material_digest, a.material_created_at)),
        clients,
        c.authorize,
        c.clock,
        native_client=native_client,
    )
    return c


# Reconciliation preserves the first private pair and clock even when the stage response was lost.
def test_oci_stage_reconcile_and_consecutive_rotations_keep_exact_versions(monkeypatch):
    c = oci_rotation_case(monkeypatch)
    assert c.provider.reconcile_stage(c.old, c.context) is None
    candidate = c.provider.stage(c.old, c.context)
    assert candidate.secret_version == "3" and candidate.generation == 2
    material = c.provider.material(candidate)
    c.now[0] += timedelta(hours=1)
    assert c.provider.reconcile_stage(c.old, c.context) == candidate
    assert c.provider.stage(c.old, c.context) == candidate
    c.vault.stage_version.assert_called_once()
    current = ManagedSigningKey(
        version=candidate, provider_key_id=candidate.fingerprint, uploaded_at=c.clock()
    )
    second = c.provider.stage(current, c.context.model_copy(update={"operation_id": uuid4()}))
    assert second.generation == 3 and second.secret_version == "5"
    assert c.vault.stage_version.call_count == 2
    assert c.vault.reference.return_value.version_number == 1
    assert c.provider.material(candidate) == material
    assert "PRIVATE KEY" not in repr(material)
    c.vault.promote.assert_not_called()


# Losing authority during Vault preflight prevents UpdateSecret through the last callback.
def test_oci_stage_rechecks_authority_at_egress(monkeypatch):
    c = oci_rotation_case(monkeypatch)
    c.authorize.side_effect = [True, False]
    with pytest.raises(ValueError, match="AUTHORITY_CHANGED"):
        c.provider.stage(c.old, c.context)
    assert len(c.values) == 1


# Forged public/private halves, shifted versions and another account cannot reach UploadApiKey.
@pytest.mark.parametrize("damage", [None, "public", "generation", "target", "authority"])
def test_oci_upload_uses_only_the_staged_public_half(monkeypatch, damage):
    c = oci_rotation_case(monkeypatch)
    candidate = c.provider.material(c.provider.stage(c.old, c.context))
    if damage == "public":
        candidate = SigningKeyMaterial(candidate.version, candidate.private_pem, SecretStr(c.pem))
    elif damage == "generation":
        candidate = SigningKeyMaterial(
            candidate.version.model_copy(update={"generation": 4}),
            candidate.private_pem,
            candidate.public_pem,
        )
    elif damage == "target":
        candidate = SigningKeyMaterial(
            candidate.version.model_copy(
                update={
                    "target": c.target.model_copy(update={"provider_ocid": "ocid1.user.oc1..other"})
                }
            ),
            candidate.private_pem,
            candidate.public_pem,
        )
    elif damage == "authority":
        c.authorize.return_value = False
    authority = c.provider.material(c.old.version)
    result = c.provider.upload(candidate, authority, c.context)
    assert result.effect == ("known" if damage is None else "none")
    assert c.identity.upload_api_key.call_count == (1 if damage is None else 0)
    if damage is None:
        assert (
            c.identity.upload_api_key.call_args.args[1].key
            == candidate.public_pem.get_secret_value()
        )


# Fresh candidate-only capabilities and complete inventory qualify the real operational account.
def test_oci_probe_inventory_and_exact_retirement(monkeypatch):
    c = oci_rotation_case(monkeypatch)
    version = c.provider.stage(c.old, c.context)
    material = c.provider.material(version)
    c.identity.list_api_keys.return_value = NS(
        data=[
            NS(
                user_id=c.binding.user_ocid,
                fingerprint=version.fingerprint,
                key_value=material.public_pem.get_secret_value(),
                lifecycle_state="ACTIVE",
                time_created=c.clock(),
            )
        ],
        headers={},
    )
    probe = c.provider.probe(material, c.context)
    assert probe.complete and probe.identity_domain_access and probe.version == version
    c.client.get_user.assert_called_once()
    c.identity.get_domain.assert_called_once()
    c.client.get_group.assert_not_called()
    c.identity.get_group.assert_not_called()
    c.client.get_app_role.assert_not_called()
    c.identity.get_user_group_membership.assert_not_called()
    c.client.get_grant.assert_not_called()
    c.identity.list_policies.assert_not_called()
    facts = c.provider.inventory(material, c.context)
    assert facts.complete and facts.keys[0].fingerprint == version.fingerprint
    assert c.provider.retire(c.old, material, c.context).effect == "known"
    c.identity.delete_api_key.assert_called_once_with(
        c.binding.user_ocid, c.old.version.fingerprint, retry_strategy=ANY
    )


# Even a matching fingerprint must belong to the exact user returned by child identity.
def test_oci_signing_inventory_rejects_a_foreign_key_row(monkeypatch):
    c = oci_rotation_case(monkeypatch)
    material = c.provider.material(c.old.version)
    c.identity.list_api_keys.return_value = NS(
        data=[NS(user_id="ocid1.user.oc1..unrelated", fingerprint=c.old.version.fingerprint)],
        headers={},
    )
    with pytest.raises(ValueError, match="OCI_SIGNING_INVENTORY_SUBJECT_CHANGED"):
        c.provider.inventory(material, c.context)
    c.identity.delete_api_key.assert_not_called()


# A throttled proof GET retries only itself and rechecks authority before each attempt.
@pytest.mark.parametrize("endpoint", ["native", "subject"])
@pytest.mark.parametrize("outcome", ["visible", "revoked", "exhausted"])
def test_oci_signer_probe_retries_only_the_throttled_read(monkeypatch, endpoint, outcome):
    c = oci_rotation_case(monkeypatch)
    material = c.provider.material(c.provider.stage(c.old, c.context))
    current = Mock()
    c.provider.authorize_read = current
    method = c.identity.get_domain if endpoint == "native" else c.client.get_user
    response = method.return_value
    throttled = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")

    # A wait can revoke the same immutable attempt without repeating an earlier successful GET.
    def pause(_seconds):
        if outcome == "revoked":
            current.side_effect = ValueError("OCI_SIGNING_AUTHORITY_CHANGED")

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", pause)
    method.side_effect = [throttled, response] if outcome == "visible" else [throttled] * 4
    if outcome == "visible":
        assert c.provider.probe(material, c.context).complete
        assert method.call_count == 2
    else:
        expected = ValueError if outcome == "revoked" else oci.exceptions.ServiceError
        with pytest.raises(expected):
            c.provider.probe(material, c.context)
        assert method.call_count == (1 if outcome == "revoked" else 4)
    current.assert_called_with(c.context, material.version)
    if endpoint == "subject":
        c.identity.get_domain.assert_called_once()
    else:
        assert c.client.get_user.call_count == int(outcome == "visible")
    c.client.get_grant.assert_not_called()
    c.identity.get_user_group_membership.assert_not_called()
    c.identity.list_policies.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# A stale complete key list retries in place after dispatch while drift fails closed.
@pytest.mark.parametrize("phase", ["upload", "retire", "foreign"])
def test_oci_signing_settlement_retries_only_the_exact_old_view(monkeypatch, phase):
    c = oci_rotation_case(monkeypatch)
    candidate = c.provider.stage(c.old, c.context)
    authority = c.provider.material(candidate if phase == "retire" else c.old.version)
    c.provider.authorize_read = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _seconds: None)
    replacement = SigningKeyReplacement(context=c.context, old=c.old, candidate=candidate)
    old = NS(
        user_id=c.binding.user_ocid,
        fingerprint=c.old.version.fingerprint,
        lifecycle_state="ACTIVE",
        time_created=c.old.uploaded_at,
    )
    new = NS(
        user_id=c.binding.user_ocid,
        fingerprint=candidate.fingerprint,
        lifecycle_state="ACTIVE",
        time_created=c.clock(),
    )
    if phase == "foreign":
        old.user_id = "ocid1.user.oc1..unrelated"
    first = [old, new] if phase == "retire" else [old]
    last = [new] if phase == "retire" else [old, new]
    c.identity.list_api_keys.side_effect = [NS(data=rows, headers={}) for rows in (first, last)]
    if phase == "foreign":
        with pytest.raises(ValueError, match="OCI_SIGNING_INVENTORY_SUBJECT_CHANGED"):
            c.provider.settled_inventory(authority, c.context, replacement, "upload")
        assert c.identity.list_api_keys.call_count == 1
    else:
        facts = c.provider.settled_inventory(authority, c.context, replacement, phase)
        assert len(facts.keys) == len(last)
        assert c.identity.list_api_keys.call_count == 2
    assert c.client.get_user.call_count == int(phase != "retire")
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# An uncertain staging response is reconciled by immutable operation token after a process restart.
def test_oci_engine_lost_stage_never_sends_a_second_version(monkeypatch):
    c = oci_rotation_case(monkeypatch)
    engine = SigningKeyRotationEngine(c.provider, c.provider, c.clock)
    saved = []

    # A real engine checkpoint has committed before the adapter can issue a Vault write.
    def checkpoint(value):
        saved.append(value)
        return True

    stage = c.vault.stage_version.side_effect

    # The mock server commits its exact immutable version before the response disappears.
    def lose_response(*args, **kwargs):
        stage(*args, **kwargs)
        raise TimeoutError()

    c.vault.stage_version.side_effect = lose_response
    with pytest.raises(TimeoutError):
        engine.step(SigningRotationState(old=c.old), c.context, checkpoint, Mock())
    held = saved[-1]
    assert held.stage_dispatched
    result = engine.step(held, c.context, checkpoint, Mock())
    assert result.phase == "upload" and result.candidate.secret_version == "3"
    c.vault.stage_version.assert_called_once()


# Valid private bytes cannot excuse a changed Vault binding, signer identity or grant boundary.
@pytest.mark.parametrize(
    "damage",
    ["secret", "generation", "fingerprint", "authority", "material", "client", "subject", "grants"],
)
def test_rotation_fails_closed_on_custody_and_identity_substitution(monkeypatch, damage):
    c = oci_rotation_case(monkeypatch)
    version = c.old.version
    material = c.provider.material(version)
    if damage == "secret":
        version = version.model_copy(
            update={"secret_reference": version.secret_reference + "other"}
        )
    elif damage == "generation":
        version = version.model_copy(update={"generation": 2})
    elif damage == "fingerprint":
        version = version.model_copy(update={"fingerprint": ":".join(["ff"] * 16)})
    elif damage == "authority":
        c.authorize.return_value = False
    elif damage == "material":
        material = SigningKeyMaterial(version, SecretStr("untrusted"), material.public_pem)
    elif damage in {"client", "subject", "grants"}:
        original = c.provider.clients

        # Preserve production key construction while changing exactly one independently read fact.
        def clients(value, context):
            users, request, grants = original(value, context)
            if damage == "client":
                users.client.base_client.signer = Mock()
            elif damage == "subject":
                users._binding = Mock(
                    return_value=c.binding.model_copy(update={"user_ocid": "ocid1.user.oc1..other"})
                )
            else:
                grants = grants[:1]
            return users, request, grants

        c.provider.clients = clients
    with pytest.raises(ValueError):
        if damage == "authority":
            c.provider.stage(c.old, c.context)
        elif damage in {"secret", "generation", "fingerprint"}:
            c.provider.material(version)
        else:
            c.provider.selected(material, c.context)
    c.vault.stage_version.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# Confirmed exact successors may promote only their old/genesis pointer, with no replayed mutation.
@pytest.mark.parametrize(
    "mode", ["success", "already", "foreign", "reconcile", "uncertain", "revoked"]
)
@pytest.mark.parametrize("legacy", [False, True])
def test_current_promotion_exact_anchor_and_one_dispatch(monkeypatch, mode, legacy):
    from otm.providers.read_backoff_oci import SigningPropagationPending
    from otm.secrets.vault_writer_oci import VaultMutationUncertain

    c = oci_rotation_case(monkeypatch)
    if legacy:
        prior = c.provider.stage(c.old, c.context)
        c.old = ManagedSigningKey(version=prior, provider_key_id="previous", uploaded_at=c.clock())
        c.context = c.context.model_copy(update={"operation_id": uuid4()})
    candidate = c.provider.stage(c.old, c.context)
    replacement = SigningKeyReplacement(old=c.old, candidate=candidate, context=c.context)
    expected = c.provider.reference(candidate)
    if mode == "already":
        c.vault.reference.return_value = expected
    elif mode == "foreign":
        c.vault.reference.return_value = expected.model_copy(update={"version_number": 99})
    if mode == "revoked":
        c.authorize.return_value = False

    # The synthetic Vault executes the real final authority callback before changing its pointer.
    def promote(reference, current, token, digest, *, before_send, **_options):
        before_send()
        if mode == "foreign":
            raise ValueError("CURRENT_VERSION_CHANGED")
        if mode == "uncertain":
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN")
        c.vault.reference.return_value = reference
        return reference

    c.vault.promote.side_effect = promote
    if mode in {"reconcile", "uncertain"}:
        with pytest.raises(SigningPropagationPending):
            c.provider.promote_rotation(
                replacement,
                proof_expires_at=c.clock() + timedelta(seconds=30),
                reconcile_only=mode == "reconcile",
            )
    elif mode in {"foreign", "revoked"}:
        with pytest.raises(ValueError):
            c.provider.promote_rotation(
                replacement, proof_expires_at=c.clock() + timedelta(seconds=30)
            )
    else:
        c.provider.promote_rotation(replacement, proof_expires_at=c.clock() + timedelta(seconds=30))
    if mode == "reconcile":
        c.vault.promote.assert_not_called()
    else:
        c.vault.promote.assert_called_once()
    count = c.vault.promote.call_count
    if mode != "foreign":
        c.vault.reference.return_value = expected
        c.provider.promote_rotation(
            replacement, proof_expires_at=c.clock() + timedelta(seconds=30), reconcile_only=True
        )
        assert c.vault.promote.call_count == count


# A dispatched CURRENT update permits temporary pointer-read recovery; preflight does not.
@pytest.mark.parametrize("reconcile_only", [False, True])
@pytest.mark.parametrize("status", [403, 429])
def test_current_reconciliation_transients_preserve_one_send(monkeypatch, reconcile_only, status):
    from otm.providers.read_backoff_oci import SigningPropagationPending

    c = oci_rotation_case(monkeypatch)
    candidate = c.provider.stage(c.old, c.context)
    replacement = SigningKeyReplacement(old=c.old, candidate=candidate, context=c.context)
    c.provider.authorize_read = Mock()
    endpoint = c.vault.reference if reconcile_only else c.vault.promote
    endpoint.side_effect = oci.exceptions.ServiceError(status, "Synthetic", {}, "synthetic")
    expected = (
        SigningPropagationPending
        if reconcile_only and status == 429
        else oci.exceptions.ServiceError
    )
    with pytest.raises(expected):
        c.provider.promote_rotation(
            replacement,
            proof_expires_at=c.clock() + timedelta(seconds=30),
            reconcile_only=reconcile_only,
        )
    assert c.vault.promote.call_count == int(not reconcile_only)


# Every candidate proof endpoint may independently lag signer propagation, without replaying writes.
@pytest.mark.parametrize(
    "endpoint",
    ["subject", "scope"],
)
@pytest.mark.parametrize("status", [401, 403, 404])
def test_candidate_proof_endpoint_auth_boundaries(monkeypatch, endpoint, status):
    from otm.providers.read_backoff_oci import SigningPropagationPending

    c = oci_rotation_case(monkeypatch)
    version = c.provider.stage(c.old, c.context)
    material = c.provider.material(version)
    c.provider.authorize_read = Mock()
    methods = {
        "subject": c.client.get_user,
        "scope": c.identity.get_domain,
        "scim_group": c.client.get_group,
        "native_group": c.identity.get_group,
        "role": c.client.get_app_role,
        "membership": c.identity.get_user_group_membership,
        "grant": c.client.get_grant,
        "policy": c.identity.list_policies,
    }
    method = methods[endpoint]
    method.side_effect = oci.exceptions.ServiceError(status, "Synthetic", {}, "synthetic")
    with pytest.raises(SigningPropagationPending if status == 401 else ValueError):
        c.provider.probe(material, c.context)
    method.assert_called_once()
    if status == 401:
        method.side_effect = None
        assert c.provider.probe(material, c.context).complete
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()
    c.vault.promote.assert_not_called()
    c.vault.stage_version.assert_called_once()


# Established inventory and mutation preflight never gain candidate-proof authentication recovery.
@pytest.mark.parametrize("action", ["inventory", "upload", "retire"])
def test_nonproof_401_stays_closed(monkeypatch, action):
    c = oci_rotation_case(monkeypatch)
    candidate = c.provider.material(c.provider.stage(c.old, c.context))
    old = c.provider.material(c.old.version)
    c.provider.authorize_read = Mock()
    c.client.get_user.side_effect = oci.exceptions.ServiceError(401, "Denied", {}, "synthetic")
    if action == "retire":
        c.provider.native_client = Mock(side_effect=ValueError("REFRESH_READ_UNVERIFIED"))
    if action == "inventory":
        with pytest.raises(ValueError, match="REFRESH_READ_UNVERIFIED"):
            c.provider.inventory(old, c.context)
    elif action == "upload":
        assert c.provider.upload(candidate, old, c.context).effect == "none"
    else:
        assert c.provider.retire(c.old, candidate, c.context).effect == "none"
    assert c.client.get_user.call_count == int(action != "retire")
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# Removed grant/policy audit endpoints cannot add calls or deny a focused native/domain proof.
@pytest.mark.parametrize(
    "endpoint", ["scim_group", "native_group", "role", "membership", "grant", "policy"]
)
def test_focused_proof_does_not_reaudit_administrator_assignments(monkeypatch, endpoint):
    c = oci_rotation_case(monkeypatch)
    material = c.provider.material(c.provider.stage(c.old, c.context))
    methods = {
        "scim_group": c.client.get_group,
        "native_group": c.identity.get_group,
        "role": c.client.get_app_role,
        "membership": c.identity.get_user_group_membership,
        "grant": c.client.get_grant,
        "policy": c.identity.list_policies,
    }
    methods[endpoint].side_effect = oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
    assert c.provider.probe(material, c.context).identity_domain_access
    methods[endpoint].assert_not_called()


# Local material/reference guards stop substitution before client construction or any child GET.
@pytest.mark.parametrize(
    "damage",
    [
        "private",
        "public",
        "fingerprint",
        "secret",
        "credential",
        "operation",
        "generation",
        "workspace",
    ],
)
def test_focused_proof_rejects_substituted_material_before_child_egress(monkeypatch, damage):
    c = oci_rotation_case(monkeypatch)
    material = c.provider.material(c.provider.stage(c.old, c.context))
    private, public, version = material.private_pem, material.public_pem, material.version
    if damage == "private":
        private = c.material.private_pem
    elif damage == "public":
        public = SecretStr(c.pem)
    else:
        field, value = {
            "fingerprint": ("fingerprint", ":".join(["ef"] * 16)),
            "secret": ("secret_reference", version.secret_reference + "x"),
            "credential": ("credential_id", uuid4()),
            "operation": ("created_operation_id", uuid4()),
            "generation": ("generation", 1),
            "workspace": ("target", version.target.model_copy(update={"workspace_id": "other"})),
        }[damage]
        version = version.model_copy(update={field: value})
    with pytest.raises(ValueError):
        c.provider.probe(SigningKeyMaterial(version, private, public), c.context)
    c.identity.get_domain.assert_not_called()
    c.client.get_user.assert_not_called()
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()


# Independently returned domain and subject bindings remain mandatory before an access proof passes.
@pytest.mark.parametrize("damage", ["domain", "subject", "inactive_subject"])
def test_focused_proof_rejects_wrong_domain_or_subject(monkeypatch, damage):
    c = oci_rotation_case(monkeypatch)
    material = c.provider.material(c.provider.stage(c.old, c.context))
    if damage == "domain":
        c.identity.get_domain.return_value.data.compartment_id = "ocid1.tenancy.oc1..other"
    elif damage == "subject":
        c.client.get_user.return_value.data.ocid = "ocid1.user.oc1..other"
    else:
        c.client.get_user.return_value.data.active = False
    with pytest.raises(ValueError):
        c.provider.probe(material, c.context)
    c.identity.get_domain.assert_called_once()
    assert c.client.get_user.call_count == int(damage != "domain")
    c.identity.upload_api_key.assert_not_called()
    c.identity.delete_api_key.assert_not_called()
