"""Exercise the stable recovery perimeter and exact detached-object cleanup."""

import json
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest
from test_recovery_replacement_oci import replacement_case

from otm.providers import recovery_perimeter_oci as perimeter
from otm.providers import recovery_replacement_oci as replacement
from otm.providers.onboarding_console_oci import ENDPOINTS, ChildConsoleBlocked


# Exercise canonical reuse, a missing perimeter, and legacy migration with the real adapter.
@pytest.mark.parametrize(
    "scenario", ["reuse", "update", "missing", "legacy", "group_missing", "cascade"]
)
def test_rebuild_keeps_one_perimeter_and_retires_full_graph(monkeypatch, scenario):
    c = replacement_case(ownerless=True)
    p, plan = c.provider, c.plan
    monkeypatch.setattr(replacement, "prove_recovery_cutover", Mock(return_value=plan.cutover))
    sleep = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", sleep)
    original = c.receipts["perimeter"]
    canonical_key = ("NetworkPerimeters", original.resource_id)
    network_object = c.objects[canonical_key]
    evidence = NS(
        plan=NS(inputs=NS(prior=c.new_console, recovery=c.binding)), receipt=c.console_result
    )
    active_source = evidence
    prior = original
    if scenario == "missing":
        del c.objects[canonical_key]
    elif scenario == "update":
        network_object["ipAddresses"][0]["value"] = "198.51.100.0/24"
    elif scenario == "legacy":
        legacy_id = "e" * 32
        legacy_ocid = original.object_ocid + "legacy"
        c.objects["NetworkPerimeters", legacy_id] = dict(
            deepcopy(network_object), id=legacy_id, ocid=legacy_ocid, name="legacy-perimeter"
        )
        prior = original.model_copy(update={"resource_id": legacy_id, "object_ocid": legacy_ocid})
        active_source = NS(
            result=NS(
                console_objects=tuple(
                    prior if item == original else item for item in c.new_console
                ),
                console=c.console_result,
                subject=c.binding,
            ),
            plan=NS(
                policy=plan.policy,
                desired_hash=plan.desired_hash,
                retiring_rules=plan.retiring_rules,
            ),
            next=NS(operation_id=uuid4()),
        )
    send = c.client.base_client.call_api.side_effect
    writes = []
    lag = {}
    old_by_key = c.receipts | {"perimeter": prior}
    group_key = ("Groups", old_by_key["group"].resource_id)
    if scenario == "group_missing":
        del c.objects[group_key]
    elif scenario == "update":
        c.objects[group_key]["members"].append({"type": "User", "value": "b" * 32})
    else:
        c.objects[group_key]["members"] = []
    group_absence_reads = []
    canonical_renames = []
    temporary_conditions = set()

    # Exact SCIM filters can also address the value inside a linked resource.
    def matches(item, field, value):
        if field == "conditionGroup.value":
            return item.get("conditionGroup", {}).get("value") == value
        if field == "conditions.value":
            return any(link.get("value") == value for link in item.get("conditions", []))
        return item.get(field) == value

    # The fixture returns complete scoped collections and delays one post-mutation read.
    def call(path, method, **kwargs):
        parts = path.split("/")[3:]
        key = tuple(parts)
        if method == "GET" and len(parts) == 1:
            selection = [
                (field, json.loads(value))
                for field, value in (
                    clause.split(" eq ", 1)
                    for clause in kwargs["query_params"]["filter"].split(" or ")
                )
            ]
            if ("id", group_key[1]) in selection and parts[0] == group_key[0]:
                group_absence_reads.append(group_key[1])
            resources = [
                item
                for (endpoint, _), item in c.objects.items()
                if endpoint == parts[0]
                and any(matches(item, field, equal) for field, equal in selection)
            ]
            for field, equal in selection:
                if field == "id" and (parts[0], equal) in lag:
                    resources.append(lag.pop((parts[0], equal)))
            return NS(status=200, data={"Resources": resources, "totalResults": len(resources)})
        if method == "GET" and key in lag:
            return NS(data=lag.pop(key), headers={"etag": "version-1"})
        if method == "GET" and key not in c.objects:
            raise oci.exceptions.ServiceError(404, "Synthetic", {}, "missing")
        if method == "DELETE":
            writes.append((method, key))
            assert kwargs["query_params"] == {"forceDelete": False}
            assert kwargs["header_params"] == {"If-Match": "version-1"}
            assert all(
                rule["value"] not in plan.retiring_rules
                for rule in c.objects["Policies", "OciConsolePolicy"]["rules"]
            )
            if key == group_key:
                assert c.objects[key]["members"] == []
                assert ("Conditions", old_by_key["subject"].resource_id) not in c.objects
            if key == ("Conditions", old_by_key["subject"].resource_id):
                assert all(
                    ("ConditionGroups", old_by_key[k].resource_id) not in c.objects
                    for k in ("allow_conditions", "deny_conditions")
                )
            deleted = c.objects.pop(key)
            if key == ("Rules", old_by_key["allow"].resource_id):
                lag[key] = deleted
                if scenario == "cascade":
                    c.objects.pop(("Conditions", old_by_key["subject"].resource_id))
            if key[0] == "ConditionGroups" and scenario == "cascade":
                assert len(deleted["conditions"]) == 1
                linked = ("Conditions", deleted["conditions"][0]["value"])
                assert linked in temporary_conditions
                # OCI can cascade the temporary condition too. The worker verifies that absence.
                c.objects.pop(linked)
            return NS(status=204)
        if method == "PATCH":
            operation = json.loads(kwargs["body"])["Operations"][0]
            if operation["path"] in {"name", "displayName"}:
                canonical_renames.append(key)
                field, value = operation["path"], operation["value"]
                assert "-replacement-" in c.objects[key][field]
                assert "-replacement-" not in value
                assert kwargs["header_params"]["If-Match"] == "version-1"
                if scenario == "reuse" and field == "displayName":
                    lag[key] = deepcopy(c.objects[key])
                c.objects[key][field] = value
                return NS(status=200)
        if method == "PATCH" and parts[0] == "ConditionGroups":
            writes.append((method, key))
            assert kwargs["header_params"]["If-Match"] == "version-1"
            lag[key] = deepcopy(c.objects[key])
            c.objects[key]["conditions"] = json.loads(kwargs["body"])["Operations"][0]["value"]
            return NS(status=200)
        if method == "POST" and parts[0] == "Conditions" and "-cleanup-" in kwargs["body"]:
            result = send(path, method, **kwargs)
            temporary_conditions.add(("Conditions", result.data["id"]))
            return NS(status=201, data=result.data)
        if method == "PATCH" and key == group_key:
            writes.append((method, key))
            assert kwargs["header_params"]["If-Match"] == "version-1"
            assert json.loads(kwargs["body"])["Operations"] == [{"op": "remove", "path": "members"}]
            lag[key] = deepcopy(c.objects[key])
            c.objects[key]["members"] = []
            return NS(status=204)
        if method == "PATCH" and parts[0] == "NetworkPerimeters":
            writes.append((method, key))
            assert kwargs["header_params"]["If-Match"] == "version-1"
            lag[key] = deepcopy(c.objects[key])
            c.objects[key]["ipAddresses"] = json.loads(kwargs["body"])["Operations"][0]["value"]
            return NS(status=204)
        if method == "POST" and parts[0] == "NetworkPerimeters":
            writes.append((method, key))
        return send(path, method, **kwargs)

    c.client.base_client.call_api.side_effect = call
    frozen = p.prepare(
        plan.registration_id,
        plan.request,
        c.binding,
        plan.previous,
        active_source,
        initial_console=evidence,
    )
    assert frozen.stable_perimeter
    assert frozen.owned_perimeter == (None if scenario == "missing" else original)

    # No-op observations bypass egress, while each mutation goes through its single fence.
    def step(name, mutate, verify, *, observe=None, **kwargs):
        if observe is not None:
            observed = observe()
            if observed is not None:
                return observed
        captured = []
        mutate(lambda: True, captured.append)
        assert len(captured) == 1
        return verify(captured[0])

    applied, objects = p.rebuild_console(frozen, c.subject, step)
    active = next(item for item in objects if item.logical_key == "perimeter")
    assert applied.revision == "version-3"
    assert (
        c.objects["NetworkPerimeters", active.resource_id]["name"]
        == "otm-development-recovery-perimeter"
    )
    assert [item for item in c.objects if item[0] == "NetworkPerimeters"] == [
        ("NetworkPerimeters", active.resource_id)
    ]
    assert (active.resource_id == original.resource_id) == (scenario != "missing")
    retired = (
        "allow",
        "deny",
        "allow_conditions",
        "deny_conditions",
        "network",
        "subject",
        "group",
    )
    if scenario == "legacy":
        retired += ("perimeter",)
    elif scenario == "group_missing":
        retired = retired[:-1]
    elif scenario == "cascade":
        retired = tuple(key for key in retired if key != "subject")
    assert len(group_absence_reads) == 1
    assert [key for method, key in writes if method == "DELETE"] == [
        (ENDPOINTS[key], old_by_key[key].resource_id) for key in retired
    ]
    assert sum(method == "PATCH" for method, _ in writes) == (
        2 if scenario in {"update", "cascade"} else 0
    )
    assert len(temporary_conditions) == (2 if scenario == "cascade" else 0)
    assert not temporary_conditions.intersection(c.objects)
    assert len([key for key in c.objects if key[0] == "Groups"]) == 1
    assert sum(method == "POST" for method, _ in writes) == (scenario == "missing")
    assert sleep.call_count == {"update": 3, "cascade": 3, "reuse": 2}.get(scenario, 1)
    assert len(canonical_renames) == 7
    for receipt in objects:
        if receipt.logical_key in perimeter.RETIREMENT_KEYS:
            field, name = c.console.resource_name(receipt.logical_key, canonical=True)
            assert c.objects[ENDPOINTS[receipt.logical_key], receipt.resource_id][field] == name


