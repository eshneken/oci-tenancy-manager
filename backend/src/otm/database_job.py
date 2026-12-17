"""Staging-only one-shot access proof and database provisioning entrypoint."""

import base64
import json
import os
import re
from pathlib import Path

import oci
import psycopg

from otm.database_bootstrap import ROLES, bootstrap, require
from otm.platform_auth import oke_signer
from otm.providers.read_backoff_oci import retry_refresh_read

REGION = "us-ashburn-1"
DIRECTORY = Path("/etc/otm/database")


# Use a single CURRENT read per immutable ID. Every retry checks the mounted, immutable
# handoff again. Never retry SQL, login, or a complete credential set on throttling.
def password(client, secret, guard):
    # Preserve the exact IAM denial for negative tests without retrying it.
    def read():
        try:
            return client.get_secret_bundle(
                secret, stage="CURRENT", retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
        except oci.exceptions.ServiceError as error:
            if error.status in (403, 404):
                return error
            raise

    data = retry_refresh_read(read, guard)
    if isinstance(data, oci.exceptions.ServiceError):
        raise data
    require(
        data.secret_id == secret
        and "CURRENT" in data.stages
        and data.secret_bundle_content.content_type == "BASE64"
        and data.version_number > 0,
        "BUNDLE_SCOPE",
    )
    return base64.b64decode(data.secret_bundle_content.content, validate=True).decode()


# Probe only the role's own login first, then prove the same live client is denied the
# other three exact IDs. Never accept a connectivity failure as evidence of isolation.
def qualify(client, refs, role, guard, connect):
    value = password(client, refs[role], guard)
    with connect(role, "otm_staging", value) as db:
        require(
            db.execute("SELECT current_user,current_database()").fetchone()
            == (role, "otm_staging"),
            "LOGIN_SCOPE",
        )
    for name, ref in refs.items():
        if name == role:
            continue
        try:
            password(client, ref, guard)
        except oci.exceptions.ServiceError as exc:
            if exc.status in (403, 404) and exc.code in (
                "NotAuthorizedOrNotFound",
                "NotAuthorized",
            ):
                continue
            raise
        raise ValueError("UNEXPECTED_BUNDLE_ACCESS")


# Verify future inspection ACLs using the real migration owner. The test transaction always
# rolls back, including on a failed assertion. Never drop, replace or migrate application data.
def inspect_access(connect, administrator):
    with connect(ROLES[0], "otm_staging") as db, db.transaction(force_rollback=True):
        require(
            db.execute(
                "SELECT NOT EXISTS (SELECT FROM pg_class "
                "WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','v','m','S'))"
            ).fetchone()
            == (True,),
            "EXPECTED_EMPTY_DATABASE",
        )
        db.execute("CREATE TABLE public.otm_inspection_check (id serial)")
        require(
            db.execute(
                "SELECT has_table_privilege(%s, 'public.otm_inspection_check','SELECT'), "
                "has_sequence_privilege(%s,'public.otm_inspection_check_id_seq','SELECT')",
                (administrator, administrator),
            ).fetchone()
            == (True, True),
            "INSPECTION_ACL",
        )
    with connect(administrator, "otm_staging") as db:
        require(
            db.execute(
                "SELECT to_regclass('public.otm_inspection_check') IS NULL,"
                "has_schema_privilege('public','USAGE')"
            ).fetchone()
            == (True, True),
            "INSPECTION_LOGIN",
        )


# Only the isolated bootstrap service account may obtain the provisioning password.
# Other accounts run a separate limited proof using the same immutable endpoint metadata.
def run(role):
    path = DIRECTORY / "binding.json"
    original = path.read_bytes()
    settings = json.loads(original)
    refs = settings["secrets"]
    admin = settings["administrator"]
    host = settings["host"]
    require(
        role in (*ROLES, "bootstrap")
        and set(refs) == {*ROLES, admin}
        and len(set(refs.values())) == 4
        and all(re.fullmatch(r"ocid1\.vaultsecret\.oc1\.iad\.[a-z0-9.]+", x) for x in refs.values())
        and re.fullmatch(r"[A-Za-z0-9.-]+\.oci\.oraclecloud\.com", host)
        and not any(key.startswith("PG") for key in os.environ),
        "DATABASE_BINDING",
    )
    client = oci.secrets.SecretsClient(
        {"region": REGION},
        signer=oke_signer(REGION),
        retry_strategy=oci.retry.NoneRetryStrategy(),
        timeout=(5, 10),
    )

    # Re-read only local metadata on retries. The Job pins an immutable ConfigMap.
    def guard():
        require(path.read_bytes() == original, "DATABASE_HANDOFF_CHANGED")

    # Never construct a connection URL or expose credentials in process arguments.
    def connect(user, database, value=None):
        guard()
        return psycopg.connect(
            host=host,
            port=5432,
            user=user,
            dbname=database,
            password=values[user] if value is None else value,
            sslmode="verify-full",
            sslrootcert=str(DIRECTORY / "ca.pem"),
            connect_timeout=5,
            options="-c statement_timeout=30000 -c lock_timeout=5000",
        )

    if role != "bootstrap":
        qualify(client, refs, role, guard, connect)
        return
    values = {name: password(client, ref, guard) for name, ref in refs.items()}
    require(len(set(values.values())) == 4, "DUPLICATE_CREDENTIAL")
    bootstrap(connect, "staging", admin, {name: values[name] for name in ROLES})
    inspect_access(connect, admin)


if __name__ == "__main__":
    try:
        run(os.environ["OTM_DATABASE_TASK"])
    except Exception as exc:
        # Restrict logs to exception classes and numeric provider/SQL status.
        print(
            "database_job=failed",
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            exc.status if isinstance(exc, oci.exceptions.ServiceError) else None,
        )
        raise SystemExit(1) from None
    print("database_job=verified")
