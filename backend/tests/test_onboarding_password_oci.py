"""Recovery password checks bind one immutable user/version and never assert Console readiness."""

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4, uuid5

import pytest
from pydantic import SecretStr
from test_onboarding_identity_oci import identity_case
from test_vault_writer_oci import writer_case

from otm.providers.onboarding_password_oci import (
    PASSWORD_STATE,
    ChildRecoveryPasswordBlocked,
    authenticate_recovery_password,
    read_recovery_password_state,
)
from otm.secrets.vault_writer_oci import SecretBinding, SecretReference
from otm.tenancies.setup_oci_inputs import ChildUserInput


# Unit cases compose the two bounded phases; production gives each its durable step callbacks.
def inspect_recovery_password(users, subject, frozen, vault, clock):
    proof = authenticate_recovery_password(
        users, subject, frozen, vault, clock, before_send=Mock(), capture_receipt=Mock()
    )
    return read_recovery_password_state(users, proof, frozen.request)


# Keep all material synthetic/in-memory and record only SDK-shaped exact-child requests.
def password_case():
    c = identity_case("recovery")
    c.subject = c.writer._binding(c.user, c.request)
    c.password = SecretStr("synthetic-recovery-password-material-123456-Aa!")
    c.inputs = ChildUserInput(
        request=c.request,
        credential=SecretReference(
            binding=SecretBinding(
                workspace_id=c.request.workspace_id,
                credential_id=uuid5(c.request.operation_id, "recovery-credential"),
                purpose="recovery-password",
            ),
            secret_ocid=writer_case().secret.id,
            version_number=1,
        ),
        material_digest=hashlib.sha256(c.password.get_secret_value().encode()).hexdigest(),
    )
    c.vault = Mock()
    c.vault.material.return_value = c.password
    c.auth = NS(
        status=201,
        data={
            "type": "User",
            "mappingAttributeValue": c.subject.scim_id,
            "accountRecoveryRequired": False,
        },
    )
    c.state = {
        "active": True,
        "meta": {"version": "synthetic-version"},
        "id": c.subject.scim_id,
        "ocid": c.subject.user_ocid,
        "domainOcid": c.scope.domain_ocid,
        "tenancyOcid": c.scope.tenancy_ocid,
        PASSWORD_STATE: {
            "mustChange": False,
            "expired": False,
            "lastSuccessfulSetDate": "2026-11-29T00:00:00Z",
        },
    }
    c.calls = []

    # SCIM bodies must already be JSON strings at the raw SDK boundary, never form-encoded maps.
    def call(path, method, **kwargs):
        c.calls.append((path, method, kwargs))
        if method == "POST":
            assert path == "/admin/v1/PasswordAuthenticator"
            body = json.loads(kwargs["body"])
            assert (
                body["mappingAttribute"] == "id"
                and body["mappingAttributeValue"] == c.subject.scim_id
            )
            assert body["password"] == c.password.get_secret_value()
            assert body["isPolicyRequired"] is False and body["includeMemberships"] is False
            return c.auth
        assert path == "/admin/v1/Users/" + c.subject.scim_id and method == "GET"
        assert {
            PASSWORD_STATE + ":" + key for key in ("mustChange", "expired", "lastSuccessfulSetDate")
        } <= set(kwargs["query_params"]["attributes"].split(","))
        return NS(data=c.state)

    c.client.base_client.call_api.side_effect = call
    c.clock = lambda: datetime(2026, 11, 30, tzinfo=UTC)
    return c


# Authenticator resource IDs are not treated as user GUIDs; the documented exact input selects it.
def test_recovery_password_authenticates_exact_guid_and_explicit_password_state():
    c = password_case()
    c.auth.data["id"] = "synthetic-authenticator-resource"
    proof = inspect_recovery_password(c.writer, c.subject, c.inputs, c.vault, c.clock)
    assert proof.subject == c.subject and proof.reference == c.inputs.credential
    assert proof.checked_at == c.clock()
    assert c.password.get_secret_value() not in proof.model_dump_json()
    assert c.request.contact.effective_email not in proof.model_dump_json()
    assert [method for _, method, _ in c.calls] == ["GET", "POST", "GET"]
    c.vault.material.assert_called_once_with(c.inputs.credential)
    c.client.create_user.assert_not_called()
    c.identity.upload_api_key.assert_not_called()


# A replacement authenticates its new marker against a staged version of the registered secret.
def test_recovery_password_replacement_reuses_exact_staged_material():
    c = password_case()
    request = c.request.model_copy(update={"operation_id": uuid4()})
    c.user.external_id = request.marker
    subject = c.subject.model_copy(update={"external_id": request.marker})
    inputs = ChildUserInput(
        request=request,
        material_digest=c.inputs.material_digest,
        credential=c.inputs.credential.model_copy(update={"version_number": 2}),
        recovery_registration_id=c.request.operation_id,
    )
    guard = Mock()
    proof = authenticate_recovery_password(
        c.writer,
        subject,
        inputs,
        c.vault,
        c.clock,
        before_send=Mock(),
        capture_receipt=Mock(),
        read_guard=guard,
        candidate=c.password,
    )
    assert proof.subject == subject and proof.reference == inputs.credential
    assert [method for _, method, _ in c.calls] == ["GET", "POST"]
    assert guard.call_count == 2
    c.vault.material.assert_not_called()
    c.identity.get_domain.assert_not_called()


