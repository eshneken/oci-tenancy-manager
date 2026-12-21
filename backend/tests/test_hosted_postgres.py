"""Hosted TLS, schema ownership, real authentication and native queue execution on disposable PG."""

import os
import secrets
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import procrastinate
import psycopg
import pyotp
import pytest
from docker_test_resources import remove_owned
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from test_local_auth import factors

from otm import hosted_runtime as runtime
from otm.auth.http import COOKIE_NAME
from otm.auth.local import totp_step
from otm.database_bootstrap import ROLES, bootstrap
from otm.disposable_images import POSTGRES_IMAGE
from otm.hosted_database import database_ready, hosted_engine, migrate_database
from otm.settings import ApplicationSettings, load_settings
from otm.storage.local_auth import SqlLocalAuth
from otm.storage.tables import org_workspace

pytestmark = pytest.mark.postgres
__all__ = ["factors"]

HOST = "otm-db.example.test"


# Keep generated test credentials out of fixture representations and failed assertion diagnostics.
class TlsDatabase(SimpleNamespace):
    # Diagnostics identify the disposable fixture without serializing its credential-bearing fields.
    def __repr__(self):
        return "DisposableTlsDatabase()"


# Test-only MFA custody is in memory; production must supply an explicit Vault capability.
class FakeMfa:
    # Opaque references hold generated transient seeds in this disposable test process only.
    def __init__(self):
        self.values = {}

    # Enrollment uses immutable random references without storing factors in public fixtures.
    def put(self, seed):
        reference = "synthetic-mfa:" + uuid4().hex
        self.values[reference] = seed
        return reference

    # Missing references fail, never falling back to local files or another secret version.
    def get(self, reference):
        return self.values[reference]


# Run fixed local tooling with captured diagnostics; passwords/private keys never enter argv/output.
def tool(arguments, *, input=None, env=None):
    return subprocess.run(
        arguments, input=input, env=env, check=True, capture_output=True, timeout=60
    )


# Create a dedicated CA and signed DNS-only server leaf, with all private material outside source.
def tls_files(directory):
    tool(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(directory / "ca.key"),
            "-out",
            str(directory / "ca.crt"),
            "-days",
            "2",
            "-subj",
            "/CN=OTM disposable test CA",
        ]
    )
    tool(
        [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(directory / "server.key"),
            "-out",
            str(directory / "server.csr"),
            "-subj",
            "/CN=" + HOST,
        ]
    )
    extension = directory / "server.ext"
    extension.write_text(
        "subjectAltName=DNS:" + HOST + "\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n"
    )
    tool(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(directory / "server.csr"),
            "-CA",
            str(directory / "ca.crt"),
            "-CAkey",
            str(directory / "ca.key"),
            "-CAcreateserial",
            "-out",
            str(directory / "server.crt"),
            "-days",
            "2",
            "-extfile",
            str(extension),
        ]
    )
    for name in ("ca.key", "server.key"):
        (directory / name).chmod(0o600)


