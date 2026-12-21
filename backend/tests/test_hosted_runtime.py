"""Hosted startup rejects unsafe dependencies and keeps health, auth and job lifecycle separate."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from otm import hosted_database as database
from otm import hosted_runtime as runtime
from otm.app import create_app
from otm.email_policy import EmailPolicyBlocked, MailPolicy
from otm.notifications.runtime import compose_notifications
from otm.providers.email_contacts import activation_address, identity_contacts
from otm.settings import ApplicationSettings, load_settings

MFA_FIXTURE = "ocid1.vaultsecret.oc1.iad.syntheticmfa"
CONFIG = Path(__file__).resolve().parents[1] / "config"


# These synthetic release inputs reuse strict hosted policies and explicit local-recovery identity.
@pytest.fixture
def hosted(tmp_path):
    path = tmp_path / "application.toml"
    path.write_text(
        (CONFIG / "staging.application.toml").read_text()
        + '\n[recovery_console]\nallowed_cidrs=["198.51.100.0/24"]\n'
    )
    settings = load_settings(path).model_copy(
        update={"local_auth": load_settings(CONFIG / "application.toml").local_auth}
    )
    frontend = tmp_path / "public"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "branding-assets").mkdir()
    (frontend / "branding-assets" / "forge-hammer.png").write_bytes(b"synthetic raster fixture")
    (frontend / "index.html").write_text("<html>synthetic hosted shell</html>")
    engine = MagicMock()
    engine.get_execution_options.return_value = {"otm_hosted_role": "api"}
    engine.url = make_url("postgresql+psycopg://runtime:synthetic@db.example.test:5432/otm")
    return SimpleNamespace(settings=settings, path=path, engine=engine, frontend=frontend)


# Hosted settings never enable loopback public serving, a local profile or mismatched email origin.
@pytest.mark.parametrize(
    "fault",
    [
        "environment",
        "absent",
        "localhost",
        "loopback",
        "unspecified",
        "proxy",
        "pool",
        "grace",
        "local",
    ],
)
def test_hosted_settings_reject_bad_profiles(hosted, fault):
    settings = hosted.settings
    if fault == "environment":
        environment = "production"
    else:
        environment = "staging"
        raw = settings.model_dump()
        if fault == "absent":
            raw["hosted"] = None
        elif fault in {"localhost", "loopback", "unspecified"}:
            raw["hosted"]["public_origin"] = {
                "localhost": "https://localhost:8443",
                "loopback": "https://127.0.0.2:8443",
                "unspecified": "https://0.0.0.0:8443",
            }[fault]
            raw["notifications"]["application_origin"] = raw["hosted"]["public_origin"]
        elif fault == "proxy":
            raw["hosted"]["trusted_proxy_cidrs"] = ["0.0.0.0/0"]
        elif fault == "pool":
            raw["hosted"]["database_pool_size"] = 17
        elif fault == "grace":
            raw["hosted"]["worker_shutdown_seconds"] = 300
        else:
            raw["environment"] = "local"
        settings = raw
    with pytest.raises(ValueError):
        database.hosted_settings(settings, environment)


# Pool construction always preserves explicit verified TLS, role markers and bounded connection use.
@pytest.mark.parametrize("role", ["api", "worker", "migration"])
def test_hosted_pool_contract(tmp_path, role):
    ca = tmp_path / "ca.crt"
    ca.write_text("synthetic certificate fixture")
    with (
        patch.object(database.ssl, "create_default_context") as context,
        patch.object(database, "create_engine") as factory,
    ):
        database.hosted_engine(
            "postgresql+psycopg://runtime:synthetic@db.example.test:5432/otm", str(ca), role=role
        )
    context.assert_called_once_with(cafile=str(ca))
    options = factory.call_args.kwargs
    assert options["connect_args"]["sslmode"] == "verify-full"
    assert options["connect_args"]["sslrootcert"] == str(ca)
    assert (
        options["pool_timeout"] == 1 and options["max_overflow"] == 0 and options["hide_parameters"]
    )
    assert options["pool_size"] == (1 if role == "migration" else 2)
    factory.return_value.execution_options.assert_called_once_with(otm_hosted_role=role)


# Remote startup never inherits local TLS exceptions, environment redirects or libpq URL overrides.
@pytest.mark.parametrize(
    "fault",
    [
        "ip",
        "localhost",
        "suffix",
        "bare",
        "invalid",
        "ca",
        "relative",
        "empty",
        "large",
        "role",
        "pool",
        "bool",
        "query",
        "env",
    ],
)
def test_hosted_pool_denials(tmp_path, monkeypatch, fault):
    ca = tmp_path / "ca.crt"
    ca.write_text("synthetic certificate fixture")
    host, role, pool = "db.example.test", "api", 2
    suffix = ""
    if fault in {"ip", "localhost", "suffix", "bare", "invalid"}:
        host = {
            "ip": "127.0.0.2",
            "localhost": "localhost",
            "suffix": "db.localhost",
            "bare": "database",
            "invalid": "db_bad.example.test",
        }[fault]
    elif fault == "ca":
        ca = None
    elif fault == "relative":
        ca = Path("relative-ca.crt")
    elif fault == "empty":
        ca.write_text("")
    elif fault == "large":
        ca.write_bytes(b"x" * 1048577)
    elif fault == "role":
        role = "operator"
    elif fault in {"pool", "bool"}:
        pool = 0 if fault == "pool" else True
    elif fault == "query":
        suffix = "?sslmode=disable"
    elif fault == "env":
        monkeypatch.setenv("PGHOSTADDR", "another.example.test")
    with patch.object(database, "create_engine") as factory, pytest.raises((ValueError, OSError)):
        database.hosted_engine(
            f"postgresql+psycopg://runtime:synthetic@{host}:5432/otm{suffix}",
            str(ca) if ca else None,
            role=role,
            pool_size=pool,
        )
    factory.assert_not_called()


# Schema/current-role/TLS observations all matter; raw driver exceptions cannot leak through health.
@pytest.mark.parametrize("fault", [None, "schema", "role", "tls", "missing", "error"])
def test_bounded_database_readiness(fault):
    engine, connection = MagicMock(), MagicMock()
    engine.begin.return_value = nullcontext(connection)
    row = {"schema_current": True, "safe_role": True, "transport_secure": True}
    if fault in {"schema", "role", "tls"}:
        row[{"schema": "schema_current", "role": "safe_role", "tls": "transport_secure"}[fault]] = (
            False
        )
    connection.execute.return_value.mappings.return_value.one_or_none.return_value = (
        None if fault == "missing" else row
    )
    if fault == "error":
        connection.execute.side_effect = RuntimeError("private DB details")
    assert database.database_ready(engine) is (fault is None)
    assert (
        connection.exec_driver_sql.call_args_list[0].args[0]
        == "SET LOCAL statement_timeout='1000ms'"
    )
    assert connection.exec_driver_sql.call_args_list[1].args[0] == "SET LOCAL lock_timeout='1000ms'"


# Runtime role denial and a concurrent migrator stop before Alembic can issue any schema changes.
@pytest.mark.parametrize("fault", [None, "role", "lock"])
def test_migration_admission_and_connection(fault):
    engine, connection = MagicMock(), MagicMock()
    engine.begin.return_value = nullcontext(connection)
    connection.scalar.side_effect = [fault != "role", fault != "lock"]
    with patch.object(database.command, "upgrade") as upgrade:
        if fault:
            with pytest.raises(ValueError):
                database.migrate_database(engine)
            upgrade.assert_not_called()
        else:
            revision = database.migrate_database(engine)
            config, target = upgrade.call_args.args
            assert config.attributes["connection"] is connection and target == "head" and revision


# Missing installed/source migration assets fail rather than reading a CWD or operator override.
def test_migration_assets_required():
    with (
        patch.object(Path, "is_file", return_value=False),
        pytest.raises(ValueError, match="HOSTED_MIGRATION_ASSETS_UNAVAILABLE"),
    ):
        database.migration_configuration()


# An unset/failing readiness dependency is503; it never changes process liveness.
@pytest.mark.parametrize("fault", ["absent", "false", "exception"])
def test_process_health_is_independent(fault):
    callback = None if fault == "absent" else Mock(return_value=False)
    if fault == "exception":
        callback.side_effect = RuntimeError("private DB details")
    with TestClient(create_app(readiness=callback)) as client:
        response = client.get("/health/ready")
        assert response.status_code == 503 and response.json() == {"status": "unavailable"}
        assert response.headers["cache-control"] == "no-store"
        assert client.get("/health/live").status_code == 200


# Trust only explicitly configured proxy peers; preserve browser guards and close the owned pool.
def test_hosted_api_health_proxy_and_shutdown(hosted):
    with patch.object(runtime, "database_ready", return_value=True) as ready:
        app = runtime.create_hosted_application(
            hosted.settings, "staging", hosted.engine, Mock(), frontend=hosted.frontend
        )
        with TestClient(
            app, base_url="http://otm.example.test", client=("192.0.2.10", 40000)
        ) as client:
            identity = client.get("/api/branding", headers={"x-forwarded-proto": "https"})
            assert identity.json()["environment"] == "staging"
            assert identity.json()["display_name"] == "Alchemy Forge"
            assert identity.json()["logo_url"] == "/branding-assets/forge-hammer.png"
            assert (
                client.get(
                    "/branding-assets/forge-hammer.png", headers={"x-forwarded-proto": "https"}
                ).content
                == b"synthetic raster fixture"
            )
            assert client.get("/", headers={"x-forwarded-proto": "https"}).status_code == 200
            assert (
                client.get("/api/session", headers={"x-forwarded-proto": "https"}).status_code
                == 401
            )
            assert client.get("/health/ready").status_code == 200
            ready.return_value = False
            assert client.get("/health/ready").status_code == 503
            assert client.get("/health/live").status_code == 200
        hosted.engine.dispose.assert_called_once()
        assert TestClient(app).get("/health/ready").status_code == 503
    with patch.object(runtime, "database_ready", return_value=True):
        other = runtime.create_hosted_application(
            hosted.settings, "staging", hosted.engine, Mock(), frontend=hosted.frontend
        )
        with TestClient(
            other, base_url="http://otm.example.test", client=("198.51.100.9", 40000)
        ) as client:
            assert client.get("/", headers={"x-forwarded-proto": "https"}).status_code == 400


# Both hosted environments pick up Forge with an older settings file and a Forge release.
@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("case", ["bundled", "custom", "text_only", "missing_asset"])
def test_hosted_branding_for_existing_and_explicit_settings(hosted, environment, case):
    config = (CONFIG / f"{environment}.application.toml").read_text()
    before, remainder = config.split("[branding]", maxsplit=1)
    after = remainder[remainder.index("\n[") :]
    replacement = {
        "custom": '[branding]\ndisplay_name = "Example Control Plane"\n',
        "text_only": "[branding]\n",
    }.get(case, "")
    hosted.path.write_text(
        before + replacement + after + '\n[recovery_console]\nallowed_cidrs=["198.51.100.0/24"]\n'
    )
    settings = load_settings(hosted.path).model_copy(
        update={"local_auth": hosted.settings.local_auth}
    )
    if case == "missing_asset":
        (hosted.frontend / "branding-assets" / "forge-hammer.png").unlink()

    with patch.object(runtime, "database_ready", return_value=True):
        app = runtime.create_hosted_application(
            settings, environment, hosted.engine, Mock(), frontend=hosted.frontend
        )
        with TestClient(
            app, base_url="http://otm.example.test", client=("192.0.2.10", 40000)
        ) as client:
            headers = {"x-forwarded-proto": "https"}
            branding = client.get("/api/branding", headers=headers)
            assert branding.status_code == 200
            asset = "/branding-assets/forge-hammer.png" if case == "bundled" else None
            assert branding.json() == {
                "environment": environment,
                "display_name": {
                    "bundled": "Alchemy Forge",
                    "custom": "Example Control Plane",
                    "text_only": "OCI Tenancy Manager",
                    "missing_asset": "OCI Tenancy Manager",
                }[case],
                "logo_url": asset,
                "icon_url": asset,
            }
            if asset:
                assert client.get(asset, headers=headers).status_code == 200


# No missing identity, unverified database or local secret fallback can produce a hosted API.
@pytest.mark.parametrize("fault", ["mfa", "identity", "role", "readiness", "frontend"])
def test_hosted_api_startup_denied(hosted, fault):
    settings, secrets = hosted.settings, Mock()
    if fault == "mfa":
        secrets = None
    elif fault == "identity":
        settings = settings.model_copy(update={"local_auth": None})
    elif fault == "role":
        hosted.engine.get_execution_options.return_value = {"otm_hosted_role": "migration"}
    elif fault == "frontend":
        hosted.frontend = hosted.frontend / "absent"
    with (
        patch.object(runtime, "database_ready", return_value=fault != "readiness"),
        pytest.raises(RuntimeError, match="^HOSTED_API_STARTUP_FAILED$"),
    ):
        runtime.create_hosted_application(
            settings, "staging", hosted.engine, secrets, frontend=hosted.frontend
        )
    hosted.engine.dispose.assert_called_once()


# Qualified composition registers every fixed capability before polling, with one slot per pod.
@pytest.mark.parametrize(
    "fault", [None, "missing", "queue", "retry", "no_composition", "db", "role", "error"]
)
def test_hosted_worker_guard_and_drain(hosted, fault):
    hosted.engine.get_execution_options.return_value = {
        "otm_hosted_role": "worker" if fault != "role" else "migration"
    }
    native = MagicMock()
    expected_queue = runtime.workspace_queue(hosted.settings.local_auth.workspace_id)
    native.tasks = {
        name: SimpleNamespace(queue=expected_queue, retry_strategy=None)
        for name in runtime.REQUIRED_OPERATION_TASKS
    }
    if fault == "missing":
        native.tasks.pop(next(iter(native.tasks)))
    elif fault in {"queue", "retry"}:
        task = next(iter(native.tasks.values()))
        if fault == "queue":
            task.queue = "another-queue"
        else:
            task.retry_strategy = object()
    elif fault == "error":
        native.run_worker.side_effect = RuntimeError("private worker details")
    register = None if fault == "no_composition" else Mock()
    options = dict(connect_timeout=2, sslmode="verify-full", sslrootcert="/synthetic/ca.crt")
    with (
        patch.object(runtime, "database_ready", return_value=fault != "db"),
        patch.object(
            runtime, "hosted_connection_options", return_value=(hosted.engine.url, options)
        ),
        patch.object(runtime.procrastinate, "App", return_value=native),
    ):
        if fault:
            with pytest.raises(RuntimeError, match="^HOSTED_WORKER_FAILED$"):
                runtime.run_hosted_worker(
                    hosted.settings, "staging", hosted.engine, "/synthetic/ca.crt", register
                )
            if fault != "error":
                native.run_worker.assert_not_called()
        else:
            runtime.run_hosted_worker(
                hosted.settings, "staging", hosted.engine, "/synthetic/ca.crt", register, once=True
            )
            options = native.run_worker.call_args.kwargs
            assert options["concurrency"] == 1 and options["install_signal_handlers"]
            assert options["shutdown_graceful_timeout"] == 120 and not options["wait"]
            assert options["delete_jobs"] == "never"
            register.assert_called_once_with(native, hosted.engine, expected_queue)
    hosted.engine.dispose.assert_called_once()


# The CLI never accepts target URLs/passwords in argv or leaks failure details to shared logs.
@pytest.mark.parametrize("fault", [None, "config", "database", "migration", "arguments"])
def test_migration_cli(hosted, monkeypatch, capsys, fault):
    monkeypatch.setenv("OTM_DATABASE_URL", "synthetic-private-database-url")
    monkeypatch.setenv("OTM_DATABASE_CA_FILE", "/synthetic/ca.crt")
    args = ["migrate", "--config", str(hosted.path), "--expected-environment", "staging"]
    if fault == "arguments":
        args += ["--password", "never-echo-this"]
    with (
        patch.object(runtime, "hosted_engine", return_value=hosted.engine) as factory,
        patch.object(
            runtime, "migrate_database", return_value="0028_signing_credentials"
        ) as migrate,
    ):
        if fault == "config":
            args[2] = str(hosted.path / "absent")
        elif fault == "database":
            factory.side_effect = RuntimeError("never-echo-this")
        elif fault == "migration":
            migrate.side_effect = RuntimeError("never-echo-this")
        assert runtime.main(args) == (0 if fault is None else 1)
    output = capsys.readouterr().out
    assert "never-echo-this" not in output and "synthetic-private-database-url" not in output
    assert output == (
        "HOSTED_MIGRATION_COMPLETE:0028_signing_credentials\n"
        if fault is None
        else "HOSTED_MIGRATION_FAILED\n"
    )


# Uvicorn cannot add an independent trust-all proxy layer or outlive the120-second pod grace.
def test_api_server_shutdown_and_proxy_contract():
    application = Mock()
    with patch.object(runtime.uvicorn, "run") as serve:
        runtime.serve_hosted_api(application)
    assert serve.call_args.args == (application,)
    options = serve.call_args.kwargs
    assert options["proxy_headers"] is False and options["workers"] == 1
    assert options["access_log"] is False and options["timeout_graceful_shutdown"] == 90
    assert options["host"] == "0.0.0.0" and options["port"] == 8080


# Composition must keep a delivery handler for previously queued notices when new mail is disabled.
def test_disabled_email_still_requires_existing_delivery_handler(hosted):
    assert not hosted.settings.notifications.enabled
    assert runtime.NOTIFICATION_TASK in runtime.REQUIRED_OPERATION_TASKS


# An enabled delivery profile must never silently discard lifecycle notices during API composition.
@pytest.mark.parametrize("notifier_policy", [None, "wrong", "configured"])
def test_hosted_api_requires_notification_composition(hosted, notifier_policy):
    settings = hosted.settings.model_copy(
        update={"notifications": hosted.settings.notifications.model_copy(update={"enabled": True})}
    )
    notifier, _, _ = compose_notifications(settings, "synthetic-queue")
    if notifier_policy is None:
        notifier = None
    elif notifier_policy == "wrong":
        notifier.policy = MailPolicy(environment="production")
    with patch.object(runtime, "database_ready", return_value=True):
        if notifier_policy == "configured":
            app = runtime.create_hosted_application(
                settings,
                "staging",
                hosted.engine,
                Mock(),
                frontend=hosted.frontend,
                notifier=notifier,
            )
            with TestClient(app) as client:
                assert client.get("/health/ready").status_code == 200
        else:
            with pytest.raises(RuntimeError, match="HOSTED_API_STARTUP_FAILED"):
                runtime.create_hosted_application(
                    settings,
                    "staging",
                    hosted.engine,
                    Mock(),
                    frontend=hosted.frontend,
                    notifier=notifier,
                )
    hosted.engine.dispose.assert_called_once()


# A missing source preserves legacy startup; an operator-owned census opt-in binds both trust flags.
def test_hosted_organization_source_is_optional_and_explicit():
    settings = load_settings(CONFIG / "staging.application.toml").model_dump()
    source = settings["hosted"].pop("organization_source")
    assert runtime.organization_template(ApplicationSettings.model_validate(settings)) is None

    settings["hosted"]["organization_source"] = {**source, "census_contract_confirmed": True}
    policy = runtime.organization_template(ApplicationSettings.model_validate(settings)).policy
    assert policy.authoritative and policy.census_contract_confirmed
    assert not policy.allow_undated_development_metadata


# Hosted source config accepts only deployment settings and uses the correct environment mailbox.
@pytest.mark.parametrize(
    ("environment", "fields"),
    [
        ("staging", {"administrator_alert_email": "unexpected@example.test"}),
        ("staging", {"root_email": "employee@example.test"}),
        ("staging", {"source_id": " "}),
        ("staging", {"max_age_seconds": 0}),
        ("production", {"administrator_alert_email": None}),
        ("production", {"administrator_alert_email": "one@example.test,two@example.test"}),
    ],
)
def test_hosted_organization_source_rejects_invalid_scope_and_alert_mailbox(environment, fields):
    raw = load_settings(CONFIG / f"{environment}.application.toml").model_dump()
    raw["hosted"]["organization_source"].update(fields)
    with pytest.raises(ValueError):
        ApplicationSettings.model_validate(raw)


# Real directory addresses remain identity values while staging email and OCI route to one mailbox.
def test_hosted_staging_mail_uses_one_destination_for_organization_contacts():
    settings = load_settings(CONFIG / "staging.application.toml")
    raw = settings.model_dump()
    raw["notifications"]["enabled"] = True
    settings = ApplicationSettings.model_validate(raw)
    override = settings.testing.email_override
    policy = settings.mail_policy()
    notifier, _, _ = compose_notifications(settings, "synthetic-queue")
    identity = "employee@directory.example.test"
    route = policy.route(identity)
    assert route.original_email == identity
    assert notifier.policy.guard(route) == override
    assert (
        activation_address(
            policy, SimpleNamespace(email_contacts=SimpleNamespace(activation=route))
        )
        == override
    )
    contact = identity_contacts(policy, identity, route)
    assert contact.username == identity
    assert contact.primary_email == contact.recovery_email == override
    with pytest.raises(EmailPolicyBlocked):
        policy.guard_address(identity)


# A hosted recovery login reads only the deployed application's pinned MFA version.
@pytest.mark.parametrize(
    "reference, valid",
    [
        (f"oci-vault:{MFA_FIXTURE}:3", True),
        (f"oci-vault:{MFA_FIXTURE}:03", False),
        ("oci-vault:ocid1.vaultsecret.oc1.iad.unrelated:3", False),
        ("local-secret:synthetic", False),
    ],
)
def test_hosted_mfa_requires_pinned_secret_and_numeric_version(reference, valid):
    from pydantic import SecretStr

    from otm.secrets.contracts import VaultUnavailable
    from otm.secrets.hosted_mfa import HostedMfaReader

    ocid = MFA_FIXTURE
    vault = Mock()
    vault.version.return_value = SimpleNamespace(value=SecretStr("A" * 32))
    reader = HostedMfaReader(vault, ocid)
    if valid:
        assert reader.get(reference) == "A" * 32
        vault.version.assert_called_once_with(ocid, 3)
        vault.version.return_value = SimpleNamespace(value=SecretStr("bad"))
        with pytest.raises(VaultUnavailable, match="HOSTED_MFA_VALUE_INVALID"):
            reader.get(reference)
    else:
        with pytest.raises(VaultUnavailable, match="HOSTED_MFA_REFERENCE_INVALID"):
            reader.get(reference)
        vault.version.assert_not_called()
    vault.current.assert_not_called()


# Hosted OCI mode uses the injected platform identity and exposes only the parent inventory route.
def test_hosted_oci_parent_inventory_routes(hosted):
    from datetime import UTC, datetime

    parent = "ocid1.tenancy.oc1..syntheticparent"
    registered = "ocid1.tenancy.oc1..registered"
    unregistered = "ocid1.tenancy.oc1..unregistered"
    raw = hosted.settings.model_dump()
    raw.update(
        provider_mode="oci",
        oci=dict(tenancy_ocid=parent, region="us-ashburn-1", auth_method="oke_workload_identity"),
    )
    settings = ApplicationSettings.model_validate(raw)
    identity = Mock()
    discovery = Mock()
    discovery.discover.return_value = dict(
        parent_tenancy_ocid=parent,
        organization_id="synthetic-organization",
        observed_at=datetime.now(UTC),
        regions=(),
        tenancies=(
            dict(tenancy_ocid=registered, name="registered", lifecycle_state="ACTIVE"),
            dict(tenancy_ocid=unregistered, name="unregistered", lifecycle_state="ACTIVE"),
        ),
    )
    with (
        patch.object(runtime, "database_ready", return_value=True),
        patch.object(runtime, "platform_identity") as fallback,
        patch.object(runtime, "discovery_from_identity", return_value=discovery) as compose,
        patch.object(runtime, "registered_children", return_value={registered}) as registry,
    ):
        app = runtime.create_hosted_application(
            settings, "staging", hosted.engine, Mock(), frontend=hosted.frontend, identity=identity
        )
        with TestClient(app, base_url=settings.hosted.public_origin) as client:
            assert client.get("/api/oci/discovery").status_code == 401
            discovery.discover.assert_not_called()
            client.cookies.set("__Host-otm_session", "synthetic-session")
            with (
                patch.object(runtime.SessionService, "authenticate"),
                patch.object(runtime.SessionService, "require_admin") as require_admin,
            ):
                assert client.get("/api/oci/discovery/status").json() == {
                    "enabled": True,
                    "provider_mode": "oci",
                }
                result = client.get("/api/oci/discovery")
                assert callable(discovery.discover.call_args.kwargs["guard"])
                assert require_admin.call_count == 3
                assert result.status_code == 200
                assert [child["tenancy_ocid"] for child in result.json()["tenancies"]] == [
                    unregistered
                ]
                assert (
                    client.get(f"/api/oci/discovery/{unregistered}/compartments").status_code == 404
                )
        compose.assert_called_once_with(identity, parent, runtime.utc_now)
        registry.assert_called_once_with(hosted.engine, settings.local_auth.workspace_id, parent)
        fallback.assert_not_called()
        discovery.compartments.assert_not_called()


# The API shares one OKE signer and withholds email signing authority.
def test_hosted_oci_launcher_composition(hosted, monkeypatch):
    from pydantic import SecretStr

    raw = hosted.settings.model_dump()
    raw.update(
        provider_mode="oci",
        oci=dict(
            tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
            region="us-ashburn-1",
            auth_method="oke_workload_identity",
        ),
    )
    raw["notifications"].update(
        enabled=True,
    )
    settings = ApplicationSettings.model_validate(raw)
    values = {
        "OTM_APPLICATION_VAULT_OCID": "ocid1.vault.oc1.iad.synthetic",
        "OTM_APPLICATION_VAULT_COMPARTMENT_OCID": "ocid1.compartment.oc1..synthetic",
        "OTM_MFA_SECRET_OCID": MFA_FIXTURE,
        "OTM_DATABASE_URL": "postgresql+psycopg://api:fake@db.example.test:5432/otm",
        "OTM_DATABASE_CA_FILE": "/etc/otm-ca/ca.crt",
        "OTM_FRONTEND_DIST": str(hosted.frontend),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    vault = Mock()
    vault.current.return_value = SimpleNamespace(value=SecretStr("test-value"))
    with (
        patch.object(runtime, "platform_identity") as identity,
        patch.object(runtime, "configured_vault_reader", return_value=vault) as reader,
        patch.object(runtime, "hosted_engine", return_value=hosted.engine) as engine,
        patch.object(runtime, "create_hosted_application") as application,
        patch.object(runtime, "compose_notifications", wraps=compose_notifications) as notify,
    ):
        assert runtime.compose_oci_api(settings, "staging") is application.return_value
        assert reader.call_args.kwargs["identity"] is identity.return_value
        assert reader.call_args.args[1].vault_ocid == values["OTM_APPLICATION_VAULT_OCID"]
        assert (
            reader.call_args.args[1].compartment_ocid
            == values["OTM_APPLICATION_VAULT_COMPARTMENT_OCID"]
        )
        assert application.call_args.kwargs["identity"] is identity.return_value
        engine.assert_called_once_with(
            values["OTM_DATABASE_URL"],
            values["OTM_DATABASE_CA_FILE"],
            role="api",
            pool_size=settings.hosted.database_pool_size,
        )
        assert application.call_args.args[3].secret_ocid == values["OTM_MFA_SECRET_OCID"]
        vault.current.assert_not_called()
        assert notify.call_args.kwargs == {
            "compartment": values["OTM_APPLICATION_VAULT_COMPARTMENT_OCID"]
        }

    with pytest.raises(ValueError, match="HOSTED_OCI_API_PROFILE_REQUIRED"):
        runtime.compose_oci_api(hosted.settings, "staging")


# Hosted API CLI dispatch never invokes the migration path, and failures receive API diagnostics.
def test_hosted_api_command_dispatch(hosted, capsys):
    args = ["api", "--config", str(hosted.path), "--expected-environment", "staging"]
    with (
        patch.object(runtime, "compose_oci_api") as compose,
        patch.object(runtime, "serve_hosted_api") as serve,
        patch.object(runtime, "migrate_database") as migrate,
    ):
        assert runtime.main(args) == 0
        serve.assert_called_once_with(compose.return_value)
        migrate.assert_not_called()
        compose.side_effect = ValueError("private failure")
        assert runtime.main(args) == 1
        assert capsys.readouterr().out == "HOSTED_API_STARTUP_FAILED\n"


# The listener uses a dedicated verified pool and TLS process without mounting browser routes.
def test_hosted_feed_process(hosted, monkeypatch):
    import ssl

    monkeypatch.setenv("OTM_FEED_POD_IP", "10.42.0.7")
    monkeypatch.setenv("OTM_DATABASE_URL", "synthetic")
    monkeypatch.setenv("OTM_DATABASE_CA_FILE", "ca.crt")
    with (
        patch.object(runtime, "load_settings", return_value=hosted.settings),
        patch.object(runtime, "hosted_engine", return_value=hosted.engine) as engine,
        patch.object(runtime, "database_ready", return_value=True),
        patch.object(runtime.uvicorn, "run") as serve,
    ):
        assert (
            runtime.main(
                ["org-feed", "--config", str(hosted.path), "--expected-environment", "staging"]
            )
            == 0
        )
        assert engine.call_args.kwargs["role"] == "org_feed"
        assert serve.call_args.kwargs["host"] == "10.42.0.7"
        assert serve.call_args.kwargs["ssl_keyfile"] == "/etc/otm-feed/tls.key"
        assert serve.call_args.kwargs["ssl_ca_certs"] == "/etc/otm-feed/client-ca.crt"
        assert serve.call_args.kwargs["ssl_cert_reqs"] == ssl.CERT_REQUIRED
        assert serve.call_args.kwargs["proxy_headers"] is False
        assert {route.path for route in serve.call_args.args[0].routes} == {
            "/health/live",
            "/internal/v1/organization/feeds",
        }
        hosted.engine.dispose.assert_called_once()


# A missing or invalid pod IP must fail before opening the database or listening.
@pytest.mark.parametrize(
    "address", [None, "invalid", "0.0.0.0", "::", "127.0.0.1", "ff02::1", "::ffff:0.0.0.0"]
)
def test_feed_rejects_invalid_pod_address(hosted, monkeypatch, address):
    monkeypatch.delenv("OTM_FEED_POD_IP", raising=False)
    if address is not None:
        monkeypatch.setenv("OTM_FEED_POD_IP", address)
    with (
        patch.object(runtime, "load_settings", return_value=hosted.settings),
        patch.object(runtime, "hosted_engine") as engine,
        patch.object(runtime.uvicorn, "run") as serve,
    ):
        args = ["org-feed", "--config", str(hosted.path), "--expected-environment", "staging"]
        assert runtime.main(args) == 1
        engine.assert_not_called()
        serve.assert_not_called()


# Use the same gateway and synthetic SSO binding for sign-in and lifecycle route tests.
def hosted_login_case(hosted, monkeypatch):
    monkeypatch.setenv("OTM_FLB_IP", "192.0.2.7")
    origin = "https://example.apigateway.us-ashburn-1.oci.customer-oci.com"
    raw = hosted.settings.model_dump()
    raw["notifications"]["application_origin"] = raw["hosted"]["public_origin"] = origin
    raw.update(
        provider_mode="oci",
        oci=dict(
            tenancy_ocid="ocid1.tenancy.oc1..example",
            region="us-ashburn-1",
            auth_method="oke_workload_identity",
        ),
    )
    settings = ApplicationSettings.model_validate(raw)
    login = runtime.HostedLogin(
        target=dict(
            environment="staging",
            workspace=settings.local_auth.workspace_id,
            domain="ocid1.domain.oc1..example",
            issuer="urn:otm:staging:sso",
            app="a" * 32,
            group="b" * 32,
            oidc_client_id="example",
        ),
        oidc=dict(
            provider_origin="https://idcs-example.identity.oraclecloud.com",
            installation_origin=origin,
            wire_issuer="https://identity.oraclecloud.com/",
            client_id="example",
            domain_claim="idcs-example",
            corporate_idp="test",
            group="b" * 32,
        ),
        client_secret_id="ocid1.vaultsecret.oc1.iad.example",
    )
    return settings, login


# Verify actual route precedence and a saved draft before child creation is enabled.
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_hosted_baseline_routes(hosted, monkeypatch, environment):
    from test_baseline_authoring import result, row, setup
    from test_baseline_publication import published_row
    from test_local_oci_creation import composition_case

    settings, login = hosted_login_case(hosted, monkeypatch)
    profile = composition_case(monkeypatch).settings.oci_creation
    data = settings.model_dump()
    data["environment"] = environment
    data["oci_creation"] = profile.model_dump(
        exclude={"local_signer_user_ocid", "local_signer_fingerprint"}
    )
    data["oci_creation"].update(
        enabled=False,
        allow_oracle_security_notices=False,
        resource_environment=environment,
        billing_currency="USD",
    )
    if environment == "production":
        data["testing"] = None
        data["hosted"]["organization_source"]["administrator_alert_email"] = "ops@example.test"
    settings = ApplicationSettings.model_validate(data)
    login = login.model_copy(
        update={
            "target": login.target.model_copy(
                update={"environment": environment, "issuer": f"urn:otm:{environment}:sso"}
            )
        }
    )
    c = setup()
    draft = row()
    c.connection.scalar.side_effect = ["synthetic", 0]
    c.connection.execute.side_effect = [result(draft), result(None), result([])]
    with (
        patch.object(runtime, "database_ready", return_value=True),
        patch.object(runtime, "discovery_from_identity"),
        patch.object(runtime, "hosted_enrollment", return_value=None),
        patch.object(runtime, "hosted_workflows"),
        patch.object(runtime.SessionService, "authenticate", return_value=c.principal),
        patch.object(runtime.SessionService, "require_admin"),
        patch.object(runtime, "SqlOrganizationStore", return_value=c.store),
        patch("otm.configuration.service.read_snapshot", return_value=nullcontext(c.connection)),
    ):
        app = runtime.create_hosted_application(
            settings,
            environment,
            hosted.engine,
            Mock(secret_ocid=MFA_FIXTURE),
            frontend=hosted.frontend,
            identity=Mock(),
            corporate=login,
            vault=Mock(),
            settings_loader=lambda: settings,
        )
        with TestClient(
            app, base_url="http://192.0.2.7:8080", client=("192.0.2.8", 1234)
        ) as client:
            client.cookies.set("__Host-otm_session", "synthetic-session")
            response = client.get("/api/configuration/baselines")
            assert response.status_code == 200
            view = response.json()
            assert view["draft"]["id"] == str(draft["id"])
            assert view["publication_available"] and view["publication_mode"] == "oci"

            # Exercise the same confirmation request against the existing saved revision.
            published = published_row(draft, c.principal, publication_mode="oci")
            c.connection.execute.side_effect = [result(draft), result(published), Mock(), Mock()]
            response = client.post(
                "/api/configuration/baselines/publish",
                headers={"origin": settings.hosted.public_origin, "x-otm-request": "1"},
                json={
                    "baseline_id": view["draft"]["id"],
                    "expected_revision": draft["edit_revision"],
                },
            )
            assert response.status_code == 200
            assert response.json()["publication_mode"] == "oci"
            audit = c.connection.execute.call_args_list[-1].args[0].compile().params
            assert audit["data"]["qualification_version"] == "baseline-structure-oci-1"


# A staged browser can start sign-in without receiving the client secret or contacting Vault.
def test_staging_login_composition(hosted, tmp_path, monkeypatch):
    settings, login = hosted_login_case(hosted, monkeypatch)
    vault = Mock()
    mfa = Mock(secret_ocid=MFA_FIXTURE)
    with (
        patch.object(runtime, "database_ready", return_value=True),
        patch.object(runtime, "discovery_from_identity"),
        patch.object(runtime, "hosted_enrollment", return_value=None),
        patch.object(runtime, "create_app", wraps=runtime.create_app) as build,
    ):
        runtime.create_hosted_application(
            settings,
            "staging",
            hosted.engine,
            mfa,
            frontend=hosted.frontend,
            identity=Mock(),
            corporate=login,
            vault=vault,
        )
        assert build.call_args.kwargs["organization"] is None
        assert build.call_args.kwargs["audit_export"] is None
        sign_in = build.call_args.kwargs["corporate_sign_in"]
        assert sign_in.attempts.target == login.target
        vault.current.assert_not_called()
        sign_in.exchange.secret()
        assert vault.current.call_args.args == (login.client_secret_id,)
        vault.current.call_args.kwargs["guard"]()
        with pytest.raises(RuntimeError, match="STARTUP_FAILED"):
            runtime.create_hosted_application(
                settings,
                "staging",
                hosted.engine,
                mfa,
                frontend=hosted.frontend,
                identity=Mock(),
                corporate=login,
            )

    binding = tmp_path / "login.json"
    binding.write_text(login.model_dump_json())
    monkeypatch.setenv("OTM_HOSTED_LOGIN_FILE", str(binding))
    monkeypatch.setenv("OTM_APPLICATION_VAULT_OCID", "ocid1.vault.oc1.iad.synthetic")
    monkeypatch.setenv("OTM_APPLICATION_VAULT_COMPARTMENT_OCID", "ocid1.compartment.oc1..synthetic")
    monkeypatch.setenv("OTM_MFA_SECRET_OCID", MFA_FIXTURE)
    with (
        patch.object(runtime, "platform_identity") as identity,
        patch.object(runtime, "configured_vault_reader", return_value=vault),
        patch.object(runtime, "workload_api_engine") as engine,
        patch.object(runtime, "create_hosted_application") as app,
    ):
        monkeypatch.setenv("OTM_DATABASE_URL", "unexpected")
        with pytest.raises(ValueError, match="DATABASE_SOURCE_CONFLICT"):
            runtime.compose_oci_api(settings, "staging")
        engine.assert_not_called()
        monkeypatch.delenv("OTM_DATABASE_URL")
        runtime.compose_oci_api(settings, "staging")
        engine.assert_called_once_with(
            identity.return_value.signer, settings.hosted.database_pool_size, "staging"
        )
        assert app.call_args.kwargs["corporate"] == login
        assert app.call_args.args[2] == engine.return_value


# A stale replica may neither change a recorded direction nor clear a new reservation.
def test_hosted_enrollment_reservation_ownership():
    from unittest.mock import MagicMock

    from otm.storage.enrollment_hold import EnrollmentHold

    engine = MagicMock()
    db = engine.begin.return_value.__enter__.return_value
    reader = engine.connect.return_value.__enter__.return_value
    first = EnrollmentHold(engine, "a" * 64)
    second = EnrollmentHold(engine, first.key)
    with pytest.raises(ValueError, match="EXCLUSIVE"):
        first.touch(mode=0o600, exist_ok=True)
    db.scalar.side_effect = [True, False, True, False, False, True]
    first.touch(mode=0o600, exist_ok=False)
    reader.scalar.return_value = True
    assert second.exists()
    with pytest.raises(FileExistsError):
        second.touch(mode=0o600, exist_ok=False)
    first.write_text("add")
    with pytest.raises(ValueError, match="RESERVATION_CHANGED"):
        first.write_text("remove")
    with pytest.raises(ValueError, match="RESERVATION_CHANGED"):
        second.unlink()
    assert db.scalar.call_args.args[1]["owner"] != first.owner
    reader.execute.return_value.one.return_value = (first.owner, "add")
    assert second.read_text() == "add"
    second.unlink()
    assert db.scalar.call_args.args[1] == {"key": first.key, "owner": first.owner}


# Target, revision and inspection rights must all be valid in the migration transaction.
@pytest.mark.parametrize("fault", [None, "environment", "owner", "revision", "grants"])
def test_release_transaction(fault):
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.scalar.side_effect = [True, True, fault != "owner", fault != "grants"]
    revision = database.ScriptDirectory.from_config(
        database.migration_configuration()
    ).get_current_head()
    connection.exec_driver_sql.return_value.scalars.return_value.all.return_value = (
        ["previous"] if fault == "revision" else [revision]
    )
    environment = "development" if fault == "environment" else "staging"
    with patch.object(database.command, "upgrade") as upgrade:
        if fault:
            with pytest.raises(ValueError, match="ENVIRONMENT|TARGET|HEAD|ACCESS"):
                database.migrate_database(
                    engine, release_inspector="inspector", environment=environment
                )
            assert engine.begin.return_value.__exit__.call_args.args[0] is ValueError
        else:
            assert (
                database.migrate_database(
                    engine, release_inspector="inspector", environment=environment
                )
                == revision
            )
            assert connection.scalar.call_args.args[1] == {"inspector": "inspector"}
        if fault in ("owner", "environment"):
            upgrade.assert_not_called()
            connection.exec_driver_sql.assert_not_called()
        else:
            upgrade.assert_called_once()
            assert upgrade.call_args.args[0].attributes["connection"] is connection
            assert connection.scalar.call_args_list[2].args[1] == {
                "expected_database": "otm_staging"
            }


# Exercise real registration with offline OCI clients and no laptop configuration or mail sends.
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_oke_worker_bindings(hosted, monkeypatch, environment):
    from test_local_oci_creation import composition_case

    c = composition_case(monkeypatch)
    data = hosted.settings.model_dump()
    data.update(
        environment=environment,
        provider_mode="oci",
        oci=dict(
            tenancy_ocid=c.settings.oci.tenancy_ocid,
            region="us-ashburn-1",
            auth_method="oke_workload_identity",
        ),
        oci_creation=c.settings.oci_creation.model_dump(
            exclude={"local_signer_user_ocid", "local_signer_fingerprint"}
        ),
    )
    data["oci_creation"].update(resource_environment=environment, billing_currency="USD")
    data["hosted"]["organization_source"] = None
    if environment == "production":
        data["testing"] = None
    data["notifications"].update(
        enabled=True,
    )
    settings = ApplicationSettings.model_validate(data)
    monkeypatch.delenv("OTM_DATABASE_URL", raising=False)
    monkeypatch.setenv("OTM_APPLICATION_VAULT_OCID", "ocid1.vault.oc1.iad.synthetic")
    monkeypatch.setenv("OTM_APPLICATION_VAULT_COMPARTMENT_OCID", "ocid1.compartment.oc1..synthetic")
    queue = runtime.workspace_queue(settings.local_auth.workspace_id)
    native = runtime.procrastinate.App(connector=runtime.procrastinate.SyncPsycopgConnector())
    args = ["worker", "--config", str(hosted.path), "--expected-environment", environment]
    with (
        patch.object(runtime, "load_settings", return_value=settings) as loader,
        patch.object(runtime, "platform_identity", return_value=c.identity) as identity,
        patch.object(runtime, "configured_vault_reader") as reader,
        patch.object(runtime, "workload_worker_engine", return_value=c.engine) as db,
        patch.object(runtime, "run_hosted_worker") as run,
        patch.object(runtime, "compose_notifications", wraps=compose_notifications) as notify,
    ):
        assert runtime.main(args) == 0
        identity.assert_called_once_with(settings)
        db.assert_called_once_with(
            c.identity.signer, settings.hosted.database_pool_size, environment
        )
        run.call_args.args[-1](native, c.engine, queue)
        assert {
            name for name in native.tasks if name.startswith("otm.")
        } == runtime.REQUIRED_OPERATION_TASKS
        for name in runtime.REQUIRED_OPERATION_TASKS:
            assert native.tasks[name].queue == queue and native.tasks[name].retry_strategy is None
        reader.assert_not_called()
        assert notify.call_args.kwargs["signer"] is c.identity.signer
        guard = notify.call_args.kwargs["guard"]
        loader.return_value = hosted.settings
        with pytest.raises(ValueError, match="BINDING_CHANGED"):
            guard()
        c.org.create_child_tenancy.assert_not_called()
        c.vault.create.assert_not_called()
        monkeypatch.setenv("OTM_DATABASE_URL", "disallowed")
        with pytest.raises(ValueError, match="PROFILE_REQUIRED"):
            runtime.start_oci_worker(settings, environment, hosted.path)
        assert identity.call_count == 1
