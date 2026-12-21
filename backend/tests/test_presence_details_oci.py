"""Exercise one child refresh without OCI credentials or network access."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from test_onboarding_access_oci import access_case
from test_onboarding_console_oci import console_case
from test_required_user_presence import NOW
from test_required_user_presence import case as presence_case

from otm.providers.onboarding_access_oci import ChildAccessReceipt
from otm.providers.onboarding_console_oci import ChildConsoleWriter
from otm.providers.presence_details_oci import OciPresenceDetails


# Pair synthetic OCI bindings with an attempt-scoped read command.
def scoped_command(binding):
    base = presence_case().command
    return base.model_copy(
        update={
            "target": base.target.model_copy(
                update={
                    "purpose": binding.purpose,
                    "provider_ocid": binding.user_ocid,
                    "scim_resource_id": binding.scim_id,
                    "domain_ocid": binding.scope.domain_ocid,
                    "tenancy_ocid": binding.scope.tenancy_ocid,
                    "parent_tenancy_ocid": binding.scope.parent_tenancy_ocid,
                }
            )
        }
    )


# Exact assignment receipts use one native membership or grant call each, with no rediscovery.
@pytest.mark.parametrize(
    "damage,result",
    [(None, "verified"), ("disabled", "missing"), ("scope", "unknown"), ("denied", "unknown")],
)
def test_oci_assignment_reads_bound_proof(damage, result):
    c = access_case()
    command = scoped_command(c.binding)
    read = OciPresenceDetails(c.writer, lambda: NOW, Mock(), None, "development", None)
    group = ChildAccessReceipt(
        kind="group", subject=c.binding, targets=c.targets, provider_id=c.membership.id
    )
    role = ChildAccessReceipt(
        kind="role", subject=c.binding, targets=c.targets, provider_id=c.grant.id
    )
    if damage == "disabled":
        c.membership.lifecycle_state = "INACTIVE"
        c.identity.list_user_group_memberships.return_value = NS(status=200, data=[], headers={})
    if damage == "scope":
        c.membership.group_id = "ocid1.group.oc1..different"
    if damage == "denied":
        c.identity.get_user_group_membership.side_effect = oci.exceptions.ServiceError(
            403, "", {}, ""
        )
    assert read.assignment(command.target, group, "group") == result
    assert read.assignment(command.target, role, "role") == "verified"
    assert read.assignment(command.target, group, "role") == "unknown"
    c.client.get_grant.assert_called_once()
    c.identity.get_user_group_membership.assert_called_once()


# Removal and re-addition are verified against the current exact relationship, not its old ID.
@pytest.mark.parametrize("kind", ["group", "role"])
@pytest.mark.parametrize(
    "inventory", ["empty", "restored", "partial", "denied", "foreign", "unrelated", "malformed"]
)
@pytest.mark.parametrize("purpose", ["automation", "recovery"])
def test_assignment_lookup_requires_complete_scoped_relationship(kind, inventory, purpose):
    c = access_case(purpose)
    command = scoped_command(c.binding)
    read = OciPresenceDetails(c.writer, lambda: NOW, Mock(), None, "development", None)
    original = c.membership if kind == "group" else c.grant
    receipt = ChildAccessReceipt(
        kind=kind, subject=c.binding, targets=c.targets, provider_id=original.id
    )
    current = NS(**vars(original))
    current.id = "e" * 32
    members = [current] if inventory in {"restored", "foreign", "unrelated", "malformed"} else []
    if kind == "group":
        if inventory == "foreign":
            current.group_id = "ocid1.group.oc1..wrong"
        elif inventory == "unrelated":
            current.lifecycle_state = "INACTIVE"
        elif inventory == "malformed":
            members = [current, current]
    elif inventory == "foreign":
        current.tenancy_ocid = "ocid1.tenancy.oc1..wrong"
    elif inventory == "unrelated":
        current.app = None
    elif inventory == "malformed":
        current.grant_mechanism = "indirect"
    if kind == "group":
        direct, discover = (
            c.identity.get_user_group_membership,
            c.identity.list_user_group_memberships,
        )
        discover.return_value = NS(
            status=200,
            data=members,
            headers={"opc-next-page": "next"} if inventory == "partial" else {},
        )
    else:
        direct, discover = c.client.get_grant, c.client.list_grants
        discover.return_value = NS(
            status=200,
            data=NS(
                resources=members,
                total_results=1 if inventory == "partial" else len(members),
                start_index=1,
            ),
        )
    direct.side_effect = oci.exceptions.ServiceError(404, "", {}, "")
    if inventory == "denied":
        discover.side_effect = oci.exceptions.ServiceError(403, "", {}, "")
    expected = {"empty": "missing", "restored": "verified", "unrelated": "missing"}.get(
        inventory, "unknown"
    )
    assert read.assignment(command.target, receipt, kind) == expected
    direct.assert_called_once()
    discover.assert_called_once()


# A removed, changed or unfulfilled direct grant is qualified through the scoped inventory.
@pytest.mark.parametrize("kind", ["group", "role"])
def test_recovery_assignment_confirms_changed_grant_through_inventory(kind):
    c = access_case("recovery")
    target = scoped_command(c.binding).target
    read = OciPresenceDetails(c.writer, lambda: NOW, Mock(), None, "development", None)
    if kind == "group":
        receipt = ChildAccessReceipt(
            kind=kind, subject=c.binding, targets=c.targets, provider_id=c.membership.id
        )
        c.membership.group_id = "ocid1.group.oc1..unrelated"
        c.identity.list_user_group_memberships.return_value = NS(status=200, data=[], headers={})
    else:
        receipt = ChildAccessReceipt(
            kind=kind, subject=c.binding, targets=c.targets, provider_id=c.grant.id
        )
        c.grant.is_fulfilled = False
        c.client.list_grants.return_value = NS(
            status=200, data=NS(resources=[c.grant], total_results=1, start_index=1)
        )
    assert read.assignment(target, receipt, kind) == "missing"


# A second key page throttles independently; foreign and partial reads stay unknown.
@pytest.mark.parametrize("damage", [None, "foreign", "duplicate_page", "duplicate_key", "empty"])
def test_oci_key_metadata_and_bounded_pages(damage):
    c = access_case()
    command = scoped_command(c.binding)
    read = OciPresenceDetails(c.writer, lambda: NOW, Mock(), None, "development", None)
    first = c.identity.list_api_keys.return_value.data[0]
    first.time_created = NOW
    second = NS(**vars(first))
    second.fingerprint = "aa:" * 15 + "aa"
    second.key_value = "synthetic-never-persisted"
    second.lifecycle_state = "INACTIVE"
    if damage == "foreign":
        second.user_id = "ocid1.user.oc1..different"
    if damage == "duplicate_key":
        second.fingerprint = first.fingerprint
    initial = NS(data=[first], headers={"opc-next-page": "next"})
    final = NS(
        data=[second], headers={"opc-next-page": "next"} if damage == "duplicate_page" else {}
    )
    c.identity.list_api_keys.side_effect = (
        [NS(data=[], headers={})]
        if damage == "empty"
        else [initial, oci.exceptions.ServiceError(429, "", {}, ""), final]
    )
    observed = read.keys(command)
    assert observed.state == ("known" if damage in {None, "empty"} else "unavailable")
    assert c.identity.list_api_keys.call_count == (1 if damage == "empty" else 3)
    if damage is None:
        assert [key.state for key in observed.keys] == ["active", "inactive"]
        assert "synthetic-never-persisted" not in observed.model_dump_json()
    else:
        assert not observed.keys


# The exact policy graph reuses stock/managed rule reads and never fetches unknown extra rules.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "extra_rule",
        "changed_settings",
        "networks",
        "removed_allow",
        "selector",
        "malformed_selector",
        "changed_allow",
        "deleted_allow",
        "partial_inventory",
        "empty_perimeter",
    ],
)
@pytest.mark.parametrize("ownerless", [None, True])
def test_oci_console_refresh_reads_unique_expected_graph(damage, ownerless):
    c = console_case(ownerless=ownerless)
    c.complete()
    snapshot = c.console.policy()
    applied = c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
    inputs = NS(
        snapshot=snapshot,
        prior=tuple(c.receipts.values()),
        ownerless=ownerless,
        policy_fingerprint=c.console.desired.fingerprint,
        recovery=c.binding,
    )
    if damage == "extra_rule":
        c.objects["Policies", "OciConsolePolicy"]["rules"].append(
            {"value": "unexpected", "sequence": 5}
        )
    desired = c.console.desired
    if damage == "changed_settings":
        desired = type(desired)(allowed_cidrs=(*desired.allowed_cidrs, "203.0.113.0/24"))
    if damage == "networks":
        key = ("NetworkPerimeters", c.receipts["perimeter"].resource_id)
        c.objects[key]["ipAddresses"] = [
            {"type": "CIDR", "version": "IPV4", "value": "198.51.100.0/24"}
        ]
    if damage == "empty_perimeter":
        c.objects["NetworkPerimeters", c.receipts["perimeter"].resource_id]["ipAddresses"] = []
    if damage == "removed_allow":
        c.objects["Policies", "OciConsolePolicy"]["rules"].pop(0)
    if damage == "selector":
        c.objects["Groups", c.receipts["group"].resource_id]["members"] = []
    if damage == "malformed_selector":
        c.objects["Groups", c.receipts["group"].resource_id]["members"] = False
    allow_id = c.receipts["allow"].resource_id
    if damage == "changed_allow":
        c.objects["Rules", allow_id]["active"] = False
    if damage in {"deleted_allow", "partial_inventory"}:
        normal = c.client.base_client.call_api.side_effect

        # An exact object GET can be masked while the directory inventory is still authoritative.
        def directory(path, method, **kwargs):
            if path.endswith("/" + allow_id):
                raise oci.exceptions.ServiceError(404, "NotFound", {}, "absent")
            if path == "/admin/v1/Rules":
                assert kwargs["query_params"]["filter"] == f'id eq "{allow_id}"'
                return NS(status=200, data={"totalResults": int(damage == "partial_inventory")})
            return normal(path, method, **kwargs)

        c.client.base_client.call_api.side_effect = directory
    c.client.base_client.call_api.reset_mock()
    guard = Mock()
    read = OciPresenceDetails(c.writer, lambda: NOW, guard, None, "development", desired)
    result = read.recovery(
        scoped_command(c.binding), NS(plan=NS(inputs=inputs), receipt=applied), c.targets
    )
    calls = c.client.base_client.call_api.call_args_list
    confirmed = {
        "networks",
        "changed_settings",
        "removed_allow",
        "selector",
        "changed_allow",
        "deleted_allow",
        "empty_perimeter",
    }
    assert result.result.state == (
        "verified" if damage is None else "drift" if damage in confirmed else "unknown"
    )
    if damage in {"networks", "changed_settings"}:
        assert result.result.mfa_exemption == "verified"
        assert result.result.network_boundary == "drift"
    assert len({call.args[0] for call in calls}) == len(calls)
    assert all(call.args[1] == "GET" and not call.args[0].endswith("/unexpected") for call in calls)
    assert guard.call_count == len(calls)
    if damage in confirmed - {"networks", "changed_settings"}:
        assert result.result.mfa_exemption == "drift"
        assert result.result.network_boundary == "drift"
    if damage in {None, "networks", "changed_settings", "removed_allow", "selector"}:
        assert len(calls) == 16


# The pass-local Console reader cannot invoke writes through the reused graph validator.
@pytest.mark.parametrize("method", ["create", "clear_group_ownership", "apply"])
def test_console_refresh_reader_cannot_write(method):
    c = console_case()
    console = ChildConsoleWriter(
        c.writer, c.binding, c.console.desired, environment="development", read_guard=Mock()
    )
    args = ({},) if method == "clear_group_ownership" else (None, {})
    with pytest.raises(ValueError, match="READ_ONLY"):
        getattr(console, method)(*args, before_write=Mock(), capture_receipt=Mock())
    c.client.base_client.call_api.assert_not_called()


# Missing source receipts degrade the two assignment projections independently of key inventory.
def test_oci_details_keep_independent_results_when_source_unavailable():
    c = access_case()
    command = scoped_command(c.binding)
    alternate = command.model_copy(
        update={"target": command.target.model_copy(update={"purpose": "recovery"})}
    )
    c.identity.list_api_keys.return_value.data[0].time_created = NOW
    source = Mock(side_effect=ValueError("no verified receipt"))
    read = OciPresenceDetails(c.writer, lambda: NOW, Mock(), source, "development", None)
    console, automation, recovery, keys = read.inspect((command, alternate))
    assert console is None and keys.state == "known"
    assert automation.result.group == recovery.result.domain_role == "unknown"
    source.assert_called_once()


# Inherited administrator access requires both the exact active membership and its group grant.
@pytest.mark.parametrize(
    ("membership", "grant_kind", "expected"),
    [
        ("verified", "exact", "verified"),
        ("missing", "exact", "missing"),
        ("unknown", "exact", "unknown"),
        ("verified", "foreign", "unknown"),
        ("verified", "absent", "unknown"),
    ],
)
def test_inherited_role_requires_exact_group_and_current_membership(
    membership, grant_kind, expected
):
    c = access_case("automation")
    command = scoped_command(c.binding)
    read = OciPresenceDetails(c.writer, lambda: NOW, Mock(), None, "development", None)
    c.grant.grantee.type = "Group"
    c.grant.grantee.value = c.targets.group_id if grant_kind == "exact" else "a" * 32
    c.grant.grant_mechanism = "ADMINISTRATOR_TO_GROUP"
    if grant_kind == "absent":
        c.client.get_grant.side_effect = oci.exceptions.ServiceError(404, "", {}, "")
    receipt = ChildAccessReceipt(
        kind="role",
        subject=c.binding,
        targets=c.targets,
        provider_id=c.grant.id,
        via_administrators=True,
    )
    assert read.assignment(command.target, receipt, "role", group_state=membership) == expected
    assert c.client.get_grant.call_count == int(membership == "verified")