# Wait only on this uniquely named owned container; no saved application database is inspected.
def await_database(client, name):
    for _ in range(100):
        result = subprocess.run(
            [client, "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "otm_test"],
            check=False,
            capture_output=True,
            timeout=5,
        )
        if result.returncode == 0:
            return
        time.sleep(0.1)
    raise RuntimeError("DISPOSABLE_TLS_POSTGRES_NOT_READY")


# The test-only DNS override routes a synthetic certified hostname to the owned loopback server.
# Libpq still verifies that exact hostname and the supplied CA; no TLS check is disabled.
def loopback_dns(engine):
    # SQLAlchemy's documented connection event supplies only the transport address in tests.
    @event.listens_for(engine, "do_connect")
    def resolve(dialect, record, args, options):
        options["hostaddr"] = "127.0.0.1"

    return engine


# One disposable TLS server per module retains migration/auth history across isolated test cases.
@pytest.fixture(scope="module")
def tls_database(tmp_path_factory, request):
    client = shutil.which("docker")
    assert client is not None
    directory = tmp_path_factory.mktemp("hosted-tls")
    tls_files(directory)
    owner = uuid4().hex
    name = "otm-hosted-tls-" + owner[:16]
    password = secrets.token_urlsafe(32)
    environment = {**os.environ, "POSTGRES_PASSWORD": password}
    engines = []
    try:
        tool(
            [
                client,
                "run",
                "--detach",
                "--name",
                name,
                "--label",
                "otm.hosted.tls=" + owner,
                "-e",
                "POSTGRES_PASSWORD",
                "-e",
                "POSTGRES_USER=otm_test",
                "-e",
                "POSTGRES_DB=otm_backend_test",
                "-p",
                "127.0.0.1::5432",
                POSTGRES_IMAGE,
            ],
            env=environment,
        )
        await_database(client, name)
        port = int(
            tool([client, "port", name, "5432/tcp"]).stdout.decode().strip().rsplit(":", 1)[1]
        )
        owner_engine = create_engine(
            URL.create(
                "postgresql+psycopg",
                username="otm_test",
                password=password,
                host="127.0.0.1",
                port=port,
                database="otm_backend_test",
            ),
            hide_parameters=True,
        )
        engines.append(owner_engine)
        for filename in ("server.key", "server.crt"):
            target = "/var/lib/postgresql/" + filename
            tool(
                [
                    client,
                    "exec",
                    "-i",
                    name,
                    "sh",
                    "-c",
                    "umask 077; cat > " + target + "; chown postgres:postgres " + target,
                ],
                input=(directory / filename).read_bytes(),
            )
        with owner_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql("ALTER SYSTEM SET ssl='on'")
            connection.exec_driver_sql(
                "ALTER SYSTEM SET ssl_cert_file='/var/lib/postgresql/server.crt'"
            )
            connection.exec_driver_sql(
                "ALTER SYSTEM SET ssl_key_file='/var/lib/postgresql/server.key'"
            )
        owner_engine.dispose()
        tool([client, "restart", name])
        await_database(client, name)
        # Docker may allocate a new ephemeral host port on restart; never reuse a stale endpoint.
        port = int(
            tool([client, "port", name, "5432/tcp"]).stdout.decode().strip().rsplit(":", 1)[1]
        )
        owner_engine = create_engine(owner_engine.url.set(port=port), hide_parameters=True)
        engines.append(owner_engine)
        passwords = {
            role: secrets.token_urlsafe(32)
            for role in ("otm_migration", "otm_api", "otm_worker", "otm_org_feed")
        }
        if getattr(request, "param", None) == "bootstrap":
            yield TlsDatabase(
                directory=directory, port=port, password=password, passwords=passwords
            )
            return
        with owner_engine.begin() as connection:
            raw = connection.connection.driver_connection
            for role, value in passwords.items():
                raw.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(role), sql.Literal(value)
                    )
                )
            connection.exec_driver_sql("ALTER SCHEMA public OWNER TO otm_migration")
            connection.exec_driver_sql("GRANT CREATE ON DATABASE otm_backend_test TO otm_migration")
        state = TlsDatabase(
            client=client,
            name=name,
            owner=owner,
            directory=directory,
            port=port,
            owner_engine=owner_engine,
            passwords=passwords,
            engines=engines,
        )
        yield state
    finally:
        for engine in engines:
            engine.dispose()
        # Verify exact ownership before removing a container, even after partial fixture failure.
        remove_owned(client, name, "otm.hosted.tls", owner)


# Every runtime test obtains a fresh pool through the actual hosted verifier and TLS configuration.
def pool(c, role, *, host=HOST, ca=None):
    user = "otm_" + role
    url = URL.create(
        "postgresql+psycopg",
        username=user,
        password=c.passwords[user],
        host=host,
        port=c.port,
        database="otm_backend_test",
    )
    engine = loopback_dns(
        hosted_engine(
            url.render_as_string(hide_password=False),
            str(c.directory / "ca.crt") if ca is None else str(ca),
            role=role,
        )
    )
    c.engines.append(engine)
    return engine