# Scoped positive inventory is mandatory even when a resource GET reports HTTP 404.
@pytest.mark.parametrize("fault", ["invalid", "count", "scope", "occupied", "renamed", "detached"])
def test_canonical_selection_stops_on_unproven_custody(fault):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(
        c.subject, c.plan.request.operation_id, reading=True, stable_perimeter=True
    )
    old = c.receipts["perimeter"]
    unrelated = old.model_copy(update={"resource_id": "e" * 32})
    live = c.objects["NetworkPerimeters", old.resource_id]
    if fault == "renamed":
        live["name"] = "different-perimeter"
    elif fault == "detached":
        live["ipAddresses"] = []
    else:
        payload = {"totalResults": 1, "Resources": [dict(live)]}
        if fault == "scope":
            payload["Resources"][0]["domainOcid"] = "elsewhere"
        elif fault == "count":
            payload["totalResults"] = 2
        elif fault == "invalid":
            payload = None
        c.client.base_client.call_api.side_effect = None
        c.client.base_client.call_api.return_value = NS(status=200, data=payload)
    with pytest.raises(
        ValueError, match="INVENTORY_UNVERIFIED|NAME_OCCUPIED|NAME_CHANGED|DETACHED_PERIMETER"
    ):
        perimeter.select_perimeter(
            reader, unrelated, old if fault in {"renamed", "detached"} else None
        )


