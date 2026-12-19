"""Explicit API-key profiles and hosted identity are tested only with generated disposable keys."""

import os
from pathlib import Path
from unittest.mock import patch

import oci
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from otm import platform_auth as auth
from otm.oci_settings import OciSettings
from otm.secrets.contracts import VaultReadScope, VaultUnavailable
from otm.secrets.vault_oci import configured_vault_reader
from otm.settings import ApplicationSettings, load_settings

CONFIG = Path(__file__).resolve().parents[1] / "config"
TENANCY = "ocid1.tenancy.oc1..synthetic"
PRINCIPAL = "ocid1.user.oc1..synthetic"
REGION = "us-ashburn-1"
PROFILE = "ATLAS_DEV"


# Each fixture has owner-only local files and a generated key that is never logged or committed.
@pytest.fixture
def development(tmp_path, monkeypatch):
    monkeypatch.setenv("OCI_HEADER_PARSING_ERROR_MAX_RETRIES", "0")
    key = tmp_path / "api.pem"
    key.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key.chmod(0o600)
    config = tmp_path / "config"
    values = {
        "user": PRINCIPAL,
        "tenancy": TENANCY,
        "region": REGION,
        "fingerprint": ":".join(["ab"] * 16),
        "key_file": str(key),
    }
    config.write_text("[ATLAS_DEV]\n" + "\n".join(f"{k}={v}" for k, v in values.items()) + "\n")
    config.chmod(0o600)
    raw = load_settings(CONFIG / "application.toml").model_dump()
    raw.update(
        provider_mode="oci",
        testing={"email_override": "developer@example.test"},
        oci={
            "auth_method": "api_key_profile",
            "region": REGION,
            "tenancy_ocid": TENANCY,
            "config_file": str(config),
            "profile": PROFILE,
        },
    )
    return config, key, values, ApplicationSettings.model_validate(raw)


# A named API-key profile produces a real SDK signer without browser/OKE/file-default fallback.
def test_named_profile_constructs_real_signer(development):
    config, key, _, settings = development
    with patch.object(
        oci.auth.signers, "get_oke_workload_identity_resource_principal_signer"
    ) as oke:
        identity = auth.platform_identity(settings)
    assert isinstance(identity.signer, oci.signer.Signer)
    assert identity.signer.api_key == f"{TENANCY}/{PRINCIPAL}/" + ":".join(["ab"] * 16)
    assert identity.client_config["region"] == REGION
    assert identity.client_config["key_file"] == str(key)
    assert str(key) not in repr(identity) and str(config) not in repr(identity)
    assert "PRIVATE KEY" not in repr(identity.client_config)
    oke.assert_not_called()


# Refuse public custody independently of whether the named profile can create an SDK signer.
@pytest.mark.parametrize("managed_path", ["config", "key", "private"])
def test_local_public_profile_custody_is_rejected(development, managed_path):
    config, key, values, settings = development
    public = config.parent / "dist"
    public.mkdir()
    if managed_path == "config":
        public_config = public / config.name
        profile = settings.oci.model_copy(update={"config_file": str(public_config)})
    else:
        profile = settings.oci
    if managed_path == "key":
        values["key_file"] = str(public / key.name)
        config.write_text("[ATLAS_DEV]\n" + "\n".join(f"{k}={v}" for k, v in values.items()) + "\n")
    if managed_path == "private":
        auth.reject_public_oci_profile(profile, public)
    else:
        with pytest.raises(auth.PublicOciCredentialPath, match="OCI_CREDENTIALS_CANNOT_BE_PUBLIC"):
            auth.reject_public_oci_profile(profile, public)


# The same Vault reader accepts a real local signer; SDK client initialization performs no calls.
def test_named_profile_composes_real_vault_clients(development):
    _, _, _, settings = development
    scope = VaultReadScope(
        region=REGION,
        vault_ocid="ocid1.vault.oc1.iad.synthetic",
        compartment_ocid="ocid1.compartment.oc1..synthetic",
    )
    with patch.object(
        oci.base_client.BaseClient, "call_api", side_effect=AssertionError("NO_NETWORK")
    ):
        reader = configured_vault_reader(settings, scope)
    assert reader.metadata_client.base_client.signer is reader.bundle_client.base_client.signer
    assert isinstance(reader.metadata_client.base_client.signer, oci.signer.Signer)
    reader.metadata_client.base_client.session.close()
    reader.bundle_client.base_client.session.close()


