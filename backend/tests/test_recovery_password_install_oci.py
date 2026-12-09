"""Permanent recovery installation is separate from account creation and actual authentication."""

import json
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from test_onboarding_password_oci import password_case
from test_setup_oci import setup_case

from otm.providers.onboarding_password_oci import (
    PASSWORD_STATE,
    ChildRecoveryPasswordBlocked,
    install_recovery_password,
    read_accepted_recovery_installation,
    read_installed_recovery_password,
)
from otm.tenancies.identity_setup_oci import install_recovery_credential


# Use the real immutable recovery inputs with a synthetic exact-user SCIM transport.
def install_case():
    c = password_case()
    c.state[PASSWORD_STATE]["mustChange"] = True
    c.puts, c.before, c.capture = [], Mock(), Mock()

    # Server state changes only on the one password changer PUT; reads never mutate it.
    def call(path, method, **kwargs):
        if method == "PUT":
            assert path == "/admin/v1/UserPasswordChanger/" + c.subject.scim_id
            data = json.loads(kwargs["body"])
            assert data["password"] == c.password.get_secret_value()
            assert data["bypassNotification"] is True
            assert kwargs["header_params"]["If-Match"] == "synthetic-version"
            c.puts.append((path, kwargs))
            c.state[PASSWORD_STATE].update(
                mustChange=False, lastSuccessfulSetDate="2026-11-30T00:00:00Z"
            )
            c.state["meta"]["version"] = "installed-version"
            return NS(status=200, data={"id": c.subject.scim_id, "ocid": c.subject.user_ocid})
        assert method == "GET" and path == "/admin/v1/Users/" + c.subject.scim_id
        return NS(data=c.state)

    c.client.base_client.call_api.side_effect = call
    return c


# Acknowledgement selects the exact user; independent reads check cleared flags and new metadata.
def test_install_recovers_must_change_without_asserting_authentication():
    c = install_case()
    receipt = install_recovery_password(
        c.writer,
        c.subject,
        c.inputs,
        c.vault,
        c.clock,
        before_send=c.before,
        capture_receipt=c.capture,
    )
    c.before.assert_called_once()
    c.capture.assert_called_once_with(receipt)
    assert receipt.revision is None and receipt.previous_version == "synthetic-version"
    checked = read_installed_recovery_password(c.writer, receipt, c.request)
    assert checked.revision == "installed-version"
    assert c.password.get_secret_value() not in receipt.model_dump_json()
    assert len(c.puts) == 1


# OCI may stamp the exact acknowledged change a fraction of a second ahead of the worker clock.
@pytest.mark.parametrize(("milliseconds", "accepted"), [(136, True), (251, False)])
def test_installation_readback_has_bounded_clock_skew(milliseconds, accepted):
    c = install_case()
    receipt = install_recovery_password(
        c.writer,
        c.subject,
        c.inputs,
        c.vault,
        c.clock,
        before_send=c.before,
        capture_receipt=c.capture,
    )
    stamp = receipt.checked_at + timedelta(milliseconds=milliseconds)
    c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = stamp.isoformat()
    if accepted:
        checked = read_installed_recovery_password(c.writer, receipt, c.request)
        assert checked.password_set_at == stamp
        c.vault.reference.return_value = c.inputs.credential
        assert read_accepted_recovery_installation(c.writer, checked, c.inputs, c.vault) == checked
    else:
        with pytest.raises(ChildRecoveryPasswordBlocked):
            read_installed_recovery_password(c.writer, receipt, c.request)
    assert len(c.puts) == 1