# Detached-object cleanup cannot proceed if the old rule or graph IDs overlap the active policy.
@pytest.mark.parametrize("fault", ["overlap", "policy_changed"])
def test_retirement_requires_current_policy_to_exclude_old_rule(fault):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    old = c.receipts
    fresh = {
        key: receipt.model_copy(update={"resource_id": f"{index + 90:032x}"})
        for index, (key, receipt) in enumerate(old.items())
    }
    applied = c.console_result
    if fault == "policy_changed":
        rules = (
            applied.rules[0].model_copy(update={"value": fresh["allow"].resource_id}),
            *applied.rules[1:],
        )
        applied = applied.model_copy(update={"rules": rules})
    step = Mock()
    with pytest.raises(ValueError, match="STILL_ACTIVE|ACTIVE_POLICY_CHANGED"):
        perimeter.retire_console_graph(reader, old, fresh, applied, step)
    step.assert_not_called()


# Inventory can reconcile an already missing object; contradictory or changed custody cannot send.
@pytest.mark.parametrize("fault", ["scope", "ocid", "ambiguous", "absent", "token", "receipt"])
def test_retire_exact_object_requires_positive_custody(monkeypatch, fault):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    receipt = c.receipts["network"]
    live = {"ocid": receipt.object_ocid, "meta": {"version": "*"}}
    reader._read = Mock(return_value=live)
    reader.http_versions["Conditions", receipt.resource_id] = "*"
    if fault == "scope":
        receipt = receipt.model_copy(update={"scope": Mock()})
    elif fault == "ocid":
        live["ocid"] += "changed"
    elif fault in {"ambiguous", "absent"}:
        reader._read.side_effect = perimeter.ChildConsoleObjectNotFound(
            "Conditions", receipt.resource_id
        )
        monkeypatch.setattr(perimeter, "absent", Mock(return_value=fault == "absent"))
    fence = Mock()
    capture = Mock()

    # A changed acknowledgement must be rejected without calling transport or the write fence.
    def step(name, mutate, verify, *, reconcile, observe):
        assert reconcile
        if fault == "receipt":
            return verify("e" * 32)
        result = observe()
        if result is None:
            mutate(fence, capture)
        return result

    if fault == "absent":
        perimeter.retire_console_object(reader, receipt, step)
    else:
        with pytest.raises(ValueError, match="CUSTODY|INVENTORY|COMPARE_TOKEN|RETIREMENT_CHANGED"):
            perimeter.retire_console_object(reader, receipt, step)
    fence.assert_not_called()
    capture.assert_not_called()