# Local cloud use requires test routing, while location/auth mismatches never load credentials.
@pytest.mark.parametrize(
    "fault",
    [
        "missing_oci",
        "simulation_oci",
        "no_override",
        "local_oke",
        "hosted_api",
        "hosted_profile_fields",
    ],
)
def test_configuration_combinations(development, fault):
    raw = development[3].model_dump()
    if fault == "missing_oci":
        raw["oci"] = None
    elif fault == "simulation_oci":
        raw["provider_mode"] = "simulated"
    elif fault == "no_override":
        raw["testing"] = None
    elif fault == "local_oke":
        raw["oci"] = {
            "auth_method": "oke_workload_identity",
            "region": REGION,
            "tenancy_ocid": TENANCY,
        }
    elif fault == "hosted_api":
        raw["environment"] = "staging"
        raw["local_server"] = None
    else:
        raw["oci"]["auth_method"] = "oke_workload_identity"
    with pytest.raises(ValidationError):
        ApplicationSettings.model_validate(raw)


# Profile names and locations are explicit; DEFAULT and relative/CWD selection are not allowed.
@pytest.mark.parametrize(
    "field,value",
    [
        ("profile", None),
        ("profile", "DEFAULT"),
        ("profile", "default"),
        ("profile", "bad/name"),
        ("config_file", None),
        ("config_file", "relative/config"),
    ],
)
def test_profile_settings_require_explicit_selection(development, field, value):
    raw = development[3].oci.model_dump()
    raw[field] = value
    with pytest.raises(ValidationError):
        OciSettings.model_validate(raw)


# Existing simulator settings remain the default and never inspect ~/.oci/config.
def test_simulation_never_reads_credentials():
    settings = load_settings(CONFIG / "application.toml")
    with patch.object(auth, "private_text") as read:
        with pytest.raises(auth.OciAuthenticationUnavailable):
            auth.platform_identity(settings)
    read.assert_not_called()


# A complete named section must stand alone even when DEFAULT contains usable credentials.
@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "inherit",
        "session_token",
        "endpoint",
        "debug",
        "wrong_tenancy",
        "wrong_region",
        "wrong_user",
        "fingerprint",
        "invalid_toml_like_ini",
    ],
)
def test_bad_profiles_fail_closed(development, fault, capsys):
    config, _, values, settings = development
    values = dict(values)
    if fault == "missing":
        content = "[OTHER]\nregion=us-ashburn-1\n"
    elif fault == "inherit":
        content = (
            "[DEFAULT]\n" + "\n".join(f"{k}={v}" for k, v in values.items()) + "\n[ATLAS_DEV]\n"
        )
    elif fault == "invalid_toml_like_ini":
        content = "not a profile\n"
    else:
        updates = {
            "session_token": ("security_token_file", "/unused"),
            "endpoint": ("service_endpoint", "https://example.test"),
            "debug": ("log_requests", "true"),
            "wrong_tenancy": ("tenancy", TENANCY + "other"),
            "wrong_region": ("region", "us-phoenix-1"),
            "wrong_user": ("user", "bad"),
            "fingerprint": ("fingerprint", "bad"),
        }
        name, value = updates[fault]
        values[name] = value
        content = "[ATLAS_DEV]\n" + "\n".join(f"{k}={v}" for k, v in values.items())
    config.write_text(content)
    with patch.object(
        oci.auth.signers, "get_oke_workload_identity_resource_principal_signer"
    ) as oke:
        with pytest.raises(
            auth.OciAuthenticationUnavailable, match="^OCI_AUTHENTICATION_UNAVAILABLE$"
        ) as caught:
            auth.platform_identity(settings)
    assert caught.value.__suppress_context__
    assert capsys.readouterr() == ("", "")
    oke.assert_not_called()


