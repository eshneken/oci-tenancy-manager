"""Verified hosted database pools, schema/role readiness and single-owner forward migrations."""

import ipaddress
import re
import ssl
from pathlib import Path
from urllib.parse import urlsplit

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from otm.maintenance import database_connection_options
from otm.release_validation import validate_release_settings
from otm.settings import ApplicationSettings


# Require independently selected hosted release settings, never infer the environment from TOML.
def hosted_settings(settings, environment):
    settings = ApplicationSettings.model_validate(settings)
    validate_release_settings(settings, environment, "application")
    if environment not in {"staging", "production"} or settings.hosted is None:
        raise ValueError("HOSTED_CONFIGURATION_REQUIRED")
    host = urlsplit(settings.hosted.public_origin).hostname.rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("HOSTED_PUBLIC_ORIGIN_REQUIRED")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if address.is_loopback or address.is_unspecified:
            raise ValueError("HOSTED_PUBLIC_ORIGIN_REQUIRED")
    return settings


# Use a managed DNS endpoint and explicit valid CA; no local TLS exception or libpq env overrides.
def hosted_connection_options(database_url, ca_file, *, role):
    if role not in {"api", "worker", "migration", "org_feed"}:
        raise ValueError("HOSTED_DATABASE_ROLE_INVALID")
    url, options = database_connection_options(database_url, ca_file)
    if role == "org_feed" and url.username != "otm_org_feed":
        raise ValueError("HOSTED_FEED_DATABASE_ROLE_REQUIRED")
    host = url.host.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("HOSTED_DATABASE_DNS_REQUIRED")
    if (
        host == "localhost"
        or host.endswith(".localhost")
        or "." not in host
        or re.fullmatch(
            r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+",
            host,
        )
        is None
    ):
        raise ValueError("HOSTED_DATABASE_DNS_REQUIRED")
    if (
        not ca_file
        or not Path(ca_file).is_absolute()
        or not 0 < Path(ca_file).stat().st_size <= 1048576
    ):
        raise ValueError("HOSTED_DATABASE_CA_REQUIRED")
    ssl.create_default_context(cafile=ca_file)
    options.update(
        connect_timeout=2,
        sslmode="verify-full",
        sslrootcert=ca_file,
        keepalives=1,
        keepalives_idle=10,
        keepalives_interval=3,
        keepalives_count=3,
        tcp_user_timeout=5000,
    )
    if role == "migration":
        options["options"] = "-c timezone=UTC -c statement_timeout=300000 -c lock_timeout=5000"
    return url, options


# Runtime pools have no overflow; migrations have one connection and independent owner credentials.
def hosted_engine(database_url, ca_file, *, role, pool_size=2):
    if type(pool_size) is not int or not 1 <= pool_size <= 16:
        raise ValueError("HOSTED_DATABASE_POOL_INVALID")
    url, options = hosted_connection_options(database_url, ca_file, role=role)
    return create_engine(
        url,
        connect_args=options,
        hide_parameters=True,
        pool_size=1 if role == "migration" else pool_size,
        max_overflow=0,
        pool_timeout=1,
        # Replace stale idle sockets before handing them out. Never replay a transaction.
        pool_pre_ping=role in {"api", "worker", "org_feed"},
    ).execution_options(otm_hosted_role=role)


# Locate only frozen installed migration assets or this source checkout, never a CWD/env override.
def migration_configuration():
    installed = Path(__file__).resolve().parents[1] / "otm_migrations" / "alembic.ini"
    source = Path(__file__).resolve().parents[2] / "alembic.ini"
    selected = installed if installed.is_file() else source
    if not selected.is_file() or not (selected.parent / "migrations/sql/manifest.json").is_file():
        raise ValueError("HOSTED_MIGRATION_ASSETS_UNAVAILABLE")
    return Config(str(selected))


# Check current schema and non-owner runtime role in one bounded read; failures stay generic.
def database_ready(engine):
    try:
        expected = ScriptDirectory.from_config(migration_configuration()).get_current_head()
        with engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout='1000ms'")
            connection.exec_driver_sql("SET LOCAL lock_timeout='1000ms'")
            if engine.get_execution_options().get("otm_hosted_role") == "org_feed":
                # A feed login must never be able to define its own mapping or manual trust anchor.
                if not connection.scalar(
                    text(
                        "SELECT current_user = 'otm_org_feed' AND session_user = current_user "
                        "AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members "
                        "WHERE member = current_user::regrole) "
                        "AND has_column_privilege('public.org_workspace',"
                        "'applied_version_id','UPDATE') "
                        "AND NOT has_column_privilege('public.org_workspace',"
                        "'configuration','UPDATE') "
                        "AND NOT has_column_privilege('public.org_workspace',"
                        "'manual_seed_feed_id','UPDATE') "
                        "AND NOT has_any_column_privilege('public.otm_tenancy','UPDATE') "
                        "AND NOT has_table_privilege('public.org_workspace','INSERT') "
                        "AND NOT has_any_column_privilege('public.otm_administrator','UPDATE') "
                        "AND NOT has_any_column_privilege('public.otm_operation','INSERT')"
                    )
                ):
                    return False
            row = (
                connection.execute(
                    text(
                        "SELECT (SELECT ssl FROM pg_catalog.pg_stat_ssl "
                        "WHERE pid=pg_backend_pid()) AS transport_secure, "
                        "(SELECT count(*)=1 AND bool_and(version_num=:revision) "
                        "FROM public.alembic_version) AS schema_current, "
                        "NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolbypassrls "
                        "OR pg_catalog.has_schema_privilege(current_user,'public','CREATE') "
                        "OR pg_catalog.pg_has_role(current_user,t.relowner,'MEMBER')) AS safe_role "
                        "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_class t "
                        "WHERE r.rolname=current_user "
                        "AND t.oid=to_regclass('public.otm_administrator')"
                    ),
                    {"revision": expected},
                )
                .mappings()
                .one_or_none()
            )
        return (
            row is not None
            and row["schema_current"] is True
            and row["safe_role"] is True
            and row["transport_secure"] is True
        )
    except Exception:
        return False