# A transient deletion observation must stop when the current authority expires during the wait.
def test_retirement_readback_ends_if_authority_changes(monkeypatch):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    original = c.receipts["network"]
    live = c.objects["Conditions", original.resource_id]
    reader.read_guard = Mock(side_effect=[None, ValueError("AUTHORITY_CHANGED")])
    read = c.client.base_client.call_api
    read.side_effect = None
    read.reset_mock()
    read.return_value = NS(status=200, data={"totalResults": 1, "Resources": [live]})
    sleep = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", sleep)

    # A prior send might have reached OCI, so redelivery only checks the existing observation.
    def step(name, mutate, verify, *, reconcile, observe):
        assert reconcile
        return verify(None)

    with pytest.raises(ValueError, match="AUTHORITY_CHANGED"):
        perimeter.retire_console_object(reader, original, step)
    assert read.call_args.args[1] == "GET"
    read.assert_called_once()
    sleep.assert_called_once()


# Failed membership writes or bad readback cannot publish an empty group or reach its DELETE.
@pytest.mark.parametrize("fault", ["status", "receipt", "identity"])
def test_group_clear_requires_verified_readback(fault):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    receipt = c.receipts["group"]
    cluster_call = reader.client.base_client.call_api.side_effect
    patch = Mock(return_value=NS(status=500))

    # Inject either a write rejection or an exact GET whose immutable resource changed.
    def call(path, method, **kwargs):
        if method == "PATCH":
            return patch(path, **kwargs)
        data = cluster_call(path, method, **kwargs)
        if fault == "identity":
            data.data["ocid"] += "changed"
        return data

    reader.client.base_client.call_api.side_effect = call
    fence = Mock(return_value=True)

    # Verification of a retained attempt never re-enters the send callback.
    def step(name, mutate, verify, *, reconcile, observe):
        assert reconcile
        if fault == "receipt":
            return verify("f" * 32)
        if fault == "identity":
            return verify(None)
        assert observe() is None
        return mutate(fence, Mock())

    error, pattern = {
        "status": (ValueError, "SELECTOR_CLEAR_UNVERIFIED"),
        "receipt": (ValueError, "RETIREMENT_CHANGED"),
        "identity": (ChildConsoleBlocked, "READ_UNVERIFIED"),
    }[fault]
    with pytest.raises(error, match=pattern):
        perimeter.clear_retired_group(reader, receipt, step)
    assert patch.call_count == fence.call_count == (1 if fault == "status" else 0)


