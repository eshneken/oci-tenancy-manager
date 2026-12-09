"""Real OCI password capabilities preserve immutable Vault versions and exact recovery subjects."""

from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_onboarding_password_oci import password_case
from test_recovery_password_install_oci import install_case

from otm.providers.onboarding_password_oci import PASSWORD_STATE
from otm.providers.recovery_password import PasswordLocation, PasswordMaterial, PasswordVersion
from otm.providers.recovery_password_oci import OciRecoveryPasswords
from otm.providers.required_user_contracts import RequiredUserReadContext, RequiredUserTarget


# The approved OCI path verifies installation metadata without sending any password login request.
@pytest.mark.parametrize("damage", [None, "stamp", "revision", "missing", "authority", "digest"])
def test_oci_installed_rotation_uses_durable_receipt_without_authentication(damage):
    c = rotation_case(install=True)
    receipts = []
    c.provider.record_installation = lambda context, version, receipt: receipts.append(receipt)
    c.provider.read_installation = lambda context, version: receipts[-1]
    assert c.provider.change(c.material, c.context).effect == "known"
    assert len(receipts) == 2 and receipts[0].revision is None
    assert receipts[-1].revision == "installed-version" and receipts[-1].password_set_at is not None
    if damage == "stamp":
        c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = "2026-11-30T00:00:01Z"
    elif damage == "revision":
        c.state["meta"]["version"] = "externally-modified"
    elif damage == "missing":
        receipts[-1] = receipts[-1].model_copy(update={"revision": None})
    elif damage == "authority":
        c.authorize.return_value = False
    elif damage == "digest":
        receipts[-1] = receipts[-1].model_copy(update={"material_digest": "0" * 64})
    assert c.provider.verify(c.material, c.context) is (damage is None)
    assert all(
        "Authenticator" not in args.args[0] for args in c.client.base_client.call_api.call_args_list
    )
    assert len(c.puts) == 1


# Failing durable ACK storage cannot publish or disclose a candidate whose child write may exist.
def test_oci_rotation_lost_installation_journal_remains_unknown():
    c = rotation_case(install=True)
    c.provider.record_installation = Mock(side_effect=RuntimeError("synthetic journal outage"))
    c.provider.read_installation = Mock()
    assert c.provider.change(c.material, c.context).effect == "unknown"
    c.provider.read_installation.assert_not_called()
    c.vault.promote.assert_not_called()


# Real typed inputs and SDK-shaped isolated transports replace any live account or secret.
def rotation_case(*, install=False):
    c = install_case() if install else password_case()
    c.location = PasswordLocation(
        credential_id=c.inputs.credential.binding.credential_id,
        secret_reference=c.inputs.credential.secret_ocid,
        target=RequiredUserTarget(
            workspace_id=c.request.workspace_id,
            tenancy_id=uuid4(),
            purpose="recovery",
            subject_binding_id=uuid4(),
            binding_generation=1,
            identity_domain_binding_id=uuid4(),
            domain_ocid=c.scope.domain_ocid,
            scim_resource_id=c.subject.scim_id,
            provider_ocid=c.subject.user_ocid,
            user_name=c.subject.user_name,
            organization_id="synthetic-org",
            parent_tenancy_ocid=c.scope.parent_tenancy_ocid,
            tenancy_ocid=c.scope.tenancy_ocid,
        ),
    )
    c.version = PasswordVersion(
        location=c.location, version="1", operation_id=c.request.operation_id
    )
    c.context = RequiredUserReadContext(
        workspace_id=c.request.workspace_id,
        operation_id=c.version.operation_id,
        step_key="recovery_password:" + str(c.location.credential_id),
        attempt_id=uuid4(),
        intent_revision=1,
        execution_generation=1,
        connection_id=uuid4(),
        connection_revision=1,
    )
    c.genesis = Mock(return_value=(c.version, c.request))
    c.resolve = Mock(return_value=(c.writer, c.subject))
    c.vault.reference.return_value = c.inputs.credential
    c.vault.created_reference.return_value = c.inputs.credential
    c.expected, c.authorize = Mock(return_value="1"), Mock(return_value=True)
    c.provider = OciRecoveryPasswords(
        c.vault,
        c.genesis,
        c.resolve,
        c.clock,
        expected_current=c.expected,
        authorize_change=c.authorize,
    )
    c.material = PasswordMaterial(reference=c.version, password=c.password)
    return c


