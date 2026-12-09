"""Synthetic child-domain inventories and exact post-acceptance delete requests."""

from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest

from otm.providers import read_backoff_oci
from otm.providers.termination_users_oci import OciTerminationUsers

TENANCY = "ocid1.tenancy.oc1..synthetic"
DEFAULT = "ocid1.domain.oc1..syntheticdefault"
SECONDARY = "ocid1.domain.oc1..syntheticsecondary"
COMPARTMENT = "ocid1.compartment.oc1..synthetic"


# SCIM explicitly supplies exact scope, immutable IDs and conditional-write revisions.
def record(domain, index, *, active=True, tenancy=TENANCY):
    return NS(
        tenancy_ocid=tenancy,
        domain_ocid=domain,
        id=f"{index:032x}",
        ocid=f"ocid1.user.oc1..synthetic{index}",
        meta=NS(version=f"etag-{index}"),
        active=active,
        delete_in_progress=False,
    )


# SCIM list mocks use the same pagination shape as the pinned SDK.
def scim(rows, *, total=None, start=1):
    return NS(
        status=200,
        data=NS(
            resources=rows,
            total_results=len(rows) if total is None else total,
            start_index=start,
        ),
    )


# The native inventories return only known compartment/domain metadata, with no credentials.
def listing(rows, page=None):
    return NS(status=200, data=rows, headers={"opc-next-page": page} if page else {})


# Two accounts are independently protected by both their domain and native identifier.
@pytest.fixture
def children():
    primary = NS(
        id=DEFAULT,
        compartment_id=TENANCY,
        lifecycle_state="ACTIVE",
        url=f"https://idcs-{'1' * 32}.identity.oraclecloud.com",
    )
    other = NS(
        id=SECONDARY,
        compartment_id=COMPARTMENT,
        lifecycle_state="ACTIVE",
        url=f"https://idcs-{'2' * 32}.identity.oraclecloud.com",
    )
    native = Mock()
    native.list_compartments.return_value = listing(
        [NS(id=COMPARTMENT, compartment_id=TENANCY, lifecycle_state="ACTIVE")]
    )
    native.list_domains.side_effect = [listing([primary]), listing([other])]
    automation, recovery = record(DEFAULT, 1), record(DEFAULT, 2)
    members = [record(DEFAULT, 3), record(SECONDARY, 4)]
    clients = [Mock(), Mock()]
    for client, rows in zip(
        clients, [[automation, recovery, members[0]], [members[1]]], strict=True
    ):
        client.list_users.return_value = scim(rows)
        client.get_user.return_value = NS(status=200, data=rows[-1])
        client.list_identity_providers.return_value = scim([NS(type="LOCAL")])
        client.search_social_identity_providers.return_value = scim([])
        client.delete_user.return_value = NS(status=204, data=None)
    factory = Mock(side_effect=clients)
    guard, transport = Mock(), Mock()
    service = OciTerminationUsers(
        TENANCY,
        native,
        factory,
        [(DEFAULT, user.id, user.ocid) for user in (automation, recovery)],
        guard,
        transport_guard=transport,
    )
    return NS(
        service=service,
        native=native,
        factory=factory,
        guard=guard,
        transport=transport,
        primary=primary,
        other=other,
        clients=clients,
        users=members,
    )


# The complete plan deletes untracked accounts in both domains and preserves both managed users.
def test_termination_removes_other_accounts_only(children):
    c = children
    roster = c.service.inventory()
    assert sorted(item.scim_id for item in roster.values()) == [u.id for u in c.users]
    assert [call.args for call in c.factory.call_args_list] == [(c.primary.url,), (c.other.url,)]
    for client in c.clients:
        query = client.search_social_identity_providers.call_args.kwargs
        search = query["social_identity_provider_search_request"]
        assert search.attributes == ["id", "enabled"] and search.filter == "enabled eq true"
    fence = Mock()
    for item in roster.values():
        c.service.delete(item, fence)
    assert fence.call_count == 2 and c.transport.call_count == 2
    for client, user in zip(c.clients, c.users, strict=True):
        client.delete_user.assert_called_once()
        assert client.get_user.call_args.args == (user.id,)
        assert client.delete_user.call_args.args == (user.id,)
        assert "if_match" not in client.delete_user.call_args.kwargs
        assert client.delete_user.call_args.kwargs["force_delete"] is True
        assert isinstance(
            client.delete_user.call_args.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy
        )


