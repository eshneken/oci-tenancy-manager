from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid5

import oci
import pytest

from otm.providers import read_backoff_oci
from otm.providers import shared_compartments_oci as shared
from otm.providers.shared_compartments_oci import child_compartments
from otm.tenancies.views import CompartmentOption

ROOT = "ocid1.tenancy.oc1..synthetic"
PARENT = "ocid1.compartment.oc1..syntheticparent"
CHILD = "ocid1.compartment.oc1..syntheticchild"
OPERATION = UUID("00112233-4455-6677-8899-aabbccddeeff")


# Build synthetic OCI rows without treating a display name as an immutable target.
def compartment(identifier, parent, state="ACTIVE"):
    return SimpleNamespace(
        id=identifier,
        compartment_id=parent,
        lifecycle_state=state,
        name=identifier.rsplit("..", 1)[-1],
    )


# Match native OCI response pagination without making a provider request.
def response(*rows, page=None):
    return SimpleNamespace(data=rows, headers={"opc-next-page": page} if page else {})


# A later parent page can prove a child seen earlier. Preserve both exact immutable paths.
def test_child_compartment_pages_keep_exact_parents():
    identity = Mock()
    identity.list_compartments.side_effect = [
        response(compartment(CHILD, PARENT), page="next"),
        response(compartment(PARENT, ROOT)),
    ]
    guard = Mock()
    paths = child_compartments(identity, ROOT, "Root", guard)
    assert [(item.ocid, parent) for item, parent in paths] == [
        (ROOT, None),
        (CHILD, PARENT),
        (PARENT, ROOT),
    ]
    calls = identity.list_compartments.call_args_list
    assert [call.kwargs["page"] for call in calls] == [None, "next"]
    assert all(
        call.args == (ROOT,)
        and call.kwargs["compartment_id_in_subtree"]
        and call.kwargs["access_level"] == "ANY"
        and isinstance(call.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
        for call in calls
    )
    assert guard.call_count >= 3


# A child under an unavailable ancestor cannot be used as an existing target or new parent.
def test_child_compartment_inventory_omits_inactive_paths():
    identity = Mock()
    identity.list_compartments.return_value = response(
        compartment(CHILD, PARENT), compartment(PARENT, ROOT, "INACTIVE")
    )
    paths = child_compartments(identity, ROOT, "Root", Mock())
    assert [(item.ocid, parent) for item, parent in paths] == [(ROOT, None)]


# Incomplete, duplicate, and cyclic inventories must never become selectable options.
@pytest.mark.parametrize(
    ("pages", "code"),
    [
        ([response(compartment(CHILD, PARENT))], "SCOPE_UNVERIFIED"),
        (
            [response(compartment(CHILD, PARENT), compartment(PARENT, CHILD))],
            "SCOPE_UNVERIFIED",
        ),
        (
            [response(compartment(CHILD, ROOT), compartment(CHILD, ROOT))],
            "INVENTORY_INCOMPLETE",
        ),
        ([response(compartment(ROOT, ROOT))], "INVENTORY_INCOMPLETE"),
        ([response(page="repeat"), response(page="repeat")], "INVENTORY_INCOMPLETE"),
    ],
)
def test_child_compartment_inventory_fails_closed(pages, code):
    identity = Mock()
    identity.list_compartments.side_effect = pages
    with pytest.raises(ValueError, match=code):
        child_compartments(identity, ROOT, "Root", Mock())


# Revocation and elapsed deadlines prevent a provider call before the first page.
def test_child_compartment_inventory_respects_authority_and_deadline():
    identity = Mock()
    with pytest.raises(ValueError, match="REVOKED"):
        child_compartments(identity, ROOT, "Root", Mock(side_effect=ValueError("REVOKED")))
    with pytest.raises(ValueError, match="INVENTORY_EXPIRED"):
        child_compartments(identity, ROOT, "Root", Mock(), elapsed=Mock(side_effect=[0, 30]))
    identity.list_compartments.assert_not_called()


# A 429 retries only the affected page and retains all earlier verified ancestry.
def test_child_compartment_throttling_retries_only_the_affected_page(monkeypatch):
    identity = Mock()
    identity.list_compartments.side_effect = [
        response(compartment(CHILD, PARENT), page="next"),
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "test"),
        response(compartment(PARENT, ROOT)),
    ]
    pause = Mock()
    monkeypatch.setattr(read_backoff_oci, "read_sleep", pause)
    paths = child_compartments(identity, ROOT, "Root", Mock())
    assert len(paths) == 3
    assert [call.kwargs["page"] for call in identity.list_compartments.call_args_list] == [
        None,
        "next",
        "next",
    ]
    pause.assert_called_once()