# Wrong material, another account, missing status and incomplete password-state reads fail closed.
@pytest.mark.parametrize(
    "damage",
    [
        "scope",
        "purpose",
        "credential",
        "digest",
        "short",
        "newline",
        "status",
        "type",
        "mapping",
        "recovery",
        "unknown_recovery",
        "guid",
        "ocid",
        "domain",
        "tenancy",
        "expired",
        "must_change",
        "unknown_state",
        "provider",
    ],
)
def test_recovery_password_rejects_unqualified_authentication(damage):
    c = password_case()
    if damage == "scope":
        c.subject = c.subject.model_copy(
            update={"scope": c.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..other"})}
        )
    elif damage == "purpose":
        c.inputs = c.inputs.model_copy(
            update={"request": c.request.model_copy(update={"purpose": "automation"})}
        )
    elif damage == "credential":
        c.inputs = c.inputs.model_copy(update={"credential": None})
    elif damage == "digest":
        c.inputs = c.inputs.model_copy(update={"material_digest": "0" * 64})
    elif damage in {"short", "newline"}:
        c.vault.material.return_value = SecretStr("short" if damage == "short" else "x" * 40 + "\n")
    elif damage == "status":
        c.auth.status = 400
    elif damage == "type":
        c.auth.data["type"] = "App"
    elif damage == "mapping":
        c.auth.data["mappingAttributeValue"] = "a" * 32
    elif damage in {"recovery", "unknown_recovery"}:
        c.auth.data["accountRecoveryRequired"] = True if damage == "recovery" else None
    elif damage in {"guid", "ocid", "domain", "tenancy"}:
        c.state[
            {"guid": "id", "ocid": "ocid", "domain": "domainOcid", "tenancy": "tenancyOcid"}[damage]
        ] = "other"
    elif damage in {"expired", "must_change", "unknown_state"}:
        c.state[PASSWORD_STATE]["expired" if damage != "must_change" else "mustChange"] = (
            None if damage == "unknown_state" else True
        )
    else:
        c.client.base_client.call_api.side_effect = RuntimeError("private provider password echo")
    with pytest.raises(ChildRecoveryPasswordBlocked, match="^CHILD_RECOVERY_PASSWORD_UNVERIFIED$"):
        inspect_recovery_password(c.writer, c.subject, c.inputs, c.vault, c.clock)
    assert sum(method == "POST" for _, method, _ in c.calls) <= 1
    if damage in {"scope", "purpose", "credential"}:
        c.vault.material.assert_not_called()
    c.client.create_user.assert_not_called()


# Even a failing authentication response must receive one properly encoded password JSON request.
def test_password_probe_real_sdk_transports_json_without_retry(monkeypatch):
    from test_oci_write_transport import real_client

    from otm.providers.oci_write_transport import require_write_transport

    c = password_case()
    client, adapter = real_client(monkeypatch, "success")
    c.writer.client, c.writer.transport_guard = client, require_write_transport
    c.writer.inspect = Mock(return_value=c.subject)
    monkeypatch.setattr(
        "otm.providers.onboarding_password_oci._read_password_state",
        Mock(return_value=datetime(2026, 11, 29, tzinfo=UTC)),
    )
    with pytest.raises(ChildRecoveryPasswordBlocked):
        inspect_recovery_password(c.writer, c.subject, c.inputs, c.vault, c.clock)
    assert len(adapter.requests) == 1
    request = adapter.requests[0]
    assert request.method == "POST" and request.url.split("?", 1)[0].endswith(
        "/admin/v1/PasswordAuthenticator"
    )
    assert request.headers["Content-Type"] == "application/scim+json"
    payload = json.loads(request.body)
    assert payload["password"] == c.password.get_secret_value()
    assert payload["mappingAttributeValue"] == c.subject.scim_id


# A later external password reset cannot reuse old authentication evidence as current proof.
def test_recovery_readback_rejects_password_reset_without_another_authentication():
    c = password_case()
    proof = authenticate_recovery_password(
        c.writer, c.subject, c.inputs, c.vault, c.clock, before_send=Mock(), capture_receipt=Mock()
    )
    c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = "2026-11-30T00:00:00Z"
    with pytest.raises(ChildRecoveryPasswordBlocked):
        read_recovery_password_state(c.writer, proof, c.request)
    assert sum(method == "POST" for _, method, _ in c.calls) == 1


# Missing or malformed read-only password-set metadata prevents a credential-bearing request.
@pytest.mark.parametrize("stamp", [None, "", "invalid", 0, True, "2026-12-01T00:00:00Z"])
def test_recovery_requires_qualified_password_set_timestamp(stamp):
    c = password_case()
    c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = stamp
    with pytest.raises(ChildRecoveryPasswordBlocked):
        authenticate_recovery_password(
            c.writer,
            c.subject,
            c.inputs,
            c.vault,
            c.clock,
            before_send=Mock(),
            capture_receipt=Mock(),
        )
    assert not any(method == "POST" for _, method, _ in c.calls)