# Real forward migrations run under a dedicated non-superuser, and replay remains a no-op.
@pytest.fixture(scope="module")
def migrated(tls_database):
    c = tls_database
    c.migration = pool(c, "migration")
    c.head = migrate_database(c.migration)
    assert migrate_database(c.migration) == c.head
    with c.owner_engine.begin() as connection:
        connection.exec_driver_sql("GRANT USAGE ON SCHEMA public TO otm_api,otm_worker")
        connection.exec_driver_sql(
            "GRANT SELECT ON public.alembic_version,public.otm_administrator TO otm_api,otm_worker"
        )
        # Row locking the exact administrator during sign-in requires UPDATE on one column.
        connection.exec_driver_sql("GRANT UPDATE(id) ON public.otm_administrator TO otm_api")
        connection.exec_driver_sql(
            "GRANT SELECT ON public.otm_local_credential,public.otm_admin_session,"
            "public.audit_event TO otm_api"
        )
        connection.exec_driver_sql(
            "GRANT UPDATE(last_totp_step,failed_attempts,failure_window_started_at,retry_after) "
            "ON public.otm_local_credential TO otm_api"
        )
        connection.exec_driver_sql(
            "GRANT INSERT ON public.otm_admin_session,public.audit_event TO otm_api"
        )
        connection.exec_driver_sql(
            "GRANT UPDATE(last_seen_at,revoked_at) ON public.otm_admin_session TO otm_api"
        )
        connection.exec_driver_sql(
            "GRANT SELECT,INSERT,UPDATE,DELETE ON public.procrastinate_jobs,"
            "public.procrastinate_events,public.procrastinate_workers,"
            "public.procrastinate_periodic_defers TO otm_worker"
        )
        connection.exec_driver_sql("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO otm_worker")
    path = (
        Path(__file__).resolve().parents[2] / "infra/postgresql/hosted-organization-api-grants.sql"
    )
    with c.migration.begin() as connection:
        connection.exec_driver_sql(path.read_text())
        connection.exec_driver_sql(
            path.with_name("hosted-organization-feed-grants.sql").read_text()
        )
    return c


# Lose the idle TLS socket between requests, then prove a failure during work still propagates.
@pytest.mark.parametrize("role", ["api", "worker", "org_feed"])
def test_hosted_stale_checkout(migrated, role):
    engine = pool(migrated, role)
    with engine.connect() as connection:
        idle = connection.connection.driver_connection
        assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
    idle.close()
    with engine.begin() as connection:
        active = connection.connection.driver_connection
        assert active is not idle
        assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
        active.close()
        with pytest.raises(DBAPIError) as failure:
            connection.exec_driver_sql("SELECT 1")
        assert failure.value.connection_invalidated
        connection.rollback()


# TLS must encrypt runtime traffic and reject both a wrong hostname and a different trust root.
def test_real_tls_and_runtime_role(migrated, tmp_path):
    c = migrated
    api = pool(c, "api")
    assert database_ready(api)
    with api.connect() as connection:
        assert (
            connection.scalar(text("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()"))
            is True
        )
    assert not database_ready(pool(c, "api", host="wrong.example.test"))
    other = tmp_path / "untrusted"
    other.mkdir()
    tls_files(other)
    assert not database_ready(pool(c, "api", ca=other / "ca.crt"))
    assert not database_ready(c.migration)
    with pytest.raises(ValueError, match="DEDICATED_MIGRATION_OWNER_REQUIRED"):
        migrate_database(api)