# Malformed, re-creatable or unscoped accounts can never become a destructive roster.
@pytest.mark.parametrize(
    "problem",
    [
        "federation",
        "social",
        "incomplete",
        "foreign",
        "missing_keep",
        "forged_keep",
        "inactive_keep",
        "duplicate",
        "domain",
        "endpoint",
        "compartment",
    ],
)
def test_termination_inventory_fails_closed(children, problem):
    c = children
    client = c.clients[0]
    rows = client.list_users.return_value.data.resources
    if problem == "federation":
        client.list_identity_providers.return_value = scim([NS(type="SAML")])
    elif problem == "social":
        client.search_social_identity_providers.return_value = scim([NS(id="social")])
    elif problem == "incomplete":
        client.list_users.side_effect = [scim(rows, total=10), scim([], total=10, start=4)]
    elif problem == "foreign":
        rows[2].tenancy_ocid = "ocid1.tenancy.oc1..another"
    elif problem == "missing_keep":
        client.list_users.return_value = scim(rows[1:])
    elif problem == "forged_keep":
        rows[0].ocid = "ocid1.user.oc1..another"
    elif problem == "inactive_keep":
        rows[0].active = False
    elif problem == "duplicate":
        client.list_users.return_value = scim([*rows, rows[2]])
    elif problem == "domain":
        c.other.compartment_id = TENANCY
    elif problem == "endpoint":
        c.other.url = "https://example.test/"
    elif problem == "compartment":
        c.native.list_compartments.return_value.data[0].compartment_id = "unrelated"
    with pytest.raises(ValueError, match="OCI_TERMINATION_"):
        c.service.inventory()
    for client in c.clients:
        client.delete_user.assert_not_called()


# A throttled later page retries only its own call under a fresh authority check.
@pytest.mark.parametrize("case", ["retry", "revoke"])
def test_termination_inventory_does_not_repeat_successful_scim_pages(children, monkeypatch, case):
    c = children
    client = c.clients[0]
    rows = client.list_users.return_value.data.resources
    throttle = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")
    client.list_users.side_effect = [
        scim(rows[:2], total=3),
        throttle,
        scim(rows[2:], total=3, start=3),
    ]

    # Simulate authority loss during the backoff without sleeping.
    def pause(_):
        if case == "revoke":
            c.guard.side_effect = ValueError("authority changed")

    monkeypatch.setattr(read_backoff_oci, "read_sleep", pause)
    if case == "revoke":
        with pytest.raises(ValueError, match="authority changed"):
            c.service.inventory()
    else:
        assert len(c.service.inventory()) == 2
    assert [call.kwargs["start_index"] for call in client.list_users.call_args_list] == (
        [1, 3] if case == "revoke" else [1, 3, 3]
    )
    for client in c.clients:
        client.delete_user.assert_not_called()


# The last check rejects protected/foreign targets and a lost response never triggers SDK retry.
@pytest.mark.parametrize("case", ["protected", "foreign", "wildcard", "lost"])
def test_termination_delete_is_conditioned_and_fenced(children, case):
    c = children
    target = next(iter(c.service.inventory().values()))
    fence = Mock()
    if case == "lost":
        c.clients[0].delete_user.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "synthetic"
        )
        with pytest.raises(read_backoff_oci.SigningPropagationPending):
            c.service.delete(target, fence)
        c.clients[0].delete_user.assert_called_once()
        fence.assert_called_once()
        return
    update = {
        "protected": {"scim_id": f"{1:032x}"},
        "foreign": {"tenancy_ocid": "ocid1.tenancy.oc1..other"},
        "wildcard": {"etag": "*"},
    }[case]
    with pytest.raises(ValueError, match="OCI_TERMINATION_USER_SCOPE_CHANGED"):
        c.service.delete(target.model_copy(update=update), fence)
    fence.assert_not_called()
    c.clients[0].delete_user.assert_not_called()


