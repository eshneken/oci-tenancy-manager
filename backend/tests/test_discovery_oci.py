"""Synthetic SDK observations qualify read-only parent and child discovery."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from otm.providers.discovery_oci import DiscoveryUnavailable, OciDiscovery

PARENT = "ocid1.tenancy.oc1..syntheticparent"
CHILD = "ocid1.tenancy.oc1..syntheticchild"
NOW = datetime(2026, 11, 30, tzinfo=UTC)


# Construct response collections and page cursors independently of OCI model implementation.
def response(rows, token=None, collection=True):
    return NS(
        data=NS(items=rows) if collection else rows,
        headers={"opc-next-page": token} if token else {},
    )


# Supply exact independently observed SDK facts and deny unspecified methods through specs.
def fixture():
    identity = Mock(spec=["get_tenancy", "list_region_subscriptions", "list_compartments"])
    organizations = Mock(spec=["list_organizations", "list_organization_tenancies"])
    identity.get_tenancy.side_effect = lambda tenancy_id, **_: NS(
        data=NS(id=tenancy_id, name="Synthetic tenancy")
    )
    identity.list_region_subscriptions.return_value = NS(
        data=[
            NS(region_name="us-ashburn-1", status="READY"),
            NS(region_name="us-phoenix-1", status="IN_PROGRESS"),
        ]
    )
    organizations.list_organizations.return_value = response(
        [
            NS(
                id="ocid1.organization.oc1..synthetic",
                compartment_id=PARENT,
                lifecycle_state="ACTIVE",
            )
        ]
    )
    organizations.list_organization_tenancies.return_value = response(
        [
            NS(tenancy_id=PARENT, role="PARENT", lifecycle_state="ACTIVE", name="Synthetic parent"),
            NS(tenancy_id=CHILD, role="CHILD", lifecycle_state="ACTIVE", name="Synthetic child"),
        ]
    )
    identity.list_compartments.return_value = response(
        [
            NS(
                id="ocid1.compartment.oc1..synthetic",
                compartment_id=CHILD,
                lifecycle_state="ACTIVE",
                name="Synthetic compartment",
            )
        ],
        collection=False,
    )
    return OciDiscovery(identity, organizations, PARENT, lambda: NOW), identity, organizations


# Enumerate all child pages and region readiness without calling mutation capabilities.
def test_discover_pages_and_compartments():
    provider, identity, organizations = fixture()
    original = organizations.list_organization_tenancies.return_value.data.items
    organizations.list_organization_tenancies.side_effect = [
        response(original[:1], "next"),
        response(original[1:]),
    ]
    found = provider.discover()
    assert found.observed_at == NOW and found.parent_tenancy_ocid == PARENT
    assert [r.identifier for r in found.regions] == ["us-ashburn-1"]
    assert [t.tenancy_ocid for t in found.tenancies] == [CHILD]
    assert organizations.list_organization_tenancies.call_args.kwargs["page"] == "next"
    organizations.list_organization_tenancies.side_effect = None
    assert [r.ocid for r in provider.compartments(CHILD)] == [
        CHILD,
        "ocid1.compartment.oc1..synthetic",
    ]
    assert identity.list_compartments.call_args.kwargs["compartment_id_in_subtree"] is True
    assert {c[0] for c in identity.mock_calls} == {
        "get_tenancy",
        "list_region_subscriptions",
        "list_compartments",
    }


# A denied or inconsistent observation never leaks provider details or becomes an empty inventory.
@pytest.mark.parametrize(
    "fault",
    [
        "parent",
        "organizations",
        "org_parent",
        "org_state",
        "duplicate",
        "wrong_parent",
        "parent_inactive",
        "role",
        "region",
        "unknown_state",
        "permission",
        "repeat",
        "page_limit",
    ],
)
def test_discovery_rejects_incomplete_evidence(fault):
    provider, identity, organizations = fixture()
    rows = organizations.list_organization_tenancies.return_value.data.items
    org = organizations.list_organizations.return_value.data.items[0]
    if fault == "parent":
        identity.get_tenancy.side_effect = lambda **_: NS(data=NS(id=CHILD))
    elif fault == "organizations":
        organizations.list_organizations.return_value = response([])
    elif fault == "org_parent":
        org.compartment_id = CHILD
    elif fault == "org_state":
        org.lifecycle_state = "DELETED"
    elif fault == "duplicate":
        rows.append(rows[1])
    elif fault == "wrong_parent":
        rows[0].tenancy_id = "ocid1.tenancy.oc1..wrong"
    elif fault == "parent_inactive":
        rows[0].lifecycle_state = "INACTIVE"
    elif fault == "role":
        rows[1].role = "NONE"
    elif fault == "region":
        identity.list_region_subscriptions.return_value.data *= 2
    elif fault == "unknown_state":
        rows[1].lifecycle_state = "UNKNOWN_ENUM_VALUE"
    elif fault == "permission":
        organizations.list_organizations.side_effect = RuntimeError(
            "private secret provider failure"
        )
    elif fault == "repeat":
        organizations.list_organizations.return_value.headers["opc-next-page"] = "same"
    else:
        organizations.list_organizations.side_effect = [response([], str(i)) for i in range(100)]
    with pytest.raises(DiscoveryUnavailable, match="^OCI_DISCOVERY_UNAVAILABLE$") as error:
        provider.discover()
    assert error.value.__cause__ is None
    identity.list_compartments.assert_not_called()


# Child membership is freshly checked before target reads, including the parent tenancy itself.
@pytest.mark.parametrize("target", [PARENT, "ocid1.tenancy.oc1..unrelated"])
def test_compartment_target_rejected(target):
    provider, identity, _ = fixture()
    with pytest.raises(DiscoveryUnavailable, match="TARGET_UNVERIFIED"):
        provider.compartments(target)
    identity.list_compartments.assert_not_called()
    assert identity.get_tenancy.call_count == (0 if target == PARENT else 1)


# Invalid ancestry or partial compartment reads cannot produce apparently complete choices.
@pytest.mark.parametrize(
    "fault", ["wrong_root", "duplicate", "root_entry", "outside", "cycle", "denied"]
)
def test_compartment_evidence_rejected(fault):
    provider, identity, _ = fixture()
    rows = identity.list_compartments.return_value.data
    if fault == "wrong_root":
        identity.get_tenancy.side_effect = [NS(data=NS(id=PARENT)), NS(data=NS(id=PARENT))]
    elif fault == "duplicate":
        rows.append(rows[0])
    elif fault == "root_entry":
        rows[0].id = CHILD
    elif fault == "outside":
        rows[0].compartment_id = PARENT
    elif fault == "cycle":
        rows[0].compartment_id = rows[0].id
    else:
        identity.list_compartments.side_effect = TimeoutError("private")
    with pytest.raises(DiscoveryUnavailable, match="UNAVAILABLE"):
        provider.compartments(CHILD)


# Nested and retired compartments preserve ancestry proof while offering only active choices.
def test_nested_compartment_pages():
    provider, identity, _ = fixture()
    ancestor = NS(
        id="ocid1.compartment.oc1..ancestor",
        compartment_id=CHILD,
        lifecycle_state="DELETED",
        name="Former ancestor",
    )
    nested = NS(
        id="ocid1.compartment.oc1..nested",
        compartment_id=ancestor.id,
        lifecycle_state="ACTIVE",
        name="Active nested",
    )
    identity.list_compartments.side_effect = [
        response([ancestor], "next", False),
        response([nested], collection=False),
    ]
    assert [r.ocid for r in provider.compartments(CHILD)] == [CHILD, nested.id]


# A malformed target must never cause even a parent lookup.
def test_invalid_target_makes_no_provider_calls():
    provider, identity, organizations = fixture()
    with pytest.raises(DiscoveryUnavailable, match="TARGET_UNVERIFIED"):
        provider.compartments("https://example.test/private")
    assert not identity.mock_calls and not organizations.mock_calls


# The same deadline covers parent inventory and later child compartment calls.
@pytest.mark.parametrize(
    "ticks,expected_calls", [([0, 31], 0), ([0, 0, 31], 1), ([0, *([0] * 9), 31], 2)]
)
def test_elapsed_budget_bounds_requests(ticks, expected_calls):
    provider, identity, _ = fixture()
    clock = iter(ticks)
    provider.elapsed = lambda: next(clock)
    with pytest.raises(DiscoveryUnavailable, match="UNAVAILABLE"):
        provider.compartments(CHILD)
    assert identity.get_tenancy.call_count == expected_calls
    identity.list_compartments.assert_not_called()


# A provider ignoring page size cannot force an unbounded observation into application state.
def test_row_bound_rejects_oversized_page():
    provider, identity, organizations = fixture()
    organizations.list_organizations.return_value = response([NS()] * 10001)
    with pytest.raises(DiscoveryUnavailable, match="UNAVAILABLE"):
        provider.discover()
    identity.list_region_subscriptions.assert_not_called()


# OCI may list only children, including an empty collection before any child is enrolled.
@pytest.mark.parametrize("empty", [False, True])
def test_discovery_parent_bound_without_parent_row(empty):
    provider, _, organizations = fixture()
    rows = organizations.list_organization_tenancies.return_value.data.items
    organizations.list_organization_tenancies.return_value = response([] if empty else rows[1:])
    snapshot = provider.discover()
    assert snapshot.parent_tenancy_ocid == PARENT
    assert len(snapshot.tenancies) == (0 if empty else 1)


# A malformed collection cannot reclassify the verified parent as a managed child.
def test_parent_cannot_be_returned_as_child():
    provider, _, organizations = fixture()
    rows = organizations.list_organization_tenancies.return_value.data.items
    rows[0].role = "CHILD"
    with pytest.raises(DiscoveryUnavailable):
        provider.discover()


# Hosted revocation between pages stops the next request and withholds the partial inventory.
def test_hosted_discovery_rechecks_authority_before_each_page():
    provider, identity, organizations = fixture()
    rows = organizations.list_organization_tenancies.return_value.data.items
    organizations.list_organization_tenancies.side_effect = [
        response(rows[:1], "next"),
        response(rows[1:]),
    ]
    guard = Mock(side_effect=[None, None, None, PermissionError("revoked")])
    with pytest.raises(DiscoveryUnavailable, match="OCI_DISCOVERY_UNAVAILABLE"):
        provider.discover(guard=guard)
    assert organizations.list_organization_tenancies.call_count == 1
    identity.list_region_subscriptions.assert_not_called()