# Private files cannot be shared, linked, special, oversized, absent or relative.
@pytest.mark.parametrize(
    "fault",
    [
        "permission",
        "symlink",
        "hardlink",
        "directory",
        "fifo",
        "oversized",
        "empty",
        "missing",
        "relative",
        "traversal",
    ],
)
def test_private_file_guards(tmp_path, fault):
    original = tmp_path / "original"
    original.write_text("synthetic test value")
    original.chmod(0o600)
    target = original
    if fault == "permission":
        original.chmod(0o644)
    elif fault == "symlink":
        target = tmp_path / "link"
        target.symlink_to(original)
    elif fault == "hardlink":
        os.link(original, tmp_path / "other")
    elif fault == "directory":
        target = tmp_path
    elif fault == "fifo":
        target = tmp_path / "fifo"
        os.mkfifo(target, 0o600)
    elif fault == "oversized":
        original.write_text("x" * 65537)
    elif fault == "empty":
        original.write_text("")
    elif fault == "missing":
        target = tmp_path / "absent"
    elif fault == "relative":
        target = Path("relative")
    elif fault == "traversal":
        target = tmp_path / ".." / tmp_path.name / "original"
    with pytest.raises((ValueError, OSError)):
        auth.private_text(str(target))


# OKE identity is selected only by hosted settings and still never reads a laptop config file.
def test_hosted_uses_oke_only(monkeypatch):
    raw = load_settings(CONFIG / "staging.application.toml").model_dump()
    raw.update(
        provider_mode="oci",
        oci={"auth_method": "oke_workload_identity", "region": REGION, "tenancy_ocid": TENANCY},
    )
    settings = ApplicationSettings.model_validate(raw)
    monkeypatch.setenv("OCI_RESOURCE_PRINCIPAL_REGION", REGION)
    with (
        patch.object(auth, "private_text") as read,
        patch.object(
            oci.auth.signers, "get_oke_workload_identity_resource_principal_signer"
        ) as signer,
    ):
        identity = auth.platform_identity(settings)
    assert identity.signer._delegate is signer.return_value
    assert identity.client_config == {"region": REGION}
    read.assert_not_called()


# Unknown SDK regions and hosted token-exchange failures normalize without another identity attempt.
@pytest.mark.parametrize("fault", ["region", "oke_failure", "oke_region"])
def test_hosted_auth_failure(monkeypatch, fault):
    raw = load_settings(CONFIG / "staging.application.toml").model_dump()
    raw.update(
        provider_mode="oci",
        oci={"auth_method": "oke_workload_identity", "region": REGION, "tenancy_ocid": TENANCY},
    )
    if fault == "region":
        raw["oci"]["region"] = "unknown-region-1"
    monkeypatch.setenv(
        "OCI_RESOURCE_PRINCIPAL_REGION", "us-phoenix-1" if fault == "oke_region" else REGION
    )
    with patch.object(
        oci.auth.signers,
        "get_oke_workload_identity_resource_principal_signer",
        side_effect=RuntimeError("private SDK body"),
    ):
        with pytest.raises(auth.OciAuthenticationUnavailable):
            auth.platform_identity(raw)


# Wrong-region Vault scope fails before private files are read or service clients are built.
def test_vault_scope_region_guard(development):
    scope = VaultReadScope(
        region="us-phoenix-1",
        vault_ocid="ocid1.vault.oc1.phx.synthetic",
        compartment_ocid="ocid1.compartment.oc1..synthetic",
    )
    with patch.object(auth, "private_text") as read:
        with pytest.raises(VaultUnavailable):
            configured_vault_reader(development[3], scope)
    read.assert_not_called()


# Existing simulator launchers fail before DB/cloud work when explicitly given a live OCI profile.
@pytest.mark.parametrize(
    "module_name,entry",
    [("otm.local_server", "create_local_application"), ("otm.local_worker", "run_worker")],
)
def test_simulator_launchers_do_not_accept_live_mode(development, monkeypatch, module_name, entry):
    import importlib

    module = importlib.import_module(module_name)
    monkeypatch.setenv("OTM_APPLICATION_CONFIG", str(development[0]))
    with (
        patch.object(module, "load_settings", return_value=development[3]),
        patch.object(module, "maintenance_engine") as database,
    ):
        with pytest.raises(
            ValueError,
            match=(
                "ISOLATED_LOCAL_OCI_CONFIGURATION_REQUIRED"
                if module_name == "otm.local_worker"
                else "LOCAL_OCI_SERVICE_COMPOSITION_PENDING"
            ),
        ):
            getattr(module, entry)()
    database.assert_not_called()