# Native pagination must stop on a repeated token even after a page returned successfully.
@pytest.mark.parametrize("case", ["cycle", "invalid"])
def test_termination_inventory_rejects_incomplete_native_pages(children, case):
    c = children
    query = c.native.list_compartments
    query.side_effect = (
        [listing([], "next"), listing([], "next")]
        if case == "cycle"
        else [NS(status=403, data=[], headers={})]
    )
    with pytest.raises(ValueError, match="OCI_TERMINATION_DOMAIN_INVENTORY_INCOMPLETE"):
        c.service.inventory()
    c.factory.assert_not_called()
    assert [call.kwargs["page"] for call in query.call_args_list] == (
        [None, "next"] if case == "cycle" else [None]
    )


# A denied delete retains its fence but returns a permanent error for immediate review.
def test_termination_delete_never_treats_denial_as_propagation(children):
    c = children
    target = next(iter(c.service.inventory().values()))
    fence = Mock()
    c.clients[0].delete_user.side_effect = oci.exceptions.ServiceError(403, "Denied", {}, "")
    with pytest.raises(ValueError, match="OCI_TERMINATION_USER_DELETE_UNVERIFIED") as error:
        c.service.delete(target, fence)
    assert error.value.status == 403
    fence.assert_called_once()
    c.clients[0].delete_user.assert_called_once()


# A changed fresh user identity or revision stops the approved cascade before the send fence.
@pytest.mark.parametrize("change", ["revision", "identity", "pending"])
def test_termination_force_delete_fresh_check_blocks_drift(children, change):
    c = children
    item = next(iter(c.service.inventory().values()))
    updated = record(DEFAULT, 3)
    if change == "revision":
        updated.meta.version = "different"
    elif change == "identity":
        updated.ocid = "ocid1.user.oc1..other"
    else:
        updated.delete_in_progress = True
    client = c.clients[0]
    client.get_user.return_value = NS(status=200, data=updated)
    fence = Mock()
    with pytest.raises(ValueError, match="OCI_TERMINATION_USER_REVISION_CHANGED"):
        c.service.delete(item, fence)
    fence.assert_not_called()
    client.delete_user.assert_not_called()


# The composed runtime shares its original child signing context with the domain factory.
@pytest.mark.parametrize("changed", [False, True])
def test_termination_runtime_constructs_bound_directory_client(monkeypatch, changed):
    from otm.tenancies.credential_runtime_oci import OciCredentialRuntime

    signer = object()
    config = {
        "tenancy": TENANCY,
        "region": "us-phoenix-1",
        "user": "ocid1.user.oc1..automation",
    }
    automation, recovery = [
        NS(provider_ocid=config["user"], scim_resource_id="1" * 32),
        NS(provider_ocid="ocid1.user.oc1..recovery", scim_resource_id="2" * 32),
    ]
    proof = NS(
        required_users=NS(
            tenancy_ocid=TENANCY, domain_ocid=DEFAULT, automation=automation, recovery=recovery
        )
    )
    source = Mock(return_value=(proof, {}))
    runtime = NS(source=source, _configuration_signer=Mock(), engine=Mock(), workspace="test")
    runtime.engine.connect.return_value = nullcontext(Mock())
    monkeypatch.setattr("otm.tenancies.recovery_password.current_head", Mock(return_value=None))
    factory, native = Mock(), Mock()
    monkeypatch.setattr(oci.identity, "IdentityClient", native)
    monkeypatch.setattr(oci.identity_domains, "IdentityDomainsClient", factory)
    monkeypatch.setattr(
        "otm.tenancies.credential_runtime_oci.configure_write_transport", lambda c: c
    )
    guard = Mock()
    writer = NS(base_client=NS(config=config, signer=signer))
    assignment = NS(
        tenancy_id="synthetic",
        tenancy_ocid=TENANCY,
        home_region="us-ashburn-1" if changed else "us-phoenix-1",
    )

    # Fabricate only the already bound writer, never any private key or OCI request.
    def prepare():
        return writer, guard

    if changed:
        with pytest.raises(ValueError, match="OCI_TERMINATION_USER_SCOPE_CHANGED"):
            OciCredentialRuntime.termination_users(runtime, assignment, prepare)
        native.assert_not_called()
    else:
        adapter = OciCredentialRuntime.termination_users(runtime, assignment, prepare)
        url = f"https://idcs-{'1' * 32}.identity.oraclecloud.com"
        assert (
            adapter.client(NS(id=DEFAULT, lifecycle_state="ACTIVE", url=url))
            == factory.return_value
        )
        assert native.call_args.kwargs["signer"] is signer
        assert factory.call_args.kwargs["service_endpoint"] == url
