"""Verify parent-only invitation dispatch, exact readback and durable no-resend behavior."""

from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest

from otm.providers.import_invitation_oci import (
    ImportInvitationAccessRequired,
    ensure_import_invitation,
)
from otm.providers.inspection_contracts import InspectionTarget

TARGET = InspectionTarget(
    parent_tenancy_ocid="ocid1.tenancy.oc1..parent",
    organization_id="synthetic-org",
    tenancy_ocid="ocid1.tenancy.oc1..child",
)


# Model an exact OCI response without connecting to a destination or exposing credentials.
def invitation(**values):
    return NS(
        **(
            {
                "id": "ocid1.organizationssenderinvitation.oc1..synthetic",
                "compartment_id": TARGET.parent_tenancy_ocid,
                "recipient_tenancy_id": TARGET.tenancy_ocid,
                "status": "PENDING",
                "lifecycle_state": "ACTIVE",
                "recipient_invitation_id": "ocid1.organizationsrecipientinvitation.oc1..synthetic",
            }
            | values
        )
    )


# Acknowledgement precedes readback, and an uncertain write leaves the same reservation held.
@pytest.mark.parametrize("failure", [False, True])
def test_invitation_sends_once_and_reads_the_exact_sender_id(monkeypatch, failure):
    client, guard, reserve, acknowledge = Mock(), Mock(), Mock(), Mock()
    row = invitation()
    token = uuid4()
    reserve.side_effect = [token, None]
    client.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[]))
    client.create_sender_invitation.return_value = NS(data=row)
    client.get_sender_invitation.return_value = NS(data=row)
    if failure:
        client.create_sender_invitation.side_effect = TimeoutError("synthetic timeout")
    monkeypatch.setattr("otm.providers.import_invitation_oci.require_write_transport", Mock())
    first = ensure_import_invitation(
        client, TARGET, guard, reserve, acknowledge, tenancy_name="external-tenancy"
    )
    assert first.state == ("pending" if failure else "sent")
    client.create_sender_invitation.assert_called_once()
    details = client.create_sender_invitation.call_args.args[0]
    assert details.recipient_tenancy_id == TARGET.tenancy_ocid
    assert details.compartment_id == TARGET.parent_tenancy_ocid
    assert details.display_name == "external-tenancy"
    assert client.create_sender_invitation.call_args.kwargs["opc_retry_token"] == str(token)
    if failure:
        acknowledge.assert_not_called()
        client.get_sender_invitation.assert_not_called()
    else:
        acknowledge.assert_called_once_with(token, row.id)
        client.get_sender_invitation.assert_called_once()
        assert client.get_sender_invitation.call_args.args == (row.id,)
        assert first.recipient_invitation_id == row.recipient_invitation_id
    assert (
        ensure_import_invitation(
            client, TARGET, guard, reserve, acknowledge, tenancy_name="external-tenancy"
        ).state
        == "pending"
    )
    client.create_sender_invitation.assert_called_once()


# Refresh accepts only complete, exact observations and never issues another create request.
@pytest.mark.parametrize(
    "case", ["accepted", "expired", "wrong_parent", "unknown_recipient", "ambiguous", "denied"]
)
def test_observe_invitation_only_checks_the_exact_target(case):
    client = Mock()
    row = invitation(status="ACCEPTED" if case == "accepted" else "PENDING")
    items = {
        "expired": [invitation(status="EXPIRED")],
        "wrong_parent": [invitation(compartment_id="ocid1.tenancy.oc1..foreign")],
        "unknown_recipient": [invitation(recipient_tenancy_id=None)],
        "ambiguous": [row, invitation(id="another")],
    }.get(case, [row])
    client.list_sender_invitations.return_value = NS(headers={}, data=NS(items=items))
    client.get_sender_invitation.return_value = NS(data=row)
    if case == "denied":
        denied = oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic")
        client.list_sender_invitations.side_effect = denied
        with pytest.raises(ImportInvitationAccessRequired):
            ensure_import_invitation(client, TARGET, Mock(), None, Mock())
        client.list_sender_invitations.assert_called_once()
    elif case in {"wrong_parent", "unknown_recipient", "ambiguous"}:
        with pytest.raises(ValueError, match="OCI_IMPORT_INVITATION_UNVERIFIED"):
            ensure_import_invitation(client, TARGET, Mock(), None, Mock())
    else:
        observed = ensure_import_invitation(client, TARGET, Mock(), None, Mock())
        assert observed.state == ("needs_attention" if case == "expired" else "accepted")
    client.create_sender_invitation.assert_not_called()


# An older invitation for another child must not block, satisfy, or duplicate this child's send.
@pytest.mark.parametrize("already_sent", [False, True])
def test_sender_list_may_include_unrelated_parent_invitations(monkeypatch, already_sent):
    client, reserve, acknowledge = Mock(), Mock(return_value=uuid4()), Mock()
    own = invitation()
    foreign = invitation(
        id="synthetic-unrelated-sender",
        status="ACCEPTED",
        recipient_tenancy_id="ocid1.tenancy.oc1..foreign",
    )
    client.list_sender_invitations.return_value = NS(
        headers={}, data=NS(items=[foreign, own] if already_sent else [foreign])
    )
    client.create_sender_invitation.return_value = NS(data=own)
    client.get_sender_invitation.return_value = NS(data=own)
    monkeypatch.setattr("otm.providers.import_invitation_oci.require_write_transport", Mock())
    result = ensure_import_invitation(
        client, TARGET, Mock(), reserve, acknowledge, tenancy_name="canonical"
    )
    assert result.state == "sent"
    assert result.recipient_invitation_id == own.recipient_invitation_id
    assert client.get_sender_invitation.call_args.args == (own.id,)
    if already_sent:
        reserve.assert_not_called()
        client.create_sender_invitation.assert_not_called()
    else:
        reserve.assert_called_once_with(frozenset())
        client.create_sender_invitation.assert_called_once()
        assert (
            client.create_sender_invitation.call_args.args[0].recipient_tenancy_id
            == TARGET.tenancy_ocid
        )