# Write clients reuse one explicit platform signer and cannot silently switch Vault region/profile.
@pytest.mark.parametrize("mismatch", [False, True])
def test_configured_vault_writer_scope(development, mismatch):
    from otm.secrets.vault_writer_oci import VaultWriteScope, configured_vault_writer

    scope = VaultWriteScope(
        region="us-phoenix-1" if mismatch else REGION,
        vault_ocid="ocid1.vault.oc1.iad.synthetic",
        key_ocid="ocid1.key.oc1..a",
        compartment_ocid="ocid1.compartment.oc1..synthetic",
    )
    with patch.object(
        oci.base_client.BaseClient, "call_api", side_effect=AssertionError("NO_NETWORK")
    ):
        if mismatch:
            with pytest.raises(VaultUnavailable):
                configured_vault_writer(development[3], scope)
            return
        writer = configured_vault_writer(development[3], scope)
    assert writer.metadata.base_client.signer is writer.bundles.base_client.signer
    assert isinstance(writer.metadata.base_client.signer, oci.signer.Signer)
    writer.metadata.base_client.session.close()
    writer.bundles.base_client.session.close()


# Child provisioning clients disable password-bearing request logging and use only the child key.
def test_child_identity_factory_binds_explicit_signer(development):
    from unittest.mock import Mock

    from test_onboarding_identity_oci import identity_case

    from otm.providers.onboarding_identity_oci import configured_child_identity_writer

    _, _, _, settings = development
    signer = auth.platform_identity(settings).signer
    c = identity_case()
    scope = c.scope.model_copy(update={"tenancy_ocid": TENANCY})
    c.identity.get_domain.return_value.data.compartment_id = TENANCY
    with (
        patch(
            "otm.providers.onboarding_identity_oci.configure_write_transport",
            side_effect=lambda client, *, retry_guard: client,
        ),
        patch.object(oci.identity, "IdentityClient", return_value=c.identity) as identity,
    ):
        with patch.object(
            oci.identity_domains, "IdentityDomainsClient", return_value=c.client
        ) as domains:
            writer = configured_child_identity_writer(
                scope,
                signer,
                REGION,
                Mock(),
                client_config=auth.platform_identity(settings).client_config,
            )
    assert writer.scope == scope
    for constructor in (identity, domains):
        options = constructor.call_args.kwargs
        assert options["signer"] is signer
        assert options["log_requests"] is False
        assert options["timeout"] == (5, 10)
        assert isinstance(options["retry_strategy"], oci.retry.NoneRetryStrategy)
    assert domains.call_args.kwargs["service_endpoint"] == c.client.base_client.endpoint


# Parent credentials and untrusted endpoints cannot construct a password-bearing child client.
@pytest.mark.parametrize("case", ["parent", "signer", "region", "endpoint"])
def test_child_identity_factory_rejects_unsafe_composition(development, case):
    from unittest.mock import Mock

    from test_onboarding_identity_oci import identity_case

    from otm.providers.onboarding_identity_oci import (
        ChildIdentityBlocked,
        configured_child_identity_writer,
    )

    _, _, _, settings = development
    signer = auth.platform_identity(settings).signer
    c = identity_case()
    scope, region = c.scope.model_copy(update={"tenancy_ocid": TENANCY}), REGION
    c.identity.get_domain.return_value.data.compartment_id = TENANCY
    if case == "parent":
        scope = c.scope
    elif case == "signer":
        signer = object()
    elif case == "region":
        region = "bad/region"
    else:
        c.identity.get_domain.return_value.data.url = "https://untrusted.example.test"
    with patch.object(oci.identity, "IdentityClient", return_value=c.identity):
        with patch.object(oci.identity_domains, "IdentityDomainsClient") as domains:
            with pytest.raises(ChildIdentityBlocked, match="CHILD_IDENTITY_STARTUP_FAILED"):
                configured_child_identity_writer(
                    scope,
                    signer,
                    region,
                    Mock(),
                    client_config=auth.platform_identity(settings).client_config,
                )
    domains.assert_not_called()


# Exercise pinned SDK constructors so mocked factories cannot hide API-key config requirements.
def test_child_identity_real_client_constructors_offline(development):
    from test_onboarding_identity_oci import identity_case

    from otm.providers.onboarding_identity_oci import configured_child_identity_writer

    _, _, _, settings = development
    identity = auth.platform_identity(settings)
    c = identity_case()
    scope = c.scope.model_copy(update={"tenancy_ocid": TENANCY})
    c.identity.get_domain.return_value.data.compartment_id = TENANCY
    # This exact method is the only network boundary used during construction and scope checks.
    with patch.object(
        oci.identity.IdentityClient, "get_domain", return_value=c.identity.get_domain.return_value
    ):
        writer = configured_child_identity_writer(
            scope, identity.signer, REGION, lambda: c.mail, client_config=identity.client_config
        )
    assert isinstance(writer.identity, oci.identity.IdentityClient)
    assert isinstance(writer.client, oci.identity_domains.IdentityDomainsClient)
    assert writer.client.base_client.endpoint == c.client.base_client.endpoint