# The advisory lock excludes another owner immediately, and failed transactional DDL rolls back.
def test_migration_lock_and_rollback(migrated):
    c = migrated
    with c.migration.begin() as connection:
        assert connection.scalar(text("SELECT pg_try_advisory_xact_lock(5198925,1)")) is True
        with pytest.raises(ValueError, match="SCHEMA_MIGRATION_ALREADY_RUNNING"):
            migrate_database(pool(c, "migration"))

    # Fail after synthetic DDL within the owned transaction; frozen migrations stay unchanged.
    def fail_upgrade(config, revision):
        config.attributes["connection"].exec_driver_sql(
            "CREATE TABLE public.otm_test_rollback(id integer)"
        )
        raise RuntimeError("synthetic migration failure")

    with (
        patch("otm.hosted_database.command.upgrade", side_effect=fail_upgrade),
        pytest.raises(RuntimeError),
    ):
        migrate_database(c.migration)
    with c.migration.connect() as connection:
        assert connection.scalar(text("SELECT to_regclass('public.otm_test_rollback')")) is None
    assert migrate_database(c.migration) == c.head


# Both hosted profiles authenticate, save and import over the restricted TLS pool.
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_hosted_authenticated_api_and_health(migrated, tmp_path, factors, environment):
    c = migrated
    config = Path(__file__).resolve().parents[1] / "config"
    path = tmp_path / "application.toml"
    path.write_text(
        (config / f"{environment}.application.toml").read_text()
        + '\n[recovery_console]\nallowed_cidrs=["198.51.100.0/24"]\n'
    )
    policy = load_settings(config / "application.toml").local_auth.model_copy(
        update={"workspace_id": "hosted-" + uuid4().hex, "issuer": "urn:otm:hosted:" + uuid4().hex}
    )
    settings = load_settings(path).model_copy(update={"local_auth": policy})
    now = datetime.now(UTC)
    clock = Mock(return_value=now)
    custody = FakeMfa()
    repository = SqlLocalAuth(c.migration, settings, clock)
    existing, operator = repository.operator_status()
    seed = pyotp.random_base32()
    reference = custody.put(seed)
    step = totp_step(seed, pyotp.TOTP(seed).at(now), now, -1)
    repository.enroll(factors.verifier, reference, step, operator, existing)
    clock.return_value = now + timedelta(seconds=30 * (step - int(now.timestamp()) // 30 + 1))
    frontend = tmp_path / "public"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "branding-assets").mkdir()
    (frontend / "branding-assets" / "forge-hammer.png").write_bytes(b"synthetic raster fixture")
    (frontend / "index.html").write_text("<html>synthetic hosted shell</html>")
    app = runtime.create_hosted_application(
        settings, environment, pool(c, "api"), custody, frontend=frontend, clock=clock
    )
    origin = settings.hosted.public_origin
    csrf = {"origin": origin, "x-otm-request": "1"}
    route = "/api/organization/mapping"
    csv = (
        "EMPLOYEE_FULL_NAME,EMAIL,MGR,TOP_MGR\n"
        "Director,director@directory.example.test,,\n"
        "Lead,lead@directory.example.test,director@directory.example.test,"
        "director@directory.example.test\n"
        "Engineer,employee@directory.example.test,lead@directory.example.test,"
        "lead@directory.example.test\n"
    )
    with TestClient(app, base_url=origin) as client:
        assert client.get("/health/ready").status_code == 200
        response = client.post(
            "/api/auth/local/sign-in",
            json={
                "username": "recovery-admin",
                "password": factors.password,
                "totp_code": pyotp.TOTP(seed).at(clock()),
            },
            headers={"origin": origin, "x-otm-request": "1"},
        )
        assert response.status_code == 200
        assert client.get("/api/session").status_code == 200
        assert client.get("/api/administrators").status_code == 200
        initial_response = client.get(route)
        assert initial_response.status_code == 200, initial_response.json().get("code")
        initial = initial_response.json()
        assert initial["available"] and initial["candidate"] is None
        proposed = {
            "context": initial["context"],
            "candidate": {
                "root_email": "director@directory.example.test",
                "segments": [
                    {"label": "Engineering", "leader_email": "lead@directory.example.test"}
                ],
            },
        }
        preview = client.post(route + "/preview", json=proposed, headers=csrf)
        assert preview.status_code == 200
        applied = client.post(
            route + "/apply",
            json={**proposed, "preview_token": preview.json()["preview_token"]},
            headers=csrf,
        )
        assert applied.status_code == 200, applied.json().get("code")
        imported = client.post(
            "/api/organization/feeds",
            content=csv,
            headers={
                **csrf,
                "content-type": "text/csv",
                "x-otm-delivery": str(uuid4()),
            },
        )
        assert imported.status_code == 200, imported.json().get("code")
        assert imported.json()["state"] == "published"
        directory = client.get("/api/organization").json()
        assert directory["employee_count"] == 3 and not directory["absence_eligible"]
        assert "employee@directory.example.test" in {row["email"] for row in directory["items"]}
        from otm.organization.listener import feed_application

        listener = pool(c, "org_feed")
        assert runtime.database_ready(listener)
        source = settings.hosted.organization_source
        binding = (policy.workspace_id, source.source_id, source.population_id)
        clock.return_value += timedelta(seconds=1)
        store = runtime.SqlOrganizationStore(listener, None, clock)
        with TestClient(feed_application(store, binding)) as receiver:
            endpoint = "/internal/v1/organization/feeds"
            headers = {"content-type": "text/csv", "x-otm-delivery": str(uuid4())}
            accepted = receiver.post(endpoint, content=csv, headers=headers)
            assert accepted.status_code == 200, accepted.json()
            clock.return_value += timedelta(seconds=1)
            replay = receiver.post(endpoint, content=csv, headers=headers)
            assert replay.status_code == 200
            assert replay.json() == dict(
                accepted.json(), state="duplicate", original_state="published"
            )
            changed = receiver.post(
                endpoint, content=csv.replace("employee@", "other@"), headers=headers
            )
            assert changed.status_code == 409
        delivery = client.get("/api/email-policy").json()
        assert delivery["effective_test_email"] == settings.mail_policy().email_override
        handle = client.cookies.get(COOKIE_NAME)
    # A later deployment template must never overwrite or change the authority of saved policy.
    new_settings = settings.model_dump()
    new_settings["hosted"]["organization_source"].update(
        source_id="replacement-source", census_contract_confirmed=True
    )
    restarted = runtime.create_hosted_application(
        ApplicationSettings.model_validate(new_settings),
        environment,
        pool(c, "api"),
        custody,
        frontend=frontend,
        clock=clock,
    )
    with TestClient(restarted, base_url=origin) as client:
        client.cookies.set(COOKIE_NAME, handle)
        saved = client.get(route).json()
        assert saved["candidate"]["root_email"] == "director@directory.example.test"
        assert client.get("/api/organization").json()["employee_count"] == 3
        update = {"context": saved["context"], "candidate": saved["candidate"]}
        update["candidate"]["segments"][0]["label"] = "Product Engineering"
        preview = client.post(route + "/preview", json=update, headers=csrf)
        assert preview.status_code == 200
        applied = client.post(
            route + "/apply",
            json={**update, "preview_token": preview.json()["preview_token"]},
            headers=csrf,
        )
        assert applied.status_code == 200, applied.json().get("code")
        assert client.post("/api/logout", headers=csrf).status_code == 204
    with c.migration.connect() as connection:
        assert not connection.scalar(
            text("SELECT has_table_privilege('otm_api', 'public.org_feed', 'DELETE,TRUNCATE')")
        )
        assert not connection.scalar(
            text("SELECT has_column_privilege('otm_api', 'public.org_feed', 'data', 'UPDATE')")
        )
        assert not connection.scalar(
            text("SELECT has_table_privilege('otm_api', 'public.procrastinate_jobs', 'INSERT')")
        )
        for table in ("otm_administrator", "otm_tenancy", "otm_operation", "procrastinate_jobs"):
            assert not connection.scalar(
                text("SELECT has_any_column_privilege('otm_org_feed', :target, 'INSERT,UPDATE')"),
                {"target": "public." + table},
            )
        for column in ("manual_seed_feed_id", "configuration", "configuration_id"):
            assert not connection.scalar(
                text(
                    "SELECT has_column_privilege('otm_org_feed','public.org_workspace',"
                    ":column,'UPDATE')"
                ),
                {"column": column},
            )
        persisted = connection.scalar(
            select(org_workspace.c.configuration).where(org_workspace.c.id == policy.workspace_id)
        )["policy"]
        source = settings.hosted.organization_source
        assert persisted["source_id"] == source.source_id and not persisted["authoritative"]
        recipient = settings.mail_policy().email_override or source.administrator_alert_email
        assert persisted["administrator_recipients"] == [recipient]
        assert (
            connection.scalar(
                text(
                    "SELECT count(*) FROM public.otm_notification_outbox "
                    "WHERE workspace_id=:workspace"
                ),
                {"workspace": policy.workspace_id},
            )
            == 0
        )
    assert TestClient(app).get("/health/ready").status_code == 503


# Native Procrastinate runs the registered UUID handler over verified TLS without provider effects.
def test_hosted_native_worker_tls(migrated, tmp_path):
    c = migrated
    config = Path(__file__).resolve().parents[1] / "config"
    path = tmp_path / "application.toml"
    path.write_text(
        (config / "staging.application.toml").read_text()
        + '\n[recovery_console]\nallowed_cidrs=["198.51.100.0/24"]\n'
    )
    policy = load_settings(config / "application.toml").local_auth.model_copy(
        update={"workspace_id": "hosted-queue-" + uuid4().hex}
    )
    settings = load_settings(path).model_copy(update={"local_auth": policy})
    queue, identifier = runtime.workspace_queue(policy.workspace_id), uuid4()
    native = procrastinate.App(connector=procrastinate.SyncPsycopgConnector())
    with c.migration.begin() as connection:
        native.configure_task(
            runtime.ORGANIZATION_TASK,
            allow_unknown=True,
            queue=queue,
            connection=connection.connection.driver_connection,
        ).defer(operation_id=str(identifier))
    calls = []

    # Only the test handler records receipt; no fake OCI effect or business completion is published.
    def register(app, engine, selected_queue):
        # One explicit synthetic callback is registered for each required fixed task name.
        def handler(operation_id):
            calls.append(operation_id)

        for name in runtime.REQUIRED_OPERATION_TASKS:
            app.task(name=name, queue=selected_queue, retry=False)(handler)

    # Test-only DNS transport override retains HOST as the verified certificate identity.
    def conninfo(**kwargs):
        return make_conninfo(**kwargs, hostaddr="127.0.0.1")

    with patch.object(runtime, "make_conninfo", side_effect=conninfo):
        runtime.run_hosted_worker(
            settings, "staging", pool(c, "worker"), str(c.directory / "ca.crt"), register, once=True
        )
    assert calls == [str(identifier)]
    with c.owner_engine.connect() as connection:
        assert (
            connection.scalar(
                text("SELECT status FROM public.procrastinate_jobs WHERE queue_name=:queue"),
                {"queue": queue},
            )
            == "succeeded"
        )


# Exercise PostgreSQL's real non-superuser role creation rules and future-object inspection
# against a separate empty server. Repeated provisioning must leave the schema untouched.
@pytest.mark.parametrize("tls_database", ["bootstrap"], indirect=True)
def test_database_bootstrap_separate_from_release(tls_database, factors, tmp_path):
    c = tls_database
    admin = "otm_provisioner"
    passwords = {r: c.passwords[r] for r in ROLES}
    credentials = {**passwords, admin: secrets.token_urlsafe(32), "otm_test": c.password}

    # Keep the disposable server on loopback while requiring DNS and CA verification.
    def connect(user, db):
        return psycopg.connect(
            host=HOST,
            hostaddr="127.0.0.1",
            port=c.port,
            dbname=db,
            user=user,
            password=credentials[user],
            sslmode="verify-full",
            sslrootcert=str(c.directory / "ca.crt"),
        )

    with connect("otm_test", "postgres") as root:
        root.execute(
            sql.SQL("CREATE ROLE otm_provisioner LOGIN CREATEDB CREATEROLE PASSWORD {}").format(
                sql.Literal(credentials[admin])
            )
        )
    bootstrap(connect, "staging", admin, passwords)
    with connect("otm_migration", "otm_staging") as owner:
        assert owner.execute(
            "SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace"
        ).fetchone() == (0,)
        owner.execute("CREATE TABLE future_data(id serial primary key)")
        owner.execute("INSERT INTO future_data DEFAULT VALUES")
    with connect(admin, "otm_staging") as inspector:
        assert inspector.execute("SELECT id FROM future_data").fetchone() == (1,)
        assert inspector.execute("SELECT last_value FROM future_data_id_seq").fetchone() == (1,)
    bootstrap(connect, "staging", admin, passwords)
    with connect(admin, "otm_staging") as inspector:
        assert inspector.execute("SELECT id FROM future_data").fetchone() == (1,)
    for role in ROLES[1:]:
        with (
            connect(role, "otm_staging") as runtime,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            runtime.execute("CREATE TABLE denied(id integer)")

    # The next milestone uses only the migration owner and must preserve unrelated data.
    url = URL.create(
        "postgresql+psycopg",
        username="otm_migration",
        password=passwords["otm_migration"],
        host=HOST,
        port=c.port,
        database="otm_staging",
    )
    engine = loopback_dns(
        hosted_engine(
            url.render_as_string(hide_password=False), str(c.directory / "ca.crt"), role="migration"
        )
    )
    try:
        revision = migrate_database(engine, release_inspector=admin, environment="staging")
        assert (
            revision
            and migrate_database(engine, release_inspector=admin, environment="staging") == revision
        )
        with connect(admin, "otm_staging") as inspector:
            assert inspector.execute("SELECT version_num FROM alembic_version").fetchone() == (
                revision,
            )
            assert inspector.execute("SELECT id FROM future_data").fetchone() == (1,)
        api_url = url.set(username="otm_api", password=passwords["otm_api"])
        replicas = loopback_dns(
            hosted_engine(
                api_url.render_as_string(hide_password=False),
                str(c.directory / "ca.crt"),
                role="api",
            )
        )
        try:
            check_replica_race(replicas)
            check_enrollment_hold(replicas)
            check_release_sign_in(engine, replicas, factors, tmp_path)
        finally:
            replicas.dispose()
        with connect("otm_api", "otm_staging") as api:
            assert api.execute("SELECT count(*) FROM otm_tenancy").fetchone() == (0,)
            assert api.execute(
                "SELECT has_table_privilege('otm_operation','INSERT'), "
                "has_table_privilege('procrastinate_jobs','INSERT'), "
                "has_table_privilege('procrastinate_jobs','UPDATE')"
            ).fetchone() == (True, True, False)
        with connect("otm_worker", "otm_staging") as worker:
            assert worker.execute(
                "SELECT has_table_privilege('procrastinate_jobs','UPDATE'), "
                "has_table_privilege('otm_notification_outbox','INSERT'), "
                "has_column_privilege('otm_administrator','status','UPDATE'), "
                "has_table_privilege('otm_local_credential','SELECT')"
            ).fetchone() == (True, True, False, False)
        with connect("otm_migration", "otm_staging") as owner:
            owner.execute("REVOKE SELECT ON public.future_data FROM otm_provisioner")
        with pytest.raises(ValueError, match="ACCESS_MISMATCH"):
            migrate_database(engine, release_inspector=admin, environment="staging")
    finally:
        engine.dispose()


# Competing API replicas may consume each valid callback exactly once under the runtime grants.
def check_replica_race(engine):
    from concurrent.futures import ThreadPoolExecutor

    from otm.auth.corporate_browser import HostedOidcAttempts
    from otm.auth.corporate_enrollment import EnrollmentTarget
    from otm.auth.corporate_oidc import OracleOidcBinding

    target = EnrollmentTarget(
        environment="staging",
        workspace="example",
        domain="example",
        issuer="example",
        app="a" * 32,
        group="b" * 32,
        oidc_client_id="example",
    )
    binding = OracleOidcBinding(
        installation_origin="https://example.apigateway.us-ashburn-1.oci.customer-oci.com",
        provider_origin="https://idcs-example.identity.oraclecloud.com",
        wire_issuer="https://identity.oraclecloud.com/",
        domain_claim="idcs-example",
        corporate_idp="example",
        group=target.group,
        client_id="example",
    )
    attempt, cookie = HostedOidcAttempts(engine, target, binding).begin()
    with pytest.raises(ValueError, match="INVALID"):
        HostedOidcAttempts(engine, target, binding).consume(attempt.state, "x" * 43)

    # Each callback opens its own transaction and holds no process-local coordination.
    def redeem(_):
        try:
            return (
                HostedOidcAttempts(engine, target, binding).consume(attempt.state, cookie)
                == attempt
            )
        except ValueError as error:
            assert str(error) == "OIDC_ATTEMPT_INVALID"
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(redeem, range(2))) == [False, True]


# Failed or uncertain dispatch survives API rollback. A stale reconciler cannot release a new hold.
def check_enrollment_hold(engine):
    from otm.storage.enrollment_hold import EnrollmentHold

    first = EnrollmentHold(engine, "a" * 64)
    second = EnrollmentHold(engine, "a" * 64)
    assert not first.exists()
    first.touch(mode=0o600, exist_ok=False)
    assert second.exists()
    with pytest.raises(FileExistsError):
        second.touch(mode=0o600, exist_ok=False)
    assert second.read_text() is None
    first.write_text("add")
    assert second.read_text() == "add"
    second.unlink()
    second.touch(mode=0o600, exist_ok=False)
    with pytest.raises(ValueError, match="CHANGED"):
        first.unlink()
    with pytest.raises(ValueError, match="CHANGED"):
        first.write_text("remove")
    second.unlink()


# Authenticate through the release role with its actual restricted grants, never the fixture owner.
def check_release_sign_in(owner, api, factors, tmp_path):
    environment = "staging"
    config = Path(__file__).resolve().parents[1] / "config"
    path = tmp_path / "application.toml"
    path.write_text(
        (config / f"{environment}.application.toml").read_text()
        + '\n[recovery_console]\nallowed_cidrs=["198.51.100.0/24"]\n'
    )
    policy = load_settings(config / "application.toml").local_auth.model_copy(
        update={"workspace_id": "hosted-" + uuid4().hex, "issuer": "urn:otm:hosted:" + uuid4().hex}
    )
    settings = load_settings(path).model_copy(update={"local_auth": policy})
    now = datetime.now(UTC)
    clock = Mock(return_value=now)
    custody = FakeMfa()
    repository = SqlLocalAuth(owner, settings, clock)
    existing, operator = repository.operator_status()
    seed = pyotp.random_base32()
    reference = custody.put(seed)
    step = totp_step(seed, pyotp.TOTP(seed).at(now), now, -1)
    repository.enroll(factors.verifier, reference, step, operator, existing)
    clock.return_value = now + timedelta(seconds=30 * (step - int(now.timestamp()) // 30 + 1))
    frontend = tmp_path / "public"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "branding-assets").mkdir()
    (frontend / "branding-assets" / "forge-hammer.png").write_bytes(b"synthetic raster fixture")
    (frontend / "index.html").write_text("<html>synthetic hosted shell</html>")
    app = runtime.create_hosted_application(
        settings, environment, api, custody, frontend=frontend, clock=clock
    )
    origin = settings.hosted.public_origin
    with TestClient(app, base_url=origin) as client:
        assert client.get("/health/ready").status_code == 200
        response = client.post(
            "/api/auth/local/sign-in",
            json={
                "username": "recovery-admin",
                "password": factors.password,
                "totp_code": pyotp.TOTP(seed).at(clock()),
            },
            headers={"origin": origin, "x-otm-request": "1"},
        )
        assert response.status_code == 200
        assert client.get("/api/session").status_code == 200
        assert client.get("/api/administrators").status_code == 200