# Reuse Alembic's owned-connection transaction; no downgrade, reset, alternate revision or API DDL.
def migrate_database(engine, *, release_inspector=None, environment=None):
    configuration = migration_configuration()
    with engine.begin() as connection:
        allowed = connection.scalar(
            text(
                "SELECT NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolbypassrls) "
                "AND pg_catalog.pg_has_role(current_user,n.nspowner,'MEMBER') "
                "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_namespace n "
                "WHERE r.rolname=current_user AND n.nspname='public'"
            )
        )
        if allowed is not True:
            raise ValueError("DEDICATED_MIGRATION_OWNER_REQUIRED")
        if connection.scalar(text("SELECT pg_try_advisory_xact_lock(5198925,1)")) is not True:
            raise ValueError("SCHEMA_MIGRATION_ALREADY_RUNNING")
        configuration.attributes["connection"] = connection
        if release_inspector is not None:
            if environment not in {"staging", "production"}:
                raise ValueError("HOSTED_MIGRATION_ENVIRONMENT_REQUIRED")
            correct = connection.scalar(
                text(
                    "SELECT current_database()=:expected_database AND current_user='otm_migration' "
                    "AND session_user=current_user AND pg_get_userbyid(datdba)=current_user "
                    "AND (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()) "
                    "FROM pg_database WHERE datname=current_database()"
                ),
                {"expected_database": "otm_" + environment},
            )
            if correct is not True:
                raise ValueError("HOSTED_MIGRATION_TARGET_MISMATCH")
        command.upgrade(configuration, "head")
        revision = ScriptDirectory.from_config(configuration).get_current_head()
        if release_inspector is not None:
            verify_release(connection, revision, release_inspector)
    return revision


# Keep access changes and revision checks under the same advisory lock and transaction.
# The API can enqueue while only the worker may advance native queue state.
def verify_release(connection, revision, inspector):
    if not revision or connection.exec_driver_sql(
        "SELECT version_num FROM public.alembic_version"
    ).scalars().all() != [revision]:
        raise ValueError("STAGING_MIGRATION_HEAD_MISMATCH")
    for statement in (
        "GRANT SELECT ON public.alembic_version,public.otm_administrator TO otm_api,otm_worker",
        "GRANT SELECT ON public.otm_local_credential,public.otm_admin_session,"
        "public.audit_event,public.otm_tenancy,public.otm_operation,"
        "public.otm_operation_step TO otm_api",
        # Operation filters and recovery progress need only these associations and timestamps.
        "GRANT SELECT(id,workspace_id,pending_operation_id) ON public.org_person TO otm_api",
        "GRANT SELECT(first_disclosure_attempt_at,due_at,workspace_id,accepted_operation_id,"
        "credential_id,tenancy_id,exposure_generation) ON public.otm_human_access_grant TO otm_api",
        # The protected administrator trigger reserves local recovery changes for the owner.
        "GRANT INSERT(id,workspace_id,identity_kind,issuer,subject,display_name,email,status,"
        "authorization_revision,created_at,updated_at,revoked_at), UPDATE(status,display_name,"
        "email,authorization_revision,updated_at,revoked_at,group_cleanup_complete) "
        "ON public.otm_administrator TO otm_api",
        "GRANT SELECT,INSERT,UPDATE(action),DELETE ON public.otm_enrollment_hold TO otm_api",
        "GRANT UPDATE(last_totp_step,failed_attempts,failure_window_started_at,retry_after) "
        "ON public.otm_local_credential TO otm_api",
        "GRANT SELECT,INSERT,DELETE ON public.otm_oidc_attempt TO otm_api",
        "GRANT INSERT ON public.otm_admin_session,public.audit_event TO otm_api",
        "GRANT UPDATE(last_seen_at,revoked_at) ON public.otm_admin_session TO otm_api",
    ):
        connection.exec_driver_sql(statement)
    from otm.lifecycle_grants import grant_lifecycle

    grant_lifecycle(connection, hosted=True)
    allowed = connection.scalar(
        text(
            "SELECT NOT EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace "
            "AND relkind IN ('r','p','v','m','f','S') AND NOT CASE WHEN relkind='S' "
            "THEN has_sequence_privilege(:inspector,oid,'SELECT') "
            "ELSE has_table_privilege(:inspector,oid,'SELECT') END) "
            "AND NOT has_schema_privilege('otm_api','public','CREATE') "
            "AND NOT has_schema_privilege('otm_worker','public','CREATE') "
            "AND has_table_privilege('otm_api','public.procrastinate_jobs','INSERT') "
            "AND has_table_privilege('otm_api','public.otm_operation','INSERT') "
            "AND NOT has_table_privilege('otm_api','public.procrastinate_jobs','UPDATE') "
            "AND has_table_privilege('otm_worker','public.procrastinate_jobs','UPDATE') "
            "AND NOT has_table_privilege('otm_worker','public.otm_local_credential','SELECT') "
            "AND NOT has_column_privilege('otm_worker',"
            "'public.otm_administrator','status','UPDATE')"
        ),
        {"inspector": inspector},
    )
    if allowed is not True:
        raise ValueError("STAGING_DATABASE_ACCESS_MISMATCH")