# CURRENT resolution never falls back to the database's old locator or generates a new password.
@pytest.mark.parametrize("newer", [False, True])
@pytest.mark.parametrize("guarded", [False, True])
def test_oci_current_selects_actual_vault_version(newer, guarded):
    c = rotation_case()
    if newer:
        token = uuid4()
        c.vault.reference.return_value = c.inputs.credential.model_copy(
            update={"version_number": 2}
        )
        c.vault.metadata.get_secret_version.return_value = NS(
            data=NS(
                name=str(token),
                secret_id=c.location.secret_reference,
                version_number=2,
                time_of_deletion=None,
                stages=["CURRENT"],
            )
        )
    guard = Mock()
    options = {"read_guard": guard} if guarded else {}
    material = c.provider.current(c.location, **options)
    assert material.password is c.password
    assert material.reference.version == ("2" if newer else "1")
    assert material.reference.operation_id == (token if newer else c.request.operation_id)
    c.vault.material.assert_called_once_with(c.vault.reference.return_value, **options)
    c.vault.stage_version.assert_not_called()
    c.vault.create.assert_not_called()


# The due worker reuses guarded clients and independently confirms its acknowledged exact PUT.
@pytest.mark.parametrize("damage", [None, "changed_digest"])
def test_due_password_acknowledgment_and_readback_are_separate(damage):
    c = rotation_case(install=True)
    guard, claim = Mock(), Mock()
    c.provider.record_installation = Mock()
    c.provider.read_installation = Mock()
    prepared = c.provider.target(c.material, c.context, read_guard=guard)
    assert (
        c.provider.change(
            c.material, c.context, claim=claim, read_guard=guard, prepared=prepared
        ).effect
        == "known"
    )
    c.provider.record_installation.assert_called_once()
    receipt = c.provider.record_installation.call_args.args[2]
    assert receipt.revision is None
    if damage:
        receipt = receipt.model_copy(update={"material_digest": "0" * 64})
    c.provider.read_installation.return_value = receipt
    if damage:
        with pytest.raises(ValueError, match="OCI_RECOVERY_RECEIPT_CHANGED"):
            c.provider.confirm_installation(c.material, c.context, guard, prepared=prepared)
    else:
        c.provider.confirm_installation(c.material, c.context, guard, prepared=prepared)
        saved = c.provider.record_installation.call_args.args[2]
        assert saved.revision is not None and saved.password_set_at is not None
        c.provider.read_installation.return_value = saved
        c.provider.confirm_installation(c.material, c.context, guard, prepared=prepared)
    c.resolve.assert_called_once_with(c.location.target, c.context, read_guard=guard)
    claim.assert_called_once()
    assert len(c.puts) == 1


# Unknown CURRENT metadata remains unavailable rather than silently choosing the old known value.
@pytest.mark.parametrize("damage", ["genesis", "token", "secret", "version", "deleted", "stage"])
def test_oci_current_rejects_untrusted_metadata(damage):
    c = rotation_case()
    c.vault.reference.return_value = c.inputs.credential.model_copy(update={"version_number": 2})
    metadata = NS(
        name=str(uuid4()),
        secret_id=c.location.secret_reference,
        version_number=2,
        time_of_deletion=None,
        stages=["CURRENT"],
    )
    if damage == "genesis":
        c.genesis.return_value = (
            c.version.model_copy(
                update={"location": c.location.model_copy(update={"credential_id": uuid4()})}
            ),
            c.request,
        )
    elif damage == "token":
        metadata.name = "not-an-operation"
    elif damage == "secret":
        metadata.secret_id = c.inputs.credential.secret_ocid + "other"
    elif damage == "version":
        metadata.version_number = 3
    elif damage == "deleted":
        metadata.time_of_deletion = c.clock()
    else:
        metadata.stages = ["PENDING"]
    c.vault.metadata.get_secret_version.return_value = NS(data=metadata)
    with pytest.raises(ValueError):
        c.provider.current(c.location)
    c.vault.material.assert_not_called()


# Staging reuses only its exact token; a new candidate is PENDING and never resets the child.
@pytest.mark.parametrize("existing", [False, True])
def test_oci_rotation_stages_or_recovers_exact_version(existing):
    c = rotation_case()
    token = uuid4()
    reference = c.inputs.credential.model_copy(update={"version_number": 2})
    c.vault.find_version.return_value = reference if existing else None
    c.vault.stage_version.return_value = reference
    candidate = c.provider.stage(c.location, token)
    assert candidate.version == "2" and candidate.operation_id == token
    assert candidate.location == c.location
    assert c.vault.stage_version.call_count == (0 if existing else 1)
    if not existing:
        value = c.vault.stage_version.call_args.args[1].get_secret_value()
        assert len(value) == 32 and c.subject.user_name not in value
        assert value not in candidate.model_dump_json()
    c.vault.promote.assert_not_called()
    c.client.base_client.call_api.assert_not_called()