# The retirement step requires an empty group and rejects an unreadable membership response.
@pytest.mark.parametrize(
    ("members", "error"),
    [
        ([{"value": "e" * 32, "type": "User"}], "SELECTOR_STILL_HAS_MEMBERS"),
        ("malformed", "SELECTOR_MEMBERS_UNVERIFIED"),
    ],
)
def test_group_delete_checks_emptiness_without_examining_member_identity(members, error):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    receipt = c.receipts["group"]
    c.objects["Groups", receipt.resource_id]["members"] = members
    before = len(c.calls)

    # Recheck current state before DELETE in case the earlier clearing step already verified.
    def step(name, mutate, verify, *, reconcile, observe):
        observe()
        pytest.fail("DELETE must wait for an empty group")

    with pytest.raises(ValueError, match=error):
        perimeter.retire_console_object(reader, receipt, step)
    assert [method for _, method, _ in c.calls[before:]] == ["GET"]


# SCIM versions are not HTTP ETags. A metadata-only DELETE preserves exact scope and non-force.
def test_retirement_uses_documented_delete_when_http_etag_is_omitted():
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    receipt = c.receipts["network"]
    c.client.base_client.call_api.side_effect = None
    send = c.client.base_client.call_api
    send.reset_mock()
    send.side_effect = [
        NS(data=dict(c.objects["Conditions", receipt.resource_id], meta={"version": "scim"})),
        NS(status=204),
        NS(status=200, data={"totalResults": 0}),
    ]

    # The exact read happens first, then one fenced delete and independent inventory verification.
    def step(name, mutate, verify, *, reconcile, observe):
        assert observe() is None
        captured = []
        mutate(lambda: True, captured.append)
        return verify(captured[0])

    perimeter.retire_console_object(reader, receipt, step)
    assert [call.args[1] for call in send.call_args_list] == ["GET", "DELETE", "GET"]
    delete = send.call_args_list[1]
    assert delete.args[0] == "/admin/v1/Conditions/" + receipt.resource_id
    assert delete.kwargs["query_params"] == {"forceDelete": False}
    assert delete.kwargs["header_params"] == {}


