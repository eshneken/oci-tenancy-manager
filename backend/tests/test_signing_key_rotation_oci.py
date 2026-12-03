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
    c.vault.material.side_effect = lambda ref: c.values[ref.version_number]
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
    def clients(material, context):
        signer = oci.signer.Signer(
            c.scope.tenancy_ocid,
            c.binding.user_ocid,
            material.version.fingerprint,
            None,
            private_key_content=material.private_pem.get_secret_value(),
        )
        c.identity.base_client.signer = c.client.base_client.signer = signer
        return c.writer, c.request, (a.group, a.role)

    c.provider = OciSigningKeys(
        c.vault,
        Mock(return_value=(a.credential, a.material_digest, a.material_created_at)),
        clients,
        c.authorize,
        c.clock,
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
    assert probe.complete and probe.root_configuration and probe.version == version
    facts = c.provider.inventory(material, c.context)
    assert facts.complete and facts.keys[0].fingerprint == version.fingerprint
    assert c.provider.retire(c.old, material, c.context).effect == "known"
    c.identity.delete_api_key.assert_called_once_with(
        c.binding.user_ocid, c.old.version.fingerprint, retry_strategy=ANY
    )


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
