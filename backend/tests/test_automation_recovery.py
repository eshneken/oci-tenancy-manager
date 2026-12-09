"""Verify that manual automation recovery reads only the registered OCI identity and key."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from test_auth_http import ORIGIN, cookie
from test_credential_runtime_oci import credential_runtime_case
from test_sessions import session_case

from otm.app import create_app
from otm.auth.http import BrowserSettings
from otm.storage.organization import OrganizationConflict
from otm.tenancies.automation_recovery import (
    AutomationRecoveryPreview,
    AutomationRecoveryVerification,
    OciAutomationRecovery,
)
from otm.tenancies.contracts import ActionReceipt
from otm.tenancies.http import workflow_router

__all__ = ["session_case"]


# Back the review with real registration records and replace only the provider transport.
def recovery_case(monkeypatch):
    c = credential_runtime_case(monkeypatch)
    c.child = {"name": "example", "status": "active", "operation_id": None, "revision": 1}
    c.principal = SimpleNamespace(session=SimpleNamespace(id=uuid4()))
    c.signing_keys = Mock()
    c.signing_keys.rows.return_value = c.child, c.head
    c.signing_keys.store._write.side_effect = lambda _: nullcontext(
        (c.connection, c.key.version.target.workspace_id, c.runtime.clock())
    )
    c.service = OciAutomationRecovery(c.signing_keys, c.runtime)
    return c


# A preview derives an RSA public key from OCI custody and serializes no private material.
def test_existing_automation_preview_is_public_only(monkeypatch):
    c = recovery_case(monkeypatch)
    material = c.runtime.signing.material(c.key.version)
    view = c.service.preview(c.principal, c.key.version.target.tenancy_id)
    assert view.user_ocid == c.key.version.target.provider_ocid
    assert view.fingerprint == c.key.version.fingerprint
    assert view.public_key == material.public_pem.get_secret_value()
    assert "PRIVATE KEY" not in view.model_dump_json()
    c.factory.assert_not_called()


# Changed scope or authority blocks the proof before any signer is constructed.
@pytest.mark.parametrize("changed", ["child", "actor", "busy"])
def test_automation_recovery_preview_rejects_changes(monkeypatch, changed):
    c = recovery_case(monkeypatch)
    identity = c.key.version.target.tenancy_id
    view = c.service.preview(c.principal, identity)
    if changed == "child":
        c.child["revision"] += 1
    elif changed == "actor":
        c.principal.session.id = uuid4()
    else:
        c.child["operation_id"] = uuid4()
    with pytest.raises(OrganizationConflict, match="AUTOMATION_RECOVERY_"):
        c.service.verify(
            c.principal, identity, AutomationRecoveryVerification(preview_hash=view.preview_hash)
        )
    c.factory.assert_not_called()


# Validate the exact account, both admin assignments and seeded root policy before success.
@pytest.mark.parametrize("failure", [None, "membership", "domain", "policy", "authenticate"])
def test_verify_requires_oci_access(monkeypatch, failure):
    c = recovery_case(monkeypatch)
    c.runtime.clients = Mock()
    users = c.runtime.clients.return_value
    c.runtime.signing.material = Mock(
        return_value=SimpleNamespace(public_pem=SecretStr("synthetic"))
    )
    verifier = Mock()
    monkeys = "otm.tenancies.automation_recovery."
    monkeypatch.setattr(monkeys + "OciPresenceDetails", verifier)
    detail = verifier.return_value
    detail.group_assignment.return_value = "missing" if failure == "membership" else "verified"
    detail.role_assignment.return_value = "missing" if failure == "domain" else "verified"
    root = Mock(side_effect=ValueError("Invalid root policy") if failure == "policy" else None)
    monkeypatch.setattr(monkeys + "verify_root_administration_policy", root)
    if failure == "authenticate":
        users.inspect.side_effect = oci.exceptions.ServiceError(401, "NotAuthenticated", {}, "")
    identity = c.key.version.target.tenancy_id
    digest = c.service.context(c.principal, identity)[-1]
    result = c.service.verify(
        c.principal, identity, AutomationRecoveryVerification(preview_hash=digest)
    )
    assert result.verified is (failure is None)
    c.runtime.signing.material.assert_called_once()
    users.inspect.assert_called_once()
    assert root.call_count == (1 if failure in (None, "policy") else 0)


# The API admits only the active administrator, local tenancy path and same-origin closed proof.
def test_automation_recovery_http(session_case):
    boundary = Mock()
    child = uuid4()
    digest = "a" * 64
    boundary.automation_recovery.preview.return_value = AutomationRecoveryPreview(
        tenancy_id=child,
        tenancy_name="Synthetic",
        user_ocid="ocid1.user.oc1..example",
        user_name="otm-automation",
        fingerprint="example",
        public_key="synthetic public value",
        preview_hash=digest,
    )
    boundary.automation_recovery.start_replacement.return_value = ActionReceipt(
        operation_id=child, provider_mode="oci", state="queued", accepted_at=session_case.clock()
    )
    app = create_app(session_case.service, BrowserSettings(public_origin=ORIGIN))
    app.include_router(workflow_router(boundary))
    path = f"/api/tenancies/{child}/automation-recovery"
    headers = {**cookie(session_case), "Origin": ORIGIN, "X-OTM-Request": "1"}
    command = {
        "preview_hash": digest,
        "user_ocid": "ocid1.user.oc1..replacement",
        "client_request_key": str(uuid4()),
        "acknowledged": True,
    }
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get(path).status_code == 401
        response = client.get(path, headers=cookie(session_case))
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert set(response.json()) == {
            "tenancy_id",
            "tenancy_name",
            "user_ocid",
            "user_name",
            "fingerprint",
            "public_key",
            "preview_hash",
        }
        assert client.post(path, headers=cookie(session_case), json=command).status_code == 403
        assert (
            client.post(path, headers=headers, json={**command, "arbitrary": "foreign"}).status_code
            == 400
        )
        boundary.automation_recovery.start_replacement.assert_not_called()
        assert client.post(path, headers=headers, json=command).json()["operation_id"] == str(child)
        assert boundary.automation_recovery.start_replacement.call_args.args[1] == child
        boundary.automation_recovery.preview.side_effect = OrganizationConflict("TENANCY_NOT_FOUND")
        response = client.get(path, headers=cookie(session_case))
        assert response.status_code == 404 and response.headers["Cache-Control"] == "no-store"
        boundary.automation_recovery = None
        assert client.get(path, headers=cookie(session_case)).status_code == 409
        assert client.post(path, headers=headers, json=command).status_code == 409


# Empty heads and inconsistent persisted credential snapshots cannot select a Vault version.
@pytest.mark.parametrize("damage", ["empty", "changed"])
def test_preview_refuses_unqualified_custody(monkeypatch, damage):
    c = recovery_case(monkeypatch)
    if damage == "empty":
        monkeypatch.setattr(
            "otm.tenancies.automation_recovery.current_key", Mock(return_value=None)
        )
    else:
        c.runtime.source = Mock(return_value=(c.genesis, {"current_hash": "changed"}))
    c.runtime.signing.material = Mock()
    with pytest.raises(OrganizationConflict, match="AUTOMATION_RECOVERY_"):
        c.service.preview(c.principal, c.key.version.target.tenancy_id)
    c.runtime.signing.material.assert_not_called()


# A tenancy revision change while loading key custody prevents public export and proof continuation.
@pytest.mark.parametrize("verify", [False, True])
def test_recovery_reauthorizes_before_provider_egress(monkeypatch, verify):
    c = recovery_case(monkeypatch)
    identity = c.key.version.target.tenancy_id

    # Simulate a change after the request selected custody but before its first provider read.
    def material(version, *, read_guard):
        assert version == c.key.version
        c.child["revision"] += 1
        read_guard()

    c.runtime.signing.material = Mock(side_effect=material)
    with pytest.raises(OrganizationConflict, match="AUTOMATION_RECOVERY_CONTEXT_CHANGED"):
        if verify:
            digest = c.service.context(c.principal, identity)[-1]
            c.service.verify(
                c.principal, identity, AutomationRecoveryVerification(preview_hash=digest)
            )
        else:
            c.service.preview(c.principal, identity)
    c.factory.assert_not_called()