# An exhausted continuation keeps the whole inventory unavailable and never repeats page one.
def test_child_compartment_throttling_exhausts_only_one_page(monkeypatch):
    identity = Mock()
    throttle = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "test")
    identity.list_compartments.side_effect = [
        response(compartment(CHILD, PARENT), page="next"),
        *[throttle] * 4,
    ]
    pause = Mock()
    monkeypatch.setattr(read_backoff_oci, "read_sleep", pause)
    with pytest.raises(oci.exceptions.ServiceError):
        child_compartments(identity, ROOT, "Root", Mock())
    assert [call.kwargs["page"] for call in identity.list_compartments.call_args_list] == [
        None,
        "next",
        "next",
        "next",
        "next",
    ]
    assert pause.call_count == 3


# Revocation after a successful page or within backoff prevents the next provider call.
@pytest.mark.parametrize(
    "first",
    [
        response(compartment(CHILD, PARENT), page="next"),
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "test"),
    ],
)
def test_child_compartment_authority_is_rechecked_after_first_attempt(monkeypatch, first):
    identity = Mock()
    identity.list_compartments.side_effect = [first]
    guard = Mock(side_effect=[None, ValueError("REVOKED")])
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    with pytest.raises(ValueError, match="REVOKED"):
        child_compartments(identity, ROOT, "Root", guard)
    identity.list_compartments.assert_called_once()


# A good response that arrives after the selection deadline cannot be returned as current.
def test_child_compartment_inventory_rejects_late_response():
    identity = Mock()
    identity.list_compartments.return_value = response(compartment(CHILD, ROOT))
    elapsed = Mock(side_effect=[0, 1, 30])
    with pytest.raises(ValueError, match="INVENTORY_EXPIRED"):
        child_compartments(identity, ROOT, "Root", Mock(), elapsed=elapsed)
    identity.list_compartments.assert_called_once()


# Stable signer or scope denials stop without treating them as propagation delay.
@pytest.mark.parametrize("status", [401, 403, 404])
def test_child_compartment_denial_does_not_retry(status):
    identity = Mock()
    identity.list_compartments.side_effect = oci.exceptions.ServiceError(
        status, "Denied", {}, "test"
    )
    with pytest.raises(ValueError, match="UNVERIFIED"):
        child_compartments(identity, ROOT, "Root", Mock())
    identity.list_compartments.assert_called_once()


# The native write is fenced once, acknowledges an exact ID, and prior valid reads stay outside it.
def test_create_shared_compartment_retains_exact_acknowledgement(monkeypatch):
    identity = Mock()
    events = []
    paths = [(CompartmentOption(ocid=PARENT, name="Parent"), ROOT)]
    monkeypatch.setattr(shared, "require_write_transport", Mock())

    # Record egress after the durable send callback and before the independent receipt callback.
    def create(details, **options):
        events.append(("send", details.compartment_id, details.name))
        assert options["opc_retry_token"] == str(uuid5(OPERATION, "shared-member-compartment"))
        assert isinstance(options["retry_strategy"], oci.retry.NoneRetryStrategy)
        return SimpleNamespace(data=SimpleNamespace(id=CHILD))

    identity.create_compartment.side_effect = create
    created = shared.create_member_compartment(
        identity,
        OPERATION,
        paths,
        PARENT,
        "member-workloads",
        before_send=lambda: events.append("fenced"),
        capture=lambda identifier: events.append(("ack", identifier)),
    )
    assert created == CHILD
    assert events == ["fenced", ("send", PARENT, "member-workloads"), ("ack", CHILD)]
    identity.get_compartment.assert_not_called()


