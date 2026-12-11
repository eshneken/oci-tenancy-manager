"""Send and independently observe an exact destination-side OCI invitation."""

from time import monotonic
from typing import Literal

import oci

from otm.contracts import Contract, Text
from otm.providers.oci_write_transport import require_write_transport
from otm.providers.read_backoff_oci import retry_refresh_read


# Expose only OCI identifiers that the child operator can use to find the invitation.
class ImportInvitation(Contract):
    state: Literal["pending", "sent", "accepted", "needs_attention"]
    recipient_invitation_id: Text | None = None


# A denied inventory on the configured parent scope means Atlas cannot check invitations.
class ImportInvitationAccessRequired(ValueError):
    pass


_TERMINAL = {"CANCELED", "EXPIRED", "FAILED"}
_RECIPIENT_PENDING = "OCI_IMPORT_RECIPIENT_INVITATION_PENDING"


# Require exact target matching on a selected sender detail or create acknowledgement.
def _require_target(invitation, target):
    if (
        not invitation.id
        or invitation.compartment_id != target.parent_tenancy_ocid
        or invitation.recipient_tenancy_id != target.tenancy_ocid
    ):
        raise ValueError("OCI_IMPORT_INVITATION_UNVERIFIED")


# Retain earlier pages when OCI throttles a later page and reject partial or ambiguous inventory.
def _list_invitations(client, target, guard):
    known, pages, page = {}, set(), None
    for _ in range(8):
        # The service filter narrows the scan; verify every returned row independently.
        def read(page=page):
            try:
                return client.list_sender_invitations(
                    target.parent_tenancy_ocid,
                    recipient_tenancy_id=target.tenancy_ocid,
                    limit=100,
                    page=page,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            except oci.exceptions.ServiceError as error:
                if error.status in {401, 403, 404}:
                    raise ImportInvitationAccessRequired() from None
                raise

        response = retry_refresh_read(read, guard)
        for row in response.data.items:
            # OCI may return other recipients despite the filter. Require a complete parent
            # binding before ignoring unrelated rows, and never treat an unknown row as absence.
            if (
                not row.id
                or not row.recipient_tenancy_id
                or row.compartment_id != target.parent_tenancy_ocid
            ):
                raise ValueError("OCI_IMPORT_INVITATION_UNVERIFIED")
            if row.recipient_tenancy_id != target.tenancy_ocid:
                continue
            if row.id in known:
                raise ValueError("OCI_IMPORT_INVITATION_UNVERIFIED")
            known[row.id] = row
        page = response.headers.get("opc-next-page")
        if not page:
            return tuple(known.values())
        if page in pages:
            break
        pages.add(page)
    raise ValueError("OCI_IMPORT_INVITATION_UNVERIFIED")


# Separate the sender's acknowledgement from a positive read of the actual invitation.
def _read_invitation(client, target, identifier, guard, *, acknowledged=False, wait=False):
    # Retry the exact GET, including a successful response without the recipient ID yet.
    def read():
        response = client.get_sender_invitation(
            identifier, retry_strategy=oci.retry.NoneRetryStrategy()
        ).data
        _require_target(response, target)
        if response.id != identifier:
            raise ValueError("OCI_IMPORT_INVITATION_UNVERIFIED")
        guard()
        status = response.status
        if status == "ACCEPTED":
            return ImportInvitation(
                state="accepted", recipient_invitation_id=response.recipient_invitation_id
            )
        if status in _TERMINAL:
            return ImportInvitation(state="needs_attention")
        if (
            status == "PENDING"
            and response.recipient_invitation_id
            and response.lifecycle_state == "ACTIVE"
        ):
            return ImportInvitation(
                state="sent", recipient_invitation_id=response.recipient_invitation_id
            )
        if status == "PENDING" or response.lifecycle_state == "CREATING":
            if wait:
                raise ValueError(_RECIPIENT_PENDING)
            return ImportInvitation(state="pending")
        return ImportInvitation(state="needs_attention")

    try:
        return retry_refresh_read(read, guard, acknowledged_create=acknowledged, delays=(1, 2, 4))
    except ValueError as error:
        if str(error) != _RECIPIENT_PENDING:
            raise
        return ImportInvitation(state="pending")


# Reuse an existing invitation, or make one send only after the exact dispatch reservation commits.
def ensure_import_invitation(
    client, target, guard, reserve, acknowledge, *, tenancy_name=None, elapsed=monotonic
):
    deadline = elapsed() + 45

    # Recheck caller authority and the shared read budget before each provider attempt.
    def current():
        guard()
        if elapsed() >= deadline:
            raise ValueError("OCI_IMPORT_INVITATION_UNVERIFIED")

    inventory = _list_invitations(client, target, current)
    open_rows = [row for row in inventory if row.status not in _TERMINAL]
    if len(open_rows) > 1:
        raise ValueError("OCI_IMPORT_INVITATION_UNVERIFIED")
    if open_rows:
        return _read_invitation(client, target, open_rows[0].id, current, wait=reserve is not None)
    if reserve is None:
        return ImportInvitation(state="needs_attention" if inventory else "pending")
    # A positively observed terminal series permits another explicit request. If a previous
    # send has an uncertain effect, its reservation blocks duplicates until exact terminal proof.
    terminal_ids = frozenset(row.id for row in inventory)
    if not tenancy_name:
        raise ValueError("OCI_IMPORT_INVITATION_NAME_REQUIRED")
    require_write_transport(client)
    token = reserve(terminal_ids)
    if token is None:
        return ImportInvitation(state="pending")
    current()
    try:
        response = client.create_sender_invitation(
            oci.tenant_manager_control_plane.models.CreateSenderInvitationDetails(
                compartment_id=target.parent_tenancy_ocid,
                recipient_tenancy_id=target.tenancy_ocid,
                display_name=tenancy_name,
            ),
            opc_retry_token=str(token),
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        _require_target(response.data, target)
        acknowledge(token, response.data.id)
        return _read_invitation(
            client, target, response.data.id, current, acknowledged=True, wait=True
        )
    except Exception:
        # The authorization or connection may have changed after dispatch. Keep the claim
        # and observe only on the next request, even when no sender ID was returned.
        return ImportInvitation(state="pending")