# Placeholder preparation refuses changed custody and skips a positively absent condition group.
@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("absent", None),
        ("malformed_links", "GROUP_CUSTODY_CHANGED"),
        ("foreign_link", "GROUP_CUSTODY_CHANGED"),
        ("rule_reference", "GROUP_IN_USE"),
        ("name_collision", "NAME_OCCUPIED"),
        ("create_rejected", "CREATE_UNVERIFIED"),
        ("create_readback_changed", "CREATE_UNVERIFIED"),
    ],
)
def test_temporary_condition_requires_detached_exact_owned_group(monkeypatch, fault, expected):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    old = c.receipts
    receipt = old["allow_conditions"]
    previous = {"value": old["subject"].resource_id, "type": "Condition"}
    if fault == "foreign_link":
        previous["value"] = "e" * 32
    group = {"conditions": "malformed" if fault == "malformed_links" else [previous]}
    exact = Mock(side_effect=[None if fault == "absent" else group, None])
    monkeypatch.setattr(perimeter, "exact_object", exact)
    monkeypatch.setattr(
        perimeter,
        "absent",
        Mock(
            side_effect=lambda reader, endpoint, attr, value: (
                not (
                    fault == "rule_reference"
                    and endpoint == "Rules"
                    or fault == "name_collision"
                    and attr == "name"
                )
            )
        ),
    )
    reader.client.base_client.call_api.side_effect = None
    reader.client.base_client.call_api.return_value = NS(status=412)
    reader._read = Mock(return_value={"ocid": old["subject"].object_ocid})
    fence = Mock(return_value=True)

    # Drive the same observe, send, and readback boundaries as the worker.
    def step(name, mutate, verify, *, observe):
        observed = observe()
        if observed is not None:
            return observed
        if fault == "create_readback_changed":
            return verify(old["subject"])
        return mutate(fence, Mock())

    if expected is None:
        assert perimeter.prepare_detached_conditions(reader, receipt, old, step) == (True, None)
    else:
        with pytest.raises(ValueError, match=expected):
            perimeter.prepare_detached_conditions(reader, receipt, old, step)
    assert fence.call_count == (1 if fault == "create_rejected" else 0)


# A retained relink can finish by reading its exact state and must never repeat an uncertain write.
@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("absent", None),
        ("already_linked", None),
        ("unexpected_link", "GROUP_CUSTODY_CHANGED"),
        ("temporary_absent", "CREATE_UNVERIFIED"),
        ("patch_rejected", "LINK_UNVERIFIED"),
        ("receipt", "LINK_UNVERIFIED"),
        ("readback_custody", "GROUP_CUSTODY_CHANGED"),
        ("readback_foreign_link", "GROUP_CUSTODY_CHANGED"),
    ],
)
def test_detached_condition_group_link_is_verified_before_retirement(monkeypatch, fault, expected):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    old = c.receipts
    receipt, temporary = old["allow_conditions"], old["network"]
    links = [{"type": "Condition", "value": old["subject"].resource_id}]
    if fault == "already_linked":
        links[0]["value"] = temporary.resource_id
    if fault in {"unexpected_link", "readback_foreign_link"}:
        links[0]["value"] = "e" * 32
    reader.http_versions["ConditionGroups", receipt.resource_id] = "version-1"
    reader.client.base_client.call_api.side_effect = None
    reader.client.base_client.call_api.return_value = NS(status=412)
    fence, check_detached = Mock(return_value=True), Mock()

    # Model the exact authenticated SCIM group and the scoped temporary resource.
    def exact(reader, item, *, verify=None):
        if item == temporary:
            return None if fault == "temporary_absent" else {}
        if fault == "absent":
            return None
        raw = {
            "id": receipt.resource_id,
            "ocid": "wrong" if fault == "readback_custody" else receipt.object_ocid,
            "domainOcid": receipt.scope.domain_ocid,
            "tenancyOcid": receipt.scope.tenancy_ocid,
            "conditions": links,
        }
        if verify is not None:
            verify(raw)
        return raw

    # A previously sent phase proceeds directly to readback.
    def step(name, mutate, verify, *, reconcile, observe):
        assert reconcile
        if fault == "receipt":
            return verify("e" * 32)
        if fault.startswith("readback_"):
            return verify(None)
        if observe() is None:
            return mutate(fence, Mock())

    monkeypatch.setattr(perimeter, "exact_object", exact)

    # Invoke the relink phase using an independently verified incoming-reference check.
    def call():
        perimeter.replace_detached_conditions(
            reader,
            receipt,
            temporary,
            step,
            check_detached=check_detached,
            already_detached=False,
            owned_ids={old["subject"].resource_id},
        )

    if expected:
        with pytest.raises(ValueError, match=expected):
            call()
    else:
        call()
    assert fence.call_count == (1 if fault == "patch_rejected" else 0)