# Missing parents and invalid request content stop before sending or recording a possible send.
@pytest.mark.parametrize(
    ("parent", "name", "code"),
    [(CHILD, "safe", "PARENT_UNVERIFIED"), (PARENT, "unsafe/name", "NAME_INVALID")],
)
def test_create_shared_compartment_rejects_unverified_inputs(parent, name, code):
    identity, fence, capture = Mock(), Mock(), Mock()
    paths = [(CompartmentOption(ocid=PARENT, name="Parent"), ROOT)]
    with pytest.raises(ValueError, match=code):
        shared.create_member_compartment(
            identity, OPERATION, paths, parent, name, before_send=fence, capture=capture
        )
    identity.create_compartment.assert_not_called()
    fence.assert_not_called()
    capture.assert_not_called()


# An uncertain native response never retries create and never publishes an acknowledgement.
def test_create_shared_compartment_uncertain_response_sends_once(monkeypatch):
    identity, fence, capture = Mock(), Mock(), Mock()
    paths = [(CompartmentOption(ocid=PARENT, name="Parent"), ROOT)]
    monkeypatch.setattr(shared, "require_write_transport", Mock())
    identity.create_compartment.side_effect = oci.exceptions.ServiceError(429, "Busy", {}, "test")
    with pytest.raises(oci.exceptions.ServiceError):
        shared.create_member_compartment(
            identity, OPERATION, paths, PARENT, "safe", before_send=fence, capture=capture
        )
    identity.create_compartment.assert_called_once()
    fence.assert_called_once()
    capture.assert_not_called()


# Accepted-but-creating state retries the exact read under current authority without another send.
def test_new_shared_compartment_readback_waits_for_active_state(monkeypatch):
    identity = Mock()
    marker = str(uuid5(OPERATION, "shared-member-compartment"))
    data = dict(
        id=CHILD,
        compartment_id=PARENT,
        name="safe",
        description=f"Compartment for shared tenancy member access ({marker}).",
    )
    identity.get_compartment.side_effect = [
        oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic"),
        SimpleNamespace(data=SimpleNamespace(**data, lifecycle_state="CREATING")),
        SimpleNamespace(data=SimpleNamespace(**data, lifecycle_state="ACTIVE")),
    ]
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    assert (
        shared.verify_member_compartment(
            identity, OPERATION, CHILD, PARENT, "safe", Mock()
        ).lifecycle_state
        == "ACTIVE"
    )
    assert [call.args for call in identity.get_compartment.call_args_list] == [(CHILD,)] * 3
    identity.create_compartment.assert_not_called()


# A moved compartment or altered operation marker is terminal even if its lifecycle is pending.
def test_new_shared_compartment_readback_rejects_changed_binding():
    identity = Mock()
    identity.get_compartment.return_value = SimpleNamespace(
        data=SimpleNamespace(
            id=CHILD, compartment_id=ROOT, name="safe", description="", lifecycle_state="CREATING"
        )
    )
    with pytest.raises(ValueError, match="BINDING_CHANGED"):
        shared.verify_member_compartment(identity, OPERATION, CHILD, PARENT, "safe", Mock())
    identity.get_compartment.assert_called_once()


# Persistent invisibility holds for reconciliation after the bounded exact-ID readback budget.
def test_new_shared_compartment_readback_exhausts_without_recreating(monkeypatch):
    identity = Mock()
    identity.get_compartment.side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    guard = Mock()
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    with pytest.raises(oci.exceptions.ServiceError):
        shared.verify_member_compartment(identity, OPERATION, CHILD, PARENT, "safe", guard)
    assert [call.args for call in identity.get_compartment.call_args_list] == [(CHILD,)] * 6
    assert guard.call_count == 6
    identity.create_compartment.assert_not_called()


# Definitive signer denial stops before any retry, even on an acknowledged target.
@pytest.mark.parametrize("status", [401, 403])
def test_new_shared_compartment_readback_stops_for_denial(status):
    identity = Mock()
    identity.get_compartment.side_effect = oci.exceptions.ServiceError(
        status, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    with pytest.raises(ValueError, match="OCI_REFRESH_READ_UNVERIFIED"):
        shared.verify_member_compartment(identity, OPERATION, CHILD, PARENT, "safe", Mock())
    identity.get_compartment.assert_called_once()
    identity.create_compartment.assert_not_called()
