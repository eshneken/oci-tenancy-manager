"""First recovery enrollment over an existing, loopback-only Bastion forward."""

import argparse
import getpass
import json
import os
import sys
import tempfile
import warnings
from datetime import UTC, datetime
from pathlib import Path

import oci
from alembic.script import ScriptDirectory
from sqlalchemy import URL, create_engine

from otm.auth.local import password_verifier, totp_step
from otm.hosted_database import hosted_settings, migration_configuration
from otm.secrets.hosted_mfa import HostedMfaReader
from otm.secrets.vault_oci import OciVaultReader
from otm.settings import load_settings
from otm.storage.local_auth import SqlLocalAuth


# Reject mismatches before revealing any factor or writing an administrator.
def require(ok):
    if not ok:
        raise ValueError("RECOVERY_BINDING")


# Use aware UTC for both MFA verification and the transactional grant.
def now():
    return datetime.now(UTC)


# Existing administrators cannot be reset through this first-use procedure.
def enroll(repo, reader):
    existing, operator = repo.operator_status()
    require(existing is None)
    password = getpass.getpass("New recovery password (15–128 characters): ")
    require(password == getpass.getpass("Confirm recovery password: "))
    verifier = password_verifier(password)
    reference = f"oci-vault:{reader.secret_ocid}:1"
    seed = reader.get(reference)
    with open("/dev/tty", "w", encoding="utf8") as terminal:
        print("Enter this setup key privately in your authenticator:", seed, file=terminal)
    step = totp_step(seed, getpass.getpass("Authenticator code: "), now(), -1)
    require(step is not None)
    repo.enroll(verifier, reference, step, operator, expected=None)


# Require the exact application settings, verified TLS endpoint and migration owner.
def bootstrap(folder, environment, profile):
    require(sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty())
    require(not any(key.startswith("PG") for key in os.environ))
    warnings.simplefilter("error", getpass.GetPassWarning)
    api = json.loads((folder / "api.json").read_bytes())["data"]
    db = json.loads((folder / "database.json").read_bytes())["data"]
    binding = json.loads(db["binding.json"])
    toml = folder / "application.toml"
    require(api["application.toml"].encode() == toml.read_bytes())
    settings = hosted_settings(load_settings(toml), environment)
    config = oci.config.from_file(profile_name=profile)
    require(
        config["tenancy"] == settings.oci.tenancy_ocid
        and config["region"] == settings.oci.region == "us-ashburn-1"
        and binding["environment"] == environment
        and settings.local_auth.workspace_id == "otm-" + environment
        and settings.local_auth.issuer == "urn:otm:local:" + environment
        and binding["host"].endswith(".postgresql.us-ashburn-1.oci.oraclecloud.com")
    )
    signer = oci.auth.signers.SecurityTokenSigner(
        Path(config["security_token_file"]).expanduser().read_text().strip(),
        oci.signer.load_private_key_from_file(config["key_file"]),
    )
    options = dict(signer=signer, retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(5, 10))
    metadata = oci.vault.VaultsClient(config, **options)
    bundles = oci.secrets.SecretsClient(config, **options)
    compartment = api["OTM_APPLICATION_VAULT_COMPARTMENT_OCID"]
    app_vault = api["OTM_APPLICATION_VAULT_OCID"]
    db_id = binding["secrets"]["otm_migration"]
    mfa_id = api["OTM_MFA_SECRET_OCID"]

    # Verify names here. The custody reader rechecks scope before use without a retry guard.
    def scoped_reader(identifier, purpose):
        item = metadata.get_secret(identifier).data
        require(
            item.id == identifier
            and item.secret_name == f"otm-{environment}-{purpose}"
            and item.compartment_id == compartment
            and item.lifecycle_state == "ACTIVE"
            and (item.vault_id == app_vault) == (purpose == "recovery-mfa")
        )
        return OciVaultReader(
            dict(region=config["region"], compartment_ocid=compartment, vault_ocid=item.vault_id),
            metadata,
            bundles,
        )

    reader = HostedMfaReader(scoped_reader(mfa_id, "recovery-mfa"), mfa_id)
    credential = scoped_reader(db_id, "database-migration").current(db_id)
    url = URL.create(
        "postgresql+psycopg",
        username="otm_migration",
        password=credential.value.get_secret_value(),
        host=binding["host"],
        port=15432,
        database="otm_" + environment,
    )
    with tempfile.TemporaryDirectory(dir=folder) as temporary:
        ca = Path(temporary) / "ca.pem"
        ca.write_text(db["ca.pem"])
        engine = create_engine(
            url,
            hide_parameters=True,
            connect_args=dict(
                hostaddr="127.0.0.1", sslmode="verify-full", sslrootcert=str(ca), connect_timeout=5
            ),
        )
        try:
            head = ScriptDirectory.from_config(migration_configuration()).get_current_head()
            with engine.connect() as connection:
                row = connection.exec_driver_sql(
                    "SELECT current_database(),session_user,version_num FROM public.alembic_version"
                ).one()
                require(head and tuple(row) == (url.database, url.username, head))
            enroll(SqlLocalAuth(engine, settings, now), reader)
        finally:
            engine.dispose()


# Avoid reflecting user inputs, connection strings, factors or SDK diagnostics on failure.
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True, choices=["staging", "production"])
    parser.add_argument("--bindings", required=True, type=Path)
    parser.add_argument("--profile", required=True)
    args = parser.parse_args()
    try:
        bootstrap(args.bindings, args.environment, args.profile)
    except Exception as error:
        sys.exit(f"{type(error).__name__}: check binding, session, tunnel and enrollment state.")
    print("Recovery administrator initialized. Use the next authenticator code to sign in.")