# A mismatched/old allocation cannot be repurposed as a newly staged child password.
@pytest.mark.parametrize("damage", ["token", "binding", "secret", "version"])
def test_oci_rotation_rejects_changed_candidate(damage):
    c = rotation_case()
    token = uuid4()
    reference = c.inputs.credential.model_copy(update={"version_number": 2})
    if damage == "token":
        token = str(token)
    elif damage == "binding":
        reference = reference.model_copy(
            update={"binding": reference.binding.model_copy(update={"credential_id": uuid4()})}
        )
    elif damage == "secret":
        reference = reference.model_copy(
            update={"secret_ocid": c.inputs.credential.secret_ocid + "other"}
        )
    else:
        reference = reference.model_copy(update={"version_number": 1})
    c.vault.find_version.return_value = reference
    with pytest.raises(ValueError):
        c.provider.stage(c.location, token)
    c.vault.stage_version.assert_not_called()


# Public locators require canonical immutable positive decimal versions and allocated OCI custody.
@pytest.mark.parametrize("number", ["0", "01", "-1", "CURRENT"])
def test_oci_rotation_rejects_noncanonical_locators(number):
    c = rotation_case()
    with pytest.raises(ValueError):
        c.provider.reference(c.version.model_copy(update={"version": number}))
    with pytest.raises(ValueError):
        c.provider.binding(c.location.model_copy(update={"secret_reference": None}))


# Promotion carries the frozen CURRENT, candidate hash and operation token to the CAS writer.
def test_oci_rotation_promotes_only_exact_verified_candidate():
    import hashlib

    c = rotation_case()
    candidate = c.version.model_copy(update={"version": "2", "operation_id": uuid4()})
    c.provider.promote(candidate, "1")
    c.vault.promote.assert_called_once_with(
        c.provider.reference(candidate),
        c.inputs.credential,
        candidate.operation_id,
        hashlib.sha256(c.password.get_secret_value().encode()).hexdigest(),
    )
    with pytest.raises(ValueError):
        c.provider.promote(candidate, None)


# Actual typed setter input reaches only the exact recovery GUID with no account/group creation.
def test_oci_rotation_changes_exact_user_and_preserves_other_resources():
    c = rotation_case(install=True)
    assert c.provider.change(c.material, c.context).effect == "known"
    assert len(c.puts) == 1 and c.puts[0][0].endswith(c.subject.scim_id)
    c.client.create_user.assert_not_called()
    c.client.create_group.assert_not_called()
    c.identity.delete_user.assert_not_called()
    c.vault.promote.assert_not_called()


# Verify the exact password after installation and CURRENT promotion, without repeating a reset.
@pytest.mark.parametrize("deny", [False, True])
def test_oci_rotation_verifies_exact_candidate_without_reset(deny):
    c = rotation_case()
    if deny:
        c.auth.status = 401
    assert c.provider.verify(c.material, c.context) is not deny
    assert [method for _, method, _ in c.calls].count("POST") == 1
    assert not any(method == "PUT" for _, method, _ in c.calls)
    c.vault.promote.assert_not_called()


# Failure before egress is distinct from an ambiguous password PUT; neither silently retries it.
@pytest.mark.parametrize("sent", [False, True])
def test_oci_password_change_preserves_effect_knowledge(sent):
    c = rotation_case(install=True)
    original = c.client.base_client.call_api.side_effect

    # Fail the selected boundary once; no hidden SDK or provider-level retry is acceptable.
    def call(path, method, **kwargs):
        if method == ("PUT" if sent else "GET"):
            raise TimeoutError()
        return original(path, method, **kwargs)

    c.client.base_client.call_api.side_effect = call
    assert c.provider.change(c.material, c.context).effect == ("unknown" if sent else "none")
    assert sum(x.args[1] == "PUT" for x in c.client.base_client.call_api.call_args_list) == int(
        sent
    )


# Machine/context/user identity mismatches cannot authorize a reset or even a password probe.
@pytest.mark.parametrize("damage", ["workspace", "request", "name", "subject", "scope", "marker"])
def test_oci_password_target_rejects_unrelated_identity(damage):
    c = rotation_case()
    if damage == "workspace":
        c.context = c.context.model_copy(update={"workspace_id": "other"})
    elif damage == "request":
        c.genesis.return_value = (c.version, c.request.model_copy(update={"purpose": "owner"}))
    elif damage == "name":
        c.genesis.return_value = (c.version, c.request.model_copy(update={"user_name": "other"}))
    elif damage == "subject":
        c.resolve.return_value = (
            c.writer,
            c.subject.model_copy(update={"user_ocid": "ocid1.user.oc1..other"}),
        )
    elif damage == "scope":
        c.writer.scope = c.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..other"})
    else:
        c.resolve.return_value = (c.writer, c.subject.model_copy(update={"external_id": "other"}))
    assert c.provider.change(c.material, c.context).effect == "none"
    assert c.provider.verify(c.material, c.context) is False
    c.client.base_client.call_api.assert_not_called()


