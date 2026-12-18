"""Exercise hosted provisioning boundaries without real database or Vault credentials."""

import base64
import json
import secrets
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import oci
import pytest

from otm import database_bootstrap as db
from otm import database_job as job


# Simulate a new role set and one recovery pass. A conflicting marker must stop before DDL.
@pytest.mark.parametrize("existing", [False, True])
def test_bootstrap_roles(existing):
    admin, owner = MagicMock(), MagicMock()
    values = {r: secrets.token_hex(20) for r in db.ROLES}
    admin.execute.return_value.fetchone.side_effect = [
        ("operator", "postgres", True),
        (db.OWNER,) if existing else None,
    ]
    admin.execute.return_value.fetchall.return_value = (
        [(role, "otm-staging-database", True) for role in db.ROLES] if existing else []
    )
    owner.execute.return_value.fetchone.return_value = ("otm_staging", db.OWNER, True)
    sessions = {"operator": admin, db.OWNER: owner}
    for name in db.ROLES[1:]:
        sessions[name] = MagicMock()
        sessions[name].execute.return_value.fetchone.return_value = (name, "otm_staging", False)
    for connection in sessions.values():
        connection.__enter__.return_value = connection
    db.bootstrap(lambda name, database: sessions[name], "staging", "operator", values)
    assert admin.pgconn.encrypt_password.call_count == (0 if existing else 3)
    with pytest.raises(ValueError, match="ROLE_CONFLICT"):
        db.ensure_roles(admin, values, "wrong", True)


# Represent exactly one immutable Vault version without embedding a usable password.
def bundle(ref):
    content = SimpleNamespace(
        content_type="BASE64",
        content=base64.b64encode(secrets.token_bytes(24).hex().encode()).decode(),
    )
    return SimpleNamespace(
        data=SimpleNamespace(
            secret_id=ref, stages=["CURRENT"], version_number=1, secret_bundle_content=content
        )
    )


# A throttle affects only the current read. Expected denials must not consume the retry budget.
def test_vault_retry(monkeypatch):
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    client = Mock()
    client.get_secret_bundle.side_effect = [
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, ""),
        bundle("one"),
        oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, ""),
    ]
    connect = MagicMock()
    connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (
        "otm_api",
        "otm_staging",
    )
    job.qualify(client, {"otm_api": "one", "other": "two"}, "otm_api", Mock(), connect)
    assert [c.args[0] for c in client.get_secret_bundle.call_args_list] == ["one", "one", "two"]
    client.get_secret_bundle.side_effect = [bundle("one"), bundle("two")]
    with pytest.raises(ValueError, match="UNEXPECTED"):
        job.qualify(client, {"otm_api": "one", "other": "two"}, "otm_api", Mock(), connect)


# Bind a standalone bootstrap invocation to the reviewed DNS endpoint and four distinct IDs.
def test_job(tmp_path, monkeypatch):
    refs = {
        name: "ocid1.vaultsecret.oc1.iad.synthetic" + str(i)
        for i, name in enumerate((*db.ROLES, "operator"))
    }
    (tmp_path / "binding.json").write_text(
        json.dumps(dict(host="db.oci.oraclecloud.com", administrator="operator", secrets=refs))
    )
    monkeypatch.setattr(job, "DIRECTORY", tmp_path)
    monkeypatch.setattr(job, "oke_signer", Mock())
    monkeypatch.setattr(job.os, "environ", {})
    client = Mock()
    client.get_secret_bundle.side_effect = lambda ref, **kw: bundle(ref)
    monkeypatch.setattr(job.oci.secrets, "SecretsClient", Mock(return_value=client))
    run = Mock()
    monkeypatch.setattr(job, "bootstrap", run)
    connect = MagicMock()
    connect.return_value.__enter__.return_value.execute.return_value.fetchone.side_effect = [
        (True,),
        (True, True),
        (True, True),
    ]
    monkeypatch.setattr(job.psycopg, "connect", connect)
    job.run("bootstrap")
    assert run.call_count == 1 and client.get_secret_bundle.call_count == 4
    assert connect.call_args.kwargs["sslmode"] == "verify-full"


# The release owner uses one Vault read, no administrator access and no implicit retry on failure.
@pytest.mark.parametrize("fails", [False, True])
def test_migration_credential_scope(tmp_path, monkeypatch, fails):
    refs = {
        name: "ocid1.vaultsecret.oc1.iad.synthetic" + str(i)
        for i, name in enumerate((*db.ROLES, "operator"))
    }
    (tmp_path / "binding.json").write_text(
        json.dumps(dict(host="db.oci.oraclecloud.com", administrator="operator", secrets=refs))
    )
    monkeypatch.setattr(job, "DIRECTORY", tmp_path)
    monkeypatch.setattr(job, "oke_signer", Mock())
    monkeypatch.setattr(job.os, "environ", {})
    client = Mock()
    client.get_secret_bundle.return_value = bundle(refs["otm_migration"])
    monkeypatch.setattr(job.oci.secrets, "SecretsClient", Mock(return_value=client))
    engine = Mock()
    factory = Mock(return_value=engine)
    monkeypatch.setattr(job, "hosted_engine", factory)
    migrate = Mock(return_value="synthetic", side_effect=RuntimeError if fails else None)
    monkeypatch.setattr(job, "migrate_database", migrate)
    monkeypatch.setattr(job, "bootstrap", Mock(side_effect=AssertionError))
    if fails:
        with pytest.raises(RuntimeError):
            job.run("migrate")
    else:
        job.run("migrate")
    assert client.get_secret_bundle.call_count == 1
    assert client.get_secret_bundle.call_args.args == (refs["otm_migration"],)
    assert factory.call_args.kwargs == {"role": "migration"}
    migrate.assert_called_once_with(engine, release_inspector="operator", environment="staging")
    engine.dispose.assert_called_once()


# Each deployment must use its own login and one authorized read, even with a shared binding.
@pytest.mark.parametrize("role", ["api", "worker"])
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_hosted_runtime_credential_scope(tmp_path, monkeypatch, environment, role):
    build = job.workload_api_engine if role == "api" else job.workload_worker_engine
    refs = {
        name: "ocid1.vaultsecret.oc1.iad.synthetic" + str(i)
        for i, name in enumerate((*db.ROLES, "operator"))
    }
    (tmp_path / "binding.json").write_text(
        json.dumps(
            dict(
                environment=environment,
                host="db.oci.oraclecloud.com",
                administrator="operator",
                secrets=refs,
            )
        )
    )
    monkeypatch.setattr(job, "DIRECTORY", tmp_path)
    monkeypatch.setattr(job.os, "environ", {})
    client = Mock()
    client.get_secret_bundle.return_value = bundle(refs["otm_" + role])
    signer = Mock()
    sdk = Mock(return_value=client)
    monkeypatch.setattr(job.oci.secrets, "SecretsClient", sdk)
    factory = Mock()
    monkeypatch.setattr(job, "hosted_engine", factory)
    other = "production" if environment == "staging" else "staging"
    with pytest.raises(ValueError, match="DATABASE_BINDING"):
        build(signer, 4, other)
    sdk.assert_not_called()
    assert build(signer, 4, environment) is factory.return_value
    assert factory.call_args.args[0].endswith("/otm_" + environment)
    assert sdk.call_args.kwargs["signer"] is signer
    assert client.get_secret_bundle.call_count == 1
    assert client.get_secret_bundle.call_args.args == (refs["otm_" + role],)
    assert factory.call_args.kwargs == dict(role=role, pool_size=4)
    assert factory.call_args.args[0].startswith("postgresql+psycopg://otm_" + role + ":")