# Poll only the exact sender after a successful create, and return pending after three retries.
@pytest.mark.parametrize("ready", [True, False])
def test_send_waits_for_recipient_confirmation(monkeypatch, ready):
    client, guard, reserve, acknowledge = Mock(), Mock(), Mock(return_value=uuid4()), Mock()
    row = invitation()
    pending = NS(data=invitation(recipient_invitation_id=None))
    client.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[]))
    client.create_sender_invitation.return_value = NS(data=row)
    client.get_sender_invitation.side_effect = (
        [pending, pending, NS(data=row), pending] if ready else [pending] * 4
    )
    sleep = Mock()
    monkeypatch.setattr("otm.providers.import_invitation_oci.require_write_transport", Mock())
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", sleep)
    result = ensure_import_invitation(
        client, TARGET, guard, reserve, acknowledge, tenancy_name="canonical"
    )
    assert result.state == ("sent" if ready else "pending")
    assert client.get_sender_invitation.call_count == (3 if ready else 4)
    assert all(call.args == (row.id,) for call in client.get_sender_invitation.call_args_list)
    assert sleep.call_count == (2 if ready else 3)
    client.list_sender_invitations.assert_called_once()
    client.create_sender_invitation.assert_called_once()


# A missing name for a new send cannot consume the durable reservation.
def test_new_invitation_requires_name_before_reservation():
    client, reserve = Mock(), Mock()
    client.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[]))
    with pytest.raises(ValueError, match="OCI_IMPORT_INVITATION_NAME_REQUIRED"):
        ensure_import_invitation(client, TARGET, Mock(), reserve, Mock())
    reserve.assert_not_called()
    client.create_sender_invitation.assert_not_called()


# Preserve a verified inventory page when a later page throttles, and fence ambiguous pages.
@pytest.mark.parametrize("mode", ["throttled", "duplicate", "cycle"])
def test_invitation_inventory_resumes_only_the_affected_page(monkeypatch, mode):
    client = Mock()
    old = invitation(status="EXPIRED")
    current = invitation(id="synthetic-current")
    first = NS(headers={"opc-next-page": "second"}, data=NS(items=[old]))
    second = NS(
        headers={"opc-next-page": "second"} if mode == "cycle" else {},
        data=NS(items=[old] if mode == "duplicate" else [current]),
    )
    throttle = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")
    client.list_sender_invitations.side_effect = (
        [first, throttle, second] if mode == "throttled" else [first, second]
    )
    client.get_sender_invitation.return_value = NS(data=current)
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    if mode == "throttled":
        assert ensure_import_invitation(client, TARGET, Mock(), None, Mock()).state == "sent"
        client.get_sender_invitation.assert_called_once()
    else:
        with pytest.raises(ValueError, match="OCI_IMPORT_INVITATION_UNVERIFIED"):
            ensure_import_invitation(client, TARGET, Mock(), None, Mock())
        client.get_sender_invitation.assert_not_called()
    assert [call.kwargs["page"] for call in client.list_sender_invitations.call_args_list] == (
        [None, "second", "second"] if mode == "throttled" else [None, "second"]
    )
    client.create_sender_invitation.assert_not_called()


# Read-only refresh rejects changed sender identity and never polls a successful pending read.
@pytest.mark.parametrize(
    "change,expected",
    [
        ({"id": "synthetic-different"}, "unverified"),
        ({"status": "EXPIRED"}, "needs_attention"),
        ({"status": "NOT_APPLICABLE"}, "needs_attention"),
        ({"recipient_invitation_id": None}, "pending"),
    ],
)
def test_refresh_checks_exact_sender_once(change, expected):
    client = Mock()
    client.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[invitation()]))
    client.get_sender_invitation.return_value = NS(data=invitation(**change))
    if expected == "unverified":
        with pytest.raises(ValueError, match="OCI_IMPORT_INVITATION_UNVERIFIED"):
            ensure_import_invitation(client, TARGET, Mock(), None, Mock())
    else:
        assert ensure_import_invitation(client, TARGET, Mock(), None, Mock()).state == expected
    client.get_sender_invitation.assert_called_once()
    client.create_sender_invitation.assert_not_called()


# Reaching the shared deadline terminates pending polling before another provider request.
def test_invitation_pending_read_cannot_outlive_deadline(monkeypatch):
    client = Mock()
    row = invitation(recipient_invitation_id=None)
    client.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[row]))
    client.get_sender_invitation.return_value = NS(data=row)
    elapsed = Mock(side_effect=[0, 0, 0, 0, 45])
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    with pytest.raises(ValueError, match="OCI_IMPORT_INVITATION_UNVERIFIED"):
        ensure_import_invitation(client, TARGET, Mock(), Mock(), Mock(), elapsed=elapsed)
    client.get_sender_invitation.assert_called_once()
    client.create_sender_invitation.assert_not_called()