# The final pointer/authority check runs after provider preflight and blocks a stale child reset.
@pytest.mark.parametrize("damage", ["pointer", "authority", "missing_guard", "token", "operation"])
def test_final_oci_password_boundary_blocks_stale_or_unowned_candidate(damage):
    c = rotation_case(install=True)
    if damage == "pointer":
        c.expected.return_value = "2"
    elif damage == "authority":
        c.authorize.return_value = False
    elif damage == "missing_guard":
        c.provider.authorize_change = None
    elif damage == "token":
        c.vault.created_reference.return_value = c.inputs.credential.model_copy(
            update={"version_number": 2}
        )
    else:
        c.context = c.context.model_copy(update={"operation_id": uuid4()})
    assert c.provider.change(c.material, c.context).effect == "none"
    assert not c.puts


# A password reset spanning successful authentication cannot produce a fresh verification result.
def test_oci_password_verification_rechecks_stamp_after_authentication():
    from otm.providers.onboarding_password_oci import PASSWORD_STATE

    c = rotation_case()
    original = c.client.base_client.call_api.side_effect
    post = False

    # Change only after the POST and its built-in GET; the extra final GET must detect the drift.
    def call(path, method, **kwargs):
        nonlocal post
        if method == "POST":
            post = True
        elif post:
            c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = "2026-11-30T00:00:00Z"
        return original(path, method, **kwargs)

    c.client.base_client.call_api.side_effect = call
    assert c.provider.verify(c.material, c.context) is False
    assert [method for _, method, _ in c.calls].count("POST") == 1


# A revoked rotation claim cannot consume an authentication attempt even when earlier reads pass.
def test_oci_password_probe_rechecks_authority_immediately_before_post():
    c = rotation_case()
    c.authorize.return_value = False
    assert c.provider.verify(c.material, c.context) is False
    assert not any(method == "POST" for _, method, _ in c.calls)


# Rotation retains the original authenticated name/reference, even if a later tenancy label differs.
@pytest.mark.parametrize("damage", [None, "workspace", "credential", "purpose", "secret"])
def test_named_recovery_rotation_resolves_exact_original_secret_binding(damage):
    c = rotation_case()
    binding = c.inputs.credential.binding.model_copy(update={"tenancy_name": "originaltenancy"})
    original = c.inputs.credential.model_copy(update={"binding": binding})
    if damage in {"workspace", "credential", "purpose"}:
        field, value = {
            "workspace": ("workspace_id", "other"),
            "credential": ("credential_id", uuid4()),
            "purpose": ("purpose", "automation-key"),
        }[damage]
        original = original.model_copy(
            update={"binding": binding.model_copy(update={field: value})}
        )
    elif damage == "secret":
        original = original.model_copy(update={"secret_ocid": original.secret_ocid + "other"})
    c.provider.binding_resolver = Mock(return_value=original)
    if damage:
        with pytest.raises(ValueError, match="OCI_RECOVERY_GENESIS_CHANGED"):
            c.provider.reference(c.version)
    else:
        reference = c.provider.reference(c.version)
        assert reference.binding.name == "otm-recovery-password-originaltenancy"
        assert reference.secret_ocid == c.location.secret_reference
    c.vault.create.assert_not_called()


# Omitting named genesis cannot trigger a name-based fallback or leak the named secret's material.
def test_named_recovery_without_original_binding_fails_before_material_read():
    from test_vault_writer_oci import writer_case

    from otm.secrets.contracts import VaultUnavailable
    from otm.secrets.vault_writer_oci import SecretBinding

    c = rotation_case()
    v = writer_case()
    binding = SecretBinding(
        workspace_id=c.location.target.workspace_id,
        credential_id=c.location.credential_id,
        purpose="recovery-password",
        tenancy_name="originaltenancy",
    )
    v.secret.secret_name = binding.name
    v.secret.freeform_tags = {"otm-binding": binding.marker}
    c.provider.vault = v.writer
    with pytest.raises(VaultUnavailable):
        c.provider.current(c.location)
    v.bundles.get_secret_bundle.assert_not_called()
    v.metadata.create_secret.assert_not_called()
    v.metadata.update_secret.assert_not_called()