# Only the opted-in new signer's first native domain 401 escapes as pending, never 403.
@pytest.mark.parametrize("status,pending", [(401, True), (403, True), (401, False)])
def test_candidate_first_domain_pending_is_narrow(development, monkeypatch, status, pending):
    from unittest.mock import Mock

    from test_onboarding_identity_oci import identity_case

    from otm.providers.onboarding_identity_oci import (
        ChildIdentityBlocked,
        configured_child_identity_writer,
    )
    from otm.providers.read_backoff_oci import SigningPropagationPending

    _, _, _, settings = development
    selected = auth.platform_identity(settings)
    c = identity_case()
    scope = c.scope.model_copy(update={"tenancy_ocid": TENANCY})
    c.identity.get_domain.side_effect = oci.exceptions.ServiceError(
        status, "Denied", {}, "synthetic"
    )
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _: None)
    with (
        patch(
            "otm.providers.onboarding_identity_oci.configure_write_transport",
            side_effect=lambda client, *, retry_guard: client,
        ),
        patch.object(oci.identity, "IdentityClient", return_value=c.identity),
        patch.object(oci.identity_domains, "IdentityDomainsClient") as domains,
    ):
        expected = SigningPropagationPending if pending and status == 401 else ChildIdentityBlocked
        with pytest.raises(expected):
            configured_child_identity_writer(
                scope,
                selected.signer,
                REGION,
                Mock(),
                client_config=selected.client_config,
                read_guard=Mock(),
                candidate_auth_pending=pending,
            )
    assert c.identity.get_domain.call_count == (1 if pending else 4)
    domains.assert_not_called()


# Use the pinned SDK lifetime decision across a simulated idle interval and shared clients.
def test_workload_renewal_before_concurrent_signing():
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    from oci.auth.security_token_container import SecurityTokenContainer

    delegate = Mock(spec=oci.auth.signers.OkeWorkloadIdentityResourcePrincipalSigner)
    delegate.get_security_token.side_effect = lambda: (
        oci.auth.signers.OkeWorkloadIdentityResourcePrincipalSigner.get_security_token(delegate)
    )
    token = object.__new__(SecurityTokenContainer)
    token.jwt = {"iat": 0, "exp": 43200}
    initial, renewed = object(), object()
    token.security_token = initial
    delegate.security_token = token
    delegate.api_key = initial

    # Simulate only the proxy exchange, keeping SDK cache selection and wrapper locking real.
    def renew():
        token.jwt = {"iat": 50000, "exp": 93200}
        token.security_token = renewed
        delegate.api_key = renewed
        return token.security_token

    delegate._refresh_security_token_inner.side_effect = renew
    delegate.side_effect = lambda request, enforce_content_headers: (
        delegate.api_key,
        enforce_content_headers,
    )
    signer = auth.RenewingWorkloadSigner(delegate)
    with patch("time.time", return_value=100):
        assert signer.without_content_headers(object()) == (initial, False)
        delegate._refresh_security_token_inner.assert_not_called()
    with patch("time.time", return_value=50000), ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(signer, range(12))) == [(renewed, True)] * 12
    assert signer.api_key is renewed
    delegate._refresh_security_token_inner.assert_called_once()
    assert delegate.get_security_token.call_count == 13


# Refuse stale signatures on renewal failure and let the next independent request recover.
@pytest.mark.parametrize(
    "error", [TimeoutError("private"), oci.exceptions.ServiceError(429, "limit", {}, "private")]
)
def test_workload_renewal_failure_stops_before_signing(error):
    from unittest.mock import Mock

    from otm.providers.read_backoff_oci import retry_refresh_read

    delegate = Mock()
    delegate.get_security_token.side_effect = [error, "fresh"]
    signer = auth.RenewingWorkloadSigner(delegate)
    with pytest.raises(auth.OciAuthenticationUnavailable, match="^OCI_AUTHENTICATION_UNAVAILABLE$"):
        retry_refresh_read(lambda: signer(object()), lambda: None, delays=(0, 0, 0))
    delegate.get_security_token.assert_called_once()
    delegate.assert_not_called()
    signer(object())
    delegate.assert_called_once()
