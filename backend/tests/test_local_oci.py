"""Exercise the isolated provider development boundary without live credentials."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest

from otm import local_oci
from otm.settings import ConfigurationError, load_settings

CONFIG = Path(__file__).resolve().parents[1] / "config/development-oci.application.toml"


# Refuse demo origins, organization reset, external SMTP, routable overrides and simulator data.
@pytest.mark.parametrize(
    ("section", "update"),
    [
        ("local_server", {"public_origin": "https://localhost:8445"}),
        ("local_server", {"public_origin": "https://127.0.0.1:8443"}),
        ("local_server", {"public_origin": "https://127.0.0.1:8444"}),
        ("local_server", {"organization_reset_enabled": True}),
        (
            "notifications",
            {"enabled": True, "smtp_host": "relay.example.test", "tls_mode": "starttls"},
        ),
        (
            "notifications",
            {"enabled": True, "username": "test", "password_secret_reference": "test"},
        ),
        ("testing", {"email_override": "developer@example.com"}),
        ("testing", {"email_override": None}),
        (None, {"provider_mode": "simulated", "oci": None}),
    ],
)
def test_oci_development_requires_isolation(section, update):
    settings = load_settings(CONFIG)
    if section:
        update = {section: getattr(settings, section).model_copy(update=update)}
    with pytest.raises(ValueError, match="ISOLATED_LOCAL_OCI_CONFIGURATION_REQUIRED"):
        local_oci.validate_local_oci(settings.model_copy(update=update))


# Allow an explicitly enabled unauthenticated capture transport on the isolated OCI origin.
def test_oci_development_allows_loopback_password_notices():
    settings = load_settings(CONFIG)
    notifications = settings.notifications.model_copy(update={"enabled": True, "smtp_port": 1027})
    local_oci.validate_local_oci(settings.model_copy(update={"notifications": notifications}))


# The private TOML round trip accepts one canonical UUID and rejects alternate spellings.
@pytest.mark.parametrize("canonical", [True, False])
def test_laptop_signing_qualification_loads_exact_operation(tmp_path, canonical):
    identifier = UUID("123e4567-e89b-12d3-a456-426614174000")
    value = str(identifier) if canonical else str(identifier).upper()
    file = tmp_path / "application.toml"
    source = CONFIG.read_text()
    file.write_text(
        source.replace(
            "[local_server]", f'[local_server]\noci_signing_qualification_operation = "{value}"', 1
        )
    )
    if canonical:
        assert load_settings(file).local_server.oci_signing_qualification_operation == identifier
    else:
        with pytest.raises(ConfigurationError):
            load_settings(file)


# Readiness uses the existing signer, checks the DB and verifies the exact returned OCI tenancy.
@pytest.mark.parametrize("matches", [True, False])
def test_readiness_checks_database_and_signed_tenancy(tmp_path, monkeypatch, matches):
    settings = load_settings(CONFIG)
    expected = settings.oci.tenancy_ocid
    signer = object()
    connection = Mock()
    engine = Mock(connect=Mock(return_value=nullcontext(connection)))
    tenancy = SimpleNamespace(id=expected if matches else "unrelated")
    client = Mock(get_tenancy=Mock(return_value=SimpleNamespace(data=tenancy)))
    client_factory = Mock(return_value=client)
    client_config = {"region": settings.oci.region, "key_file": str(tmp_path / "key")}
    identity = SimpleNamespace(signer=signer, client_config=client_config)
    monkeypatch.setattr(local_oci, "platform_identity", Mock(return_value=identity))
    monkeypatch.setattr(local_oci.oci.identity, "IdentityClient", client_factory)

    ready = local_oci.oci_readiness(settings, engine, tmp_path / "public")
    assert ready() is matches
    assert ready() is matches
    assert connection.execute.call_count == 2
    client.get_tenancy.assert_called_once_with(expected)
    assert client_factory.call_args.args == (client_config,)
    assert client_factory.call_args.kwargs["signer"] is signer
    assert client_factory.call_args.kwargs["log_requests"] is False


# Owner-only OCI credentials must also stay outside publicly served paths.
def test_oci_readiness_refuses_public_key(tmp_path, monkeypatch):
    settings = load_settings(CONFIG)
    key = tmp_path / "public/assets/key"
    identity = SimpleNamespace(client_config={"key_file": str(key)})
    monkeypatch.setattr(local_oci, "platform_identity", Mock(return_value=identity))
    with pytest.raises(ValueError, match="OCI_CREDENTIALS_CANNOT_BE_PUBLIC"):
        local_oci.oci_readiness(settings, Mock(), tmp_path / "public")


# A verified enrollment boot check replaces the broader tenancy readiness call.
def test_scoped_readiness_reuses_startup_enrollment_verification(tmp_path, monkeypatch):
    probe = Mock()
    monkeypatch.setattr(local_oci, "probe_tenancy", probe)
    engine = MagicMock()
    assert local_oci.oci_readiness(Mock(), engine, tmp_path, verified_enrollment=True)() is True
    engine.connect.assert_called_once()
    probe.assert_not_called()


# A missing signer marks readiness unavailable while local recovery can still start.
def test_missing_oci_signer_does_not_stop_laptop_start(tmp_path, monkeypatch):
    missing = Mock(side_effect=local_oci.OciAuthenticationUnavailable())
    monkeypatch.setattr(local_oci, "platform_identity", missing)
    ready = local_oci.oci_readiness(Mock(), MagicMock(), tmp_path)
    assert ready() is False


# Construct both read-only clients with the explicit platform signer and bounded retries.
def test_configured_discovery(monkeypatch):
    from datetime import UTC, datetime

    settings = load_settings(CONFIG)
    identity = SimpleNamespace(client_config={"region": "us-ashburn-1"}, signer=object())
    monkeypatch.setattr(local_oci, "platform_identity", lambda _: identity)
    clients = [Mock(), Mock()]
    factories = [Mock(return_value=value) for value in clients]
    monkeypatch.setattr(local_oci.oci.identity, "IdentityClient", factories[0])
    monkeypatch.setattr(
        local_oci.oci.tenant_manager_control_plane, "OrganizationClient", factories[1]
    )
    adapter = local_oci.configured_discovery(settings, lambda: datetime.now(UTC))
    assert adapter.identity is clients[0]
    assert adapter.organizations is clients[1]
    for factory in factories:
        assert factory.call_args.kwargs["signer"] is identity.signer
        assert factory.call_args.kwargs["timeout"] == (3, 8)
        assert factory.call_args.kwargs["log_requests"] is False
