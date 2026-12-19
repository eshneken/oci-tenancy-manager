"""Exercise the pinned OCI SDK down to the HTTP boundary without delivering mail."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import oci
import pytest
from oci.email_data_plane import models

from otm.notifications.oci_delivery import OciEmailTransport
from otm.platform_auth import RenewingWorkloadSigner
from otm.settings import NotificationSettings


# Exercise suppression, definitive refusals, uncertain outcomes and one successful submission.
@pytest.mark.parametrize(
    "case,expected",
    [
        ("ok", "accepted"),
        ("suppressed", "failed"),
        ("timeout", "uncertain"),
        (429, "failed"),
        (503, "uncertain"),
        (401, "failed"),
        ("empty", "uncertain"),
        ("revoked", "failed"),
        ("api", "failed"),
    ],
)
def test_oci_mail_once(monkeypatch, case, expected):
    monkeypatch.setattr(oci.base_client, "oke_workload_refresh_enabled", False)
    monkeypatch.setenv("OCI_HEADER_PARSING_ERROR_MAX_RETRIES", "0")
    settings = SimpleNamespace(
        environment="staging",
        oci=SimpleNamespace(region="us-ashburn-1"),
        notifications=NotificationSettings(
            sender_name="Example Staging", sender_email="test@example.test"
        ),
    )
    guard = Mock(side_effect=ValueError if case == "revoked" else None)
    signer = (
        None
        if case == "api"
        else Mock(spec=oci.auth.signers.OkeWorkloadIdentityResourcePrincipalSigner)
    )
    transport = OciEmailTransport(settings, "folder", signer, guard)
    envelope = SimpleNamespace(
        recipient="admin@example.test", subject="Test", body="Environment: staging"
    )
    with patch.object(oci.base_client.BaseClient, "call_api") as call:
        call.return_value = SimpleNamespace(
            status=200,
            data=models.EmailSubmittedResponse(
                message_id=None if case == "empty" else "id",
                suppressed_recipients=[models.EmailAddress(email=envelope.recipient)]
                if case == "suppressed"
                else [],
            ),
        )
        if isinstance(case, int):
            call.side_effect = oci.exceptions.ServiceError(case, "error", {}, envelope.recipient)
        if case == "timeout":
            call.side_effect = TimeoutError()
        result = transport.send(envelope)
        assert result.state == expected and envelope.recipient not in repr(result)
        if case in ("revoked", "api"):
            call.assert_not_called()
            assert guard.call_count == int(case == "revoked")
            return
        call.assert_called_once()
        guard.assert_called_once()
        body = call.call_args.kwargs["body"]
        assert body.sender.sender_address.name == "Example Staging"
        assert body.sender.compartment_id == "folder"
        assert [a.email for a in body.recipients.to] == [envelope.recipient]
        assert body.body_text == envelope.body


# Count actual HTTP adapter calls beneath SDK authentication and service retry logic.
@pytest.mark.parametrize("mode", [(401,), (429,), (503,), "headers", "timeout", "revoked"])
def test_no_mail_http_replay(monkeypatch, mode):
    from oci._vendor.requests.adapters import HTTPAdapter
    from test_oci_write_transport import RecordingAdapter

    monkeypatch.setenv("OCI_HEADER_PARSING_ERROR_MAX_RETRIES", "0")
    monkeypatch.setattr(oci.base_client, "oke_workload_refresh_enabled", False)
    signer = Mock(spec=oci.auth.signers.OkeWorkloadIdentityResourcePrincipalSigner)
    delegate = signer
    delegate.api_key = "initial"
    delegate.side_effect = lambda request, enforce_content_headers: request
    signer = RenewingWorkloadSigner(delegate)
    settings = SimpleNamespace(
        environment="staging",
        oci=SimpleNamespace(region="us-ashburn-1"),
        notifications=NotificationSettings(sender_email="test@example.test"),
    )
    adapter = RecordingAdapter(mode)
    guard = Mock()
    if mode == "revoked":
        delegate.get_security_token.side_effect = lambda: setattr(delegate, "api_key", "next")
        guard.side_effect = [True, False]
    transport = OciEmailTransport(settings, "folder", signer, guard)
    envelope = SimpleNamespace(recipient="admin@example.test", subject="Test", body="Test")
    with patch.object(
        HTTPAdapter, "send", side_effect=TimeoutError if mode == "timeout" else adapter.send
    ) as send:
        result = transport.send(envelope)
    delegate.get_security_token.assert_called_once()
    delegate.refresh_security_token.assert_not_called()
    if mode == "revoked":
        assert guard.call_count == 2
        send.assert_not_called()
        assert result.state != "accepted"
        return
    send.assert_called_once()
    assert send.call_args.args[0].method == "POST"
    assert result.state == ("failed" if mode in ((401,), (429,)) else "uncertain")