# Setup accepts verified installation without authentication; unrelated user activity is harmless.
@pytest.mark.parametrize(
    "damage",
    [None, "current", "digest", "reference", "unverified", "reset", "old", "expired", "scope"],
)
def test_accepted_installation_readback_never_authenticates_or_rewrites_password(damage):
    c = install_case()
    receipt = install_recovery_password(
        c.writer,
        c.subject,
        c.inputs,
        c.vault,
        c.clock,
        before_send=c.before,
        capture_receipt=c.capture,
    )
    receipt = read_installed_recovery_password(c.writer, receipt, c.request)
    c.state["meta"]["version"] = "changed-by-console-activity"
    c.vault.reference.return_value = c.inputs.credential
    if damage == "current":
        c.vault.reference.return_value = c.inputs.credential.model_copy(
            update={"version_number": 2}
        )
    elif damage == "digest":
        receipt = receipt.model_copy(update={"material_digest": "0" * 64})
    elif damage == "reference":
        receipt = receipt.model_copy(
            update={"reference": receipt.reference.model_copy(update={"version_number": 2})}
        )
    elif damage == "unverified":
        receipt = receipt.model_copy(update={"revision": None})
    elif damage == "reset":
        c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = "2026-12-01T00:00:00Z"
    elif damage == "old":
        c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = (
            receipt.previous_password_set_at.isoformat()
        )
    elif damage == "expired":
        c.state[PASSWORD_STATE]["expired"] = True
    elif damage == "scope":
        c.state["domainOcid"] = "ocid1.domain.oc1..other"
    c.vault.material.reset_mock()
    if damage is None:
        assert read_accepted_recovery_installation(c.writer, receipt, c.inputs, c.vault) == receipt
    else:
        with pytest.raises(ChildRecoveryPasswordBlocked):
            read_accepted_recovery_installation(c.writer, receipt, c.inputs, c.vault)
    assert len(c.puts) == 1
    c.vault.material.assert_not_called()
    c.client.create_user.assert_not_called()


# The existing durable kernel retains acknowledgement before failed GETs and never repeats the PUT.
def test_password_installation_reconciles_exact_receipt_without_resending():
    c, p = setup_case(), install_case()
    read = p.client.base_client.call_api.side_effect

    # Readback fails after the server accepted the new password; the write receipt survives.
    def failed_read(path, method, **kwargs):
        if method == "GET" and p.puts:
            raise TimeoutError()
        return read(path, method, **kwargs)

    p.client.base_client.call_api.side_effect = failed_read
    assert (
        install_recovery_credential(c.kernel, c.identifier, p.writer, p.inputs, p.subject, p.vault)
        is None
    )
    assert (
        c.steps["oci:set_recovery_password"]["last_outcome"]["safe_code"] == "OCI_SETUP_RECEIPTED"
    )
    p.client.base_client.call_api.side_effect = read
    receipt = install_recovery_credential(
        c.kernel, c.identifier, p.writer, p.inputs, p.subject, p.vault
    )
    assert receipt.revision == "installed-version" and len(p.puts) == 1
    assert c.steps["oci:set_recovery_password"]["state"] == "verified"


# Unsafe material, unknown versions and revoked authority cannot send a password PUT.
@pytest.mark.parametrize(
    "damage", ["digest", "scope", "version", "wildcard", "future", "authority"]
)
def test_password_installation_preflight_fails_without_mutation(damage):
    c = install_case()
    if damage == "digest":
        c.inputs = c.inputs.model_copy(update={"material_digest": "0" * 64})
    elif damage == "scope":
        c.subject = c.subject.model_copy(
            update={
                "scope": c.scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
            }
        )
    elif damage == "version":
        c.state["meta"]["version"] = None
    elif damage == "wildcard":
        c.state["meta"]["version"] = "*"
    elif damage == "future":
        c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = "2026-12-01T00:00:00Z"
    else:
        c.before.side_effect = RuntimeError("revoked")
    with pytest.raises(ChildRecoveryPasswordBlocked):
        install_recovery_password(
            c.writer,
            c.subject,
            c.inputs,
            c.vault,
            c.clock,
            before_send=c.before,
            capture_receipt=c.capture,
        )
    assert not c.puts
    c.capture.assert_not_called()


# A missing or unchanged independently observed version/flag cannot qualify installation.
@pytest.mark.parametrize("damage", ["version", "date", "must_change", "scope", "receipt"])
def test_installation_readback_holds_incomplete_or_changed_state(damage):
    c = install_case()
    receipt = install_recovery_password(
        c.writer,
        c.subject,
        c.inputs,
        c.vault,
        c.clock,
        before_send=c.before,
        capture_receipt=c.capture,
    )
    if damage == "version":
        c.state["meta"]["version"] = receipt.previous_version
    elif damage == "date":
        c.state[PASSWORD_STATE]["lastSuccessfulSetDate"] = (
            receipt.previous_password_set_at.isoformat()
        )
    elif damage == "must_change":
        c.state[PASSWORD_STATE]["mustChange"] = True
    elif damage == "scope":
        c.state["tenancyOcid"] = "ocid1.tenancy.oc1..other"
    else:
        receipt = receipt.model_copy(update={"revision": "other-version"})
    with pytest.raises(ChildRecoveryPasswordBlocked):
        read_installed_recovery_password(c.writer, receipt, c.request)
    assert len(c.puts) == 1
