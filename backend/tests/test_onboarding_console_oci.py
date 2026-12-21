"""Synthetic recovery rule graphs preserve other users' MFA and reject scope/selector expansion."""

import inspect
import json
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest
from test_onboarding_identity_oci import identity_case

from otm.providers.onboarding_access_oci import ChildAdministratorTargets
from otm.providers.onboarding_console_oci import (
    CONSENT,
    DYNAMIC_GROUP,
    ENDPOINTS,
    KEYS,
    ChildConsoleBlocked,
    ChildConsoleObjectDrift,
    ChildConsoleWriter,
    ConsoleRuleReference,
    contains_exact,
)
from otm.recovery_console import RecoveryConsoleSettings


# Every response is an in-memory child-scoped SCIM object; no parent or external SDK is reachable.
def console_case(*, environment="development", ownerless=None):
    c = identity_case("recovery")
    c.binding = c.writer._binding(c.user, c.request)
    c.targets = ChildAdministratorTargets(
        scope=c.scope, group_id="c" * 32, group_ocid="ocid1.group.oc1..synthetic", role_id="d" * 32
    )
    c.console = ChildConsoleWriter(
        c.writer,
        c.binding,
        RecoveryConsoleSettings(allowed_cidrs=["192.0.2.0/24", "2001:db8::/64"]),
        administrator_targets=c.targets,
        environment=environment,
        ownerless=ownerless,
        temporary_owner="a" * 32 if ownerless is True else None,
    )
    c.objects, c.receipts, c.calls, c.captured = {}, {}, [], []
    scope = dict(tenancyOcid=c.scope.tenancy_ocid, domainOcid=c.scope.domain_ocid)
    c.original_rules = [
        {"value": "OciConsoleAdminMFARule", "sequence": 1},
        {"value": "OciConsoleMFANonAdminRule", "sequence": 2},
    ]
    c.objects[("Apps", "OciConsole_APPID")] = dict(
        id="OciConsole_APPID", active=True, signonPolicy={"value": "OciConsolePolicy"}, **scope
    )
    c.objects[("Policies", "OciConsolePolicy")] = dict(
        id="OciConsolePolicy",
        active=True,
        policyType={"value": "SignOn"},
        meta={"version": "version-1"},
        rules=c.original_rules,
        **scope,
    )
    for ref in c.original_rules:
        c.objects[("Rules", ref["value"])] = dict(
            id=ref["value"], policyType={"value": "SignOn"}, **scope
        )

    # Record only the exact fixed endpoint and payload; Oracle metadata may add unrelated fields.
    def call(path, method, **kwargs):
        inspect.signature(oci.base_client.BaseClient.call_api).bind(None, path, method, **kwargs)
        if isinstance(kwargs.get("body"), str):
            kwargs["body"] = json.loads(kwargs["body"])
        parts = path.split("/")
        endpoint = parts[3]
        c.calls.append((endpoint, method, deepcopy(kwargs.get("body"))))
        if method == "GET":
            attributes = kwargs.get("query_params", {}).get("attributes", "").split(",")
            assert "clientSecret" not in attributes
            needed = (
                "members" if endpoint == "Groups" else "rules" if endpoint == "Policies" else "id"
            )
            assert needed in attributes
            if endpoint == "Groups":
                assert DYNAMIC_GROUP in attributes
            if endpoint == "Policies":
                assert "policyGroovy" in attributes
            return NS(
                data=deepcopy(c.objects[(endpoint, parts[4])]),
                headers={
                    "etag": c.objects[(endpoint, parts[4])]
                    .get("meta", {})
                    .get("version", "version-1")
                },
            )
        if method == "PATCH" and endpoint == "Groups":
            from otm.providers.onboarding_console_oci import OWNER_GROUP

            obj = c.objects[("Groups", parts[4])]
            assert kwargs["header_params"]["If-Match"] == "version-1"
            assert kwargs["body"]["Operations"] == [
                {"op": "replace", "path": OWNER_GROUP + ":owners", "value": []}
            ]
            obj[OWNER_GROUP] = {"owners": []}
            return NS(data=deepcopy(obj))
        if method == "PATCH":
            policy = c.objects[("Policies", "OciConsolePolicy")]
            assert kwargs["header_params"]["If-Match"] == policy["meta"]["version"]
            policy["rules"] = deepcopy(kwargs["body"]["Operations"][0]["value"])
            policy["meta"]["version"] = (
                "version-3" if policy["meta"]["version"] == "version-2" else "version-2"
            )
            assert kwargs["body"]["Operations"][1:] == [
                {"op": "add", "path": CONSENT + "consent", "value": True},
                {
                    "op": "add",
                    "path": CONSENT + "justification",
                    "value": "MFA Configured in Custom Policy",
                },
            ]
            return NS(data=deepcopy(policy), status=200)
        assert method == "POST"
        identifier = f"{sum(method == 'POST' for _, method, _ in c.calls):032x}"
        obj = dict(
            kwargs["body"],
            id=identifier,
            ocid="ocid1.domainresource.oc1..synthetic" + identifier,
            **scope,
        )
        if endpoint == "Groups":
            obj[DYNAMIC_GROUP] = {"membershipType": "static"}
            if ownerless is True:
                from otm.providers.onboarding_console_oci import OWNER_GROUP

                obj[OWNER_GROUP] = {"owners": [{"value": "a" * 32, "type": "User"}]}
                obj["meta"] = {"version": "version-1"}
        c.objects[(endpoint, identifier)] = obj
        return NS(data=deepcopy(obj))

    for ref in c.original_rules:
        c.objects[("Rules", ref["value"])]["active"] = True
        c.objects[("Rules", ref["value"])]["return"] = [
            {"name": "effect", "value": "ALLOW"},
            {"name": "reAuthenticate", "value": "false"},
            {"name": "2FAFactors", "value": '["TOTP","PUSH","FIDO_AUTHENTICATOR","BYPASSCODE"]'},
            {"name": "authenticationFactor", "value": "IDP+2FA"},
            {"name": "allowUserToSkip2FAEnrolment", "value": "false"},
            {"name": "2FAFrequency", "value": "ALWAYS"},
        ]
    c.objects[("Rules", "OciConsoleMFANonAdminRule")]["conditionGroup"] = {
        "type": "Condition",
        "value": "f" * 32,
    }
    c.objects[("Conditions", "f" * 32)] = dict(
        id="f" * 32, attributeName="target.action", operator="eq", attributeValue='"Login"', **scope
    )
    c.objects[("Rules", "OciConsoleAdminMFARule")]["conditionGroup"] = {
        "type": "ConditionGroup",
        "value": "9" * 32,
    }
    c.objects[("ConditionGroups", "9" * 32)] = dict(
        id="9" * 32,
        operator="and",
        conditions=[
            {"type": "Condition", "value": "8" * 32},
            {"type": "Condition", "value": "7" * 32},
        ],
        **scope,
    )
    c.objects[("Conditions", "8" * 32)] = dict(
        id="8" * 32,
        attributeName="user.groups[*].value",
        operator="coany",
        attributeValue=json.dumps([c.targets.group_id], separators=(",", ":")),
        **scope,
    )
    c.objects[("Conditions", "7" * 32)] = dict(
        id="7" * 32,
        attributeName="user.urn:ietf:params:scim:schemas:oracle:idcs:extension:user:User:appRoles[*].adminRole",
        operator="co",
        attributeValue='["true"]',
        **scope,
    )
    c.client.base_client.call_api.side_effect = call

    # Each accepted object is retained before its independent read and before the next reference.
    def complete():
        for key in c.console.keys:
            receipt = c.console.create(
                key, c.receipts, before_write=Mock(), capture_receipt=c.captured.append
            )
            assert c.console.inspect(receipt, c.receipts) == receipt
            c.receipts[key] = receipt
        return c.receipts

    c.complete = complete
    return c


# The whole graph targets only the recovery account and an exact approved-network expression.
def test_console_graph_exact_selector_network_and_preserved_mfa():
    c = console_case()
    c.complete()
    assert len(c.captured) == 8
    group = c.objects[("Groups", c.receipts["group"].resource_id)]
    assert group["members"] == [{"value": c.binding.scim_id, "type": "User"}]
    network = c.objects[("Conditions", c.receipts["network"].resource_id)]
    assert (network["attributeName"], network["operator"], network["attributeValue"]) == (
        "client.ip",
        "eq",
        '#inIPRange("' + c.receipts["perimeter"].resource_id + '")',
    )
    condition = c.objects[("ConditionGroups", c.receipts["allow_conditions"].resource_id)]
    assert condition["operator"] == "and" and [x["value"] for x in condition["conditions"]] == [
        c.receipts["subject"].resource_id,
        c.receipts["network"].resource_id,
    ]
    snapshot = c.console.policy()
    patch = c.console.assignment_payload(snapshot, c.receipts)
    assert patch["Operations"][0]["value"] == [
        {"value": c.receipts["allow"].resource_id, "sequence": 1},
        {"value": c.receipts["deny"].resource_id, "sequence": 2},
        {"value": "OciConsoleAdminMFARule", "sequence": 3},
        {"value": "OciConsoleMFANonAdminRule", "sequence": 4},
    ]
    assert [x[1] for x in c.calls].count("POST") == 8
    assert not any(method in {"PATCH", "DELETE", "PUT"} for _, method, _ in c.calls)
    assert c.objects[("Policies", "OciConsolePolicy")]["rules"] == c.original_rules


# A reordered AND group is equivalent only when both original typed references still match.
@pytest.mark.parametrize("damage", [None, "substituted", "duplicate", "operator", "predicate"])
def test_allow_condition_readback_accepts_only_exact_reordered_and(damage):
    c = console_case()
    c.complete()
    receipt = c.receipts["allow_conditions"]
    previous = {key: c.receipts[key] for key in ("group", "perimeter", "subject", "network")}
    group = c.objects[("ConditionGroups", receipt.resource_id)]
    group["conditions"].reverse()
    if damage == "substituted":
        group["conditions"][0]["value"] = "f" * 32
    elif damage == "duplicate":
        group["conditions"][0] = dict(group["conditions"][1])
    elif damage == "operator":
        group["operator"] = "or"
    elif damage == "predicate":
        group["evaluateConditionGroupIf"] = "unexpected predicate"
    if damage:
        with pytest.raises(ChildConsoleObjectDrift):
            c.console.inspect(receipt, previous)
    else:
        assert c.console.inspect(receipt, previous) == receipt


# Accepted IDs survive a failed receipt commit; the writer never silently performs a second call.
def test_console_receipt_capture_precedes_read_and_no_implicit_retry():
    c = console_case()
    receipt = c.console.create("group", {}, before_write=Mock(), capture_receipt=c.captured.append)
    assert c.captured == [receipt] and [m for _, m, _ in c.calls] == ["POST"]
    c = console_case()
    with pytest.raises(RuntimeError):
        c.console.create(
            "group", {}, before_write=Mock(), capture_receipt=Mock(side_effect=RuntimeError())
        )
    assert len(c.calls) == 1


# An authority failure before the SDK boundary produces no resource, even with a valid graph.
def test_console_authority_gate_prevents_request():
    c = console_case()
    with pytest.raises(RuntimeError):
        c.console.create(
            "group", {}, before_write=Mock(side_effect=RuntimeError()), capture_receipt=Mock()
        )
    assert c.calls == []


# A wrong scope or purpose can never select another user for an MFA exemption.
@pytest.mark.parametrize("change", [{"purpose": "automation"}, {"scope": None}])
def test_console_rejects_unrelated_subject(change):
    c = console_case()
    if change.get("scope", True) is None:
        change["scope"] = c.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..other"})
    with pytest.raises(ValueError):
        ChildConsoleWriter(
            c.writer,
            c.binding.model_copy(update=change),
            c.console.desired,
            environment="development",
        )


# Missing ancestors, modified payload commitments and foreign resources never authorize a create.
@pytest.mark.parametrize("variant", ["missing", "hash", "scope", "key"])
def test_console_rejects_changed_dependency_receipts(variant):
    c = console_case()
    c.complete()
    prior = {"group": c.receipts["group"]}
    if variant == "missing":
        prior = {}
    else:
        field = {"hash": "payload_hash", "scope": "scope", "key": "logical_key"}[variant]
        value = {
            "hash": "0" * 64,
            "scope": c.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..other"}),
            "key": "deny",
        }[variant]
        prior["group"] = prior["group"].model_copy(update={field: value})
    with pytest.raises(ValueError):
        c.console.payload("perimeter", prior)


# Scope/identity and exact semantic readback fail closed, including an extra group member or CIDR.
@pytest.mark.parametrize(
    "variant",
    [
        "scope",
        "id",
        "ocid",
        "member",
        "member_ocid",
        "member_value",
        "member_type",
        "member_unknown",
        "member_invalid",
        "dynamic",
        "dynamic_rule",
        "membership_missing",
        "membership_null",
        "membership_unknown",
        "cidr",
        "receipt",
    ],
)
def test_console_inspection_detects_expansion_and_binding_changes(variant):
    c = console_case()
    c.complete()
    key = "perimeter" if variant == "cidr" else "group"
    receipt = c.receipts[key]
    raw = c.objects[(ENDPOINTS[key], receipt.resource_id)]
    if variant == "scope":
        raw["domainOcid"] = "ocid1.domain.oc1..other"
    elif variant == "id":
        raw["id"] = "f" * 32
    elif variant == "ocid":
        raw["ocid"] = "ocid1.group.oc1..other"
    elif variant == "member":
        raw["members"].append({"value": "f" * 32, "type": "User"})
    elif variant == "member_ocid":
        raw["members"][0]["ocid"] = "ocid1.user.oc1..other"
    elif variant == "member_value":
        raw["members"][0]["value"] = "f" * 32
    elif variant == "member_type":
        raw["members"][0]["type"] = "Group"
    elif variant == "member_unknown":
        raw["members"][0]["unexpectedSelector"] = "all"
    elif variant == "member_invalid":
        raw["members"][0] = "invalid"
    elif variant == "dynamic":
        raw[DYNAMIC_GROUP] = {"membershipType": "dynamic"}
    elif variant == "dynamic_rule":
        raw[DYNAMIC_GROUP] = {"membershipType": "static", "membershipRule": "all"}
    elif variant == "membership_missing":
        del raw[DYNAMIC_GROUP]
    elif variant == "membership_null":
        raw[DYNAMIC_GROUP] = None
    elif variant == "membership_unknown":
        raw[DYNAMIC_GROUP] = {"membershipType": "static", "unknown": True}
    elif variant == "cidr":
        raw["ipAddresses"].append({"type": "CIDR", "version": "IPV4", "value": "198.51.100.0/24"})
    else:
        receipt = receipt.model_copy(update={"payload_hash": "0" * 64})
    prior = {k: c.receipts[k] for k in KEYS[: KEYS.index(key)]}
    with pytest.raises(ValueError):
        c.console.inspect(receipt, prior)


# Oracle's read-only membership enrichment must not strand an accepted exact-user group.
def test_console_group_inspection_accepts_documented_membership_metadata_without_writing():
    c = console_case()
    c.complete()
    receipt = c.receipts["group"]
    c.objects[("Groups", receipt.resource_id)][DYNAMIC_GROUP] = {"membershipType": "static"}
    member = c.objects[("Groups", receipt.resource_id)]["members"][0]
    member.update(
        dateAdded="2026-01-01T00:00:00Z",
        membershipOcid="ocid1.groupmembership.oc1..synthetic",
        name="synthetic-recovery",
        ocid=c.binding.user_ocid,
        display="Synthetic Recovery",
        **{
            "$ref": "https://synthetic.identity.oraclecloud.com/admin/v1/Users/" + c.binding.scim_id
        },
    )
    before = len(c.calls)
    assert c.console.inspect(receipt, {}) == receipt
    assert all(method == "GET" for _, method, _ in c.calls[before:])


# Oracle's display label cannot alter a rule reference; only its exact ID and type authorize it.
@pytest.mark.parametrize("key", ["allow", "deny"])
@pytest.mark.parametrize("damage", [None, "value", "type", "unknown"])
def test_console_rule_condition_label_preserves_exact_reference(key, damage):
    c = console_case()
    c.complete()
    receipt = c.receipts[key]
    ref = c.objects[("Rules", receipt.resource_id)]["conditionGroup"]
    ref["name"] = "synthetic-condition-label"
    if damage is not None:
        ref[damage] = "unexpected"
    prior = {k: c.receipts[k] for k in KEYS[: KEYS.index(key)]}
    before = len(c.calls)
    if damage is None:
        assert c.console.inspect(receipt, prior) == receipt
    else:
        with pytest.raises(ValueError, match="CHILD_CONSOLE_READBACK_CHANGED"):
            c.console.inspect(receipt, prior)
    assert all(method == "GET" for _, method, _ in c.calls[before:])


# Rule order, assignment, activation and conditional versions are independently read prerequisites.
@pytest.mark.parametrize(
    "variant", ["app", "policy", "type", "version", "duplicate", "order", "rule"]
)
def test_console_policy_snapshot_rejects_incomplete_or_changed_policy(variant):
    c = console_case()
    app = c.objects[("Apps", "OciConsole_APPID")]
    policy = c.objects[("Policies", "OciConsolePolicy")]
    if variant == "app":
        app["signonPolicy"]["value"] = "unrelated"
    elif variant == "policy":
        policy["active"] = False
    elif variant == "type":
        policy["policyType"]["value"] = "Authorization"
    elif variant == "version":
        policy["meta"] = {}
    elif variant == "duplicate":
        policy["rules"][1]["value"] = policy["rules"][0]["value"]
    elif variant == "order":
        policy["rules"].reverse()
    else:
        c.objects[("Rules", "OciConsoleAdminMFARule")]["policyType"]["value"] = "Authorization"
    with pytest.raises(ValueError):
        c.console.policy()


# Reusing a previously assigned recovery rule cannot duplicate it or change existing precedence.
def test_console_assignment_rejects_existing_rule_and_extra_objects():
    c = console_case()
    c.complete()
    snapshot = c.console.policy()
    changed = snapshot.model_copy(
        update={"rules": (ConsoleRuleReference(value=c.receipts["allow"].resource_id, sequence=1),)}
    )
    with pytest.raises(ValueError):
        c.console.assignment_payload(changed, c.receipts)
    with pytest.raises(ValueError):
        c.console.assignment_payload(snapshot, {**c.receipts, "extra": c.receipts["group"]})


# No response-derived path can escape the fixed SCIM endpoint or invoke another directory operation.
@pytest.mark.parametrize(
    "endpoint,identifier", [("Users", "f" * 32), ("Rules", "../Users/x"), ("Rules", "x?y=z")]
)
def test_console_read_rejects_dynamic_endpoint_and_path(endpoint, identifier):
    c = console_case()
    with pytest.raises(ValueError):
        c.console._read(endpoint, identifier)
    assert c.calls == []


# Strict semantic comparison permits generated metadata but rejects ordering/type/selector changes.
@pytest.mark.parametrize(
    "actual,expected,valid",
    [
        ({"a": 1, "meta": {}}, {"a": 1}, True),
        ({"a": True}, {"a": 1}, False),
        ([{"value": "a", "meta": {}}], [{"value": "a"}], True),
        ([1, 2], [2, 1], False),
        ([], {}, False),
        ({"a": 1}, {"b": 1}, False),
    ],
)
def test_console_exact_semantics(actual, expected, valid):
    assert contains_exact(actual, expected) is valid


# The real raw Console path is exercised beneath call_api, including damaged headers and redirects.
@pytest.mark.parametrize("mode", ["headers", "redirect307", "redirect308", "success"])
def test_console_create_uses_qualified_real_single_send_transport(monkeypatch, mode):
    from test_oci_write_transport import real_client

    from otm.providers.oci_write_transport import require_write_transport

    c = console_case()
    client, adapter = real_client(monkeypatch, mode)
    c.console.client = client
    c.writer.client = client
    c.writer.verify_scope = Mock()
    c.writer.transport_guard = require_write_transport
    captured = []
    if mode == "success":
        receipt = c.console.create(
            "group", {}, before_write=Mock(), capture_receipt=captured.append
        )
        assert captured == [receipt] and receipt.resource_id == "a" * 32
    else:
        with pytest.raises(ChildConsoleBlocked):
            c.console.create("group", {}, before_write=Mock(), capture_receipt=captured.append)
        assert captured == []
    assert adapter.sent == [("POST", client.base_client.endpoint + "/admin/v1/Groups")]


# Projections expose executable overrides; none may collapse into innocent name/value data.
@pytest.mark.parametrize("variant", ["policy", "return", "fallback", "false_active", "evaluation"])
def test_console_mfa_qualification_rejects_executable_overrides_and_unknown_effective_rules(
    variant,
):
    c = console_case()
    if variant == "policy":
        c.objects[("Policies", "OciConsolePolicy")]["policyGroovy"] = "synthetic override"
    elif variant == "return":
        c.objects[("Rules", "OciConsoleAdminMFARule")]["return"][0]["returnGroovy"] = (
            "synthetic override"
        )
    elif variant == "fallback":
        c.objects[("Conditions", "f" * 32)]["attributeValue"] = '"OtherAction"'
    elif variant == "false_active":
        c.objects[("Rules", "OciConsoleAdminMFARule")]["active"] = False
    else:
        c.objects[("Conditions", "f" * 32)]["evaluateConditionIf"] = "synthetic condition"
    with pytest.raises(ValueError, match="CHILD_CONSOLE_"):
        c.console.policy()
    assert all(method == "GET" for _, method, _ in c.calls)


# Raw provider errors can echo private CIDRs; only fixed read/unknown-effect errors leave here.
@pytest.mark.parametrize("method", ["read", "create"])
def test_console_provider_error_text_is_suppressed(method):
    import traceback

    c = console_case()
    c.client.base_client.call_api.side_effect = RuntimeError("PRIVATE_PROVIDER_RESPONSE")
    with pytest.raises(ChildConsoleBlocked) as failure:
        if method == "read":
            c.console._read("Policies", "OciConsolePolicy")
        else:
            c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    assert "PRIVATE_PROVIDER_RESPONSE" not in "".join(traceback.format_exception(failure.value))
    assert len(c.client.base_client.call_api.call_args_list) == 1


# A conditional assignment preserves default MFA and independently reads the complete new graph.
def test_console_conditional_apply_and_post_patch_reconciliation():
    c = console_case()
    c.complete()
    snapshot = c.console.policy()
    accepted = []
    result = c.console.apply(
        snapshot, c.receipts, before_write=Mock(), capture_receipt=accepted.append
    )
    assert accepted == [result]
    verified = c.console.applied(result, snapshot, c.receipts)
    assert verified.revision == "version-2"
    assert verified.rules[-2:] == tuple(
        ConsoleRuleReference(value=r["value"], sequence=i + 3)
        for i, r in enumerate(c.original_rules)
    )
    assert [method for _, method, _ in c.calls].count("PATCH") == 1
    assert CONSENT.rstrip(":") not in c.objects[("Policies", "OciConsolePolicy")]
    assert c.console.applied(verified, snapshot, c.receipts) == verified
    assert [method for _, method, _ in c.calls].count("PATCH") == 1


# Replacement swaps both old references while retaining the stock fallback and exact compare token.
@pytest.mark.parametrize("existing", ["changed", "partial", "removed", "foreign", "stock"])
def test_console_conditional_replacement(existing):
    c = console_case()
    c.complete()
    initial = c.console.policy()
    applied = c.console.apply(initial, c.receipts, before_write=Mock(), capture_receipt=Mock())
    retiring = tuple(rule.value for rule in applied.rules[:2])
    policy = c.objects["Policies", "OciConsolePolicy"]
    if existing == "changed":
        c.objects["Rules", retiring[0]]["active"] = False
    if existing in {"partial", "removed"}:
        del policy["rules"][: 1 if existing == "partial" else 2]
    if existing == "foreign":
        policy["rules"][0]["value"] = "unknown-rule"
    if existing == "stock":
        policy["rules"].pop()
    make = ChildConsoleWriter(
        c.writer,
        c.binding.model_copy(update={"scim_id": "f" * 32}),
        c.console.desired,
        environment="development",
        administrator_targets=c.targets,
        replacement_operation=uuid4(),
    )
    if existing in {"foreign", "stock"}:
        with pytest.raises(ValueError, match="MFA_QUALIFICATION_REQUIRED"):
            make.policy(retiring_rules=retiring)
        assert [method for _, method, _ in c.calls].count("PATCH") == 1
        return
    snapshot = make.policy(retiring_rules=retiring)
    receipts = {}
    for name in make.keys:
        receipts[name] = make.create(name, receipts, before_write=Mock(), capture_receipt=Mock())
    accepted = []
    result = make.apply(
        snapshot,
        receipts,
        before_write=Mock(),
        capture_receipt=accepted.append,
        retiring_rules=retiring,
    )
    assert accepted == [result]
    verified = make.applied(result, snapshot, receipts, retiring_rules=retiring)
    assert verified.revision == "version-3"
    assert [rule.value for rule in verified.rules] == [
        receipts["allow"].resource_id,
        receipts["deny"].resource_id,
        "OciConsoleAdminMFARule",
        "OciConsoleMFANonAdminRule",
    ]
    assert [method for _, method, _ in c.calls].count("PATCH") == 2


# Missing compare tokens, changed stock rules or owner-expanded group membership block assignment.
@pytest.mark.parametrize("damage", ["stale", "group", "receipt", "scope", "post_policy"])
def test_console_assignment_and_readback_hold_on_drift(damage):
    c = console_case()
    c.complete()
    snapshot = c.console.policy()
    if damage == "stale":
        c.objects[("Policies", "OciConsolePolicy")]["meta"]["version"] = "newer"
    elif damage == "group":
        c.objects[("Groups", c.receipts["group"].resource_id)]["members"].append(
            {"value": "f" * 32, "type": "User"}
        )
    if damage in {"stale", "group"}:
        with pytest.raises((ValueError, ChildConsoleBlocked)):
            c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
        assert not any(method == "PATCH" for _, method, _ in c.calls)
        return
    result = c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
    if damage == "receipt":
        result = result.model_copy(update={"rules": ()})
    elif damage == "scope":
        result = result.model_copy(
            update={
                "scope": c.scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
            }
        )
    else:
        c.objects[("Policies", "OciConsolePolicy")]["rules"].reverse()
    with pytest.raises((ValueError, ChildConsoleBlocked)):
        c.console.applied(result, snapshot, c.receipts)
    assert [method for _, method, _ in c.calls].count("PATCH") == 1


# Failed or lost PATCH responses are sanitized and never cause a second external request.
@pytest.mark.parametrize("status", [412, 500, None])
def test_console_patch_failure_retains_unknown_effect_without_retry(status):
    c = console_case()
    c.complete()
    snapshot = c.console.policy()
    original = c.client.base_client.call_api.side_effect
    writes = []

    # Simulate one conditional write failing after the final authority check.
    def failing(path, method, **kwargs):
        if method == "PATCH":
            writes.append(path)
            if status is None:
                raise TimeoutError("private network material")
            return NS(status=status, data={})
        return original(path, method, **kwargs)

    c.client.base_client.call_api.side_effect = failing
    captured = Mock()
    with pytest.raises(ChildConsoleBlocked, match="^CHILD_CONSOLE_OUTCOME_UNKNOWN$"):
        c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=captured)
    assert writes == ["/admin/v1/Policies/OciConsolePolicy"]
    captured.assert_not_called()


# The real SDK must send JSON bytes for the SCIM media type, rather than form-encoding a dict.
@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_console_real_sdk_wire_body_is_json(monkeypatch, method):
    from test_oci_write_transport import real_client

    from otm.providers.oci_write_transport import require_write_transport

    c = console_case()
    if method == "PATCH":
        c.complete()
        snapshot = c.console.policy()
        payload = c.console.assignment_payload(snapshot, c.receipts)
        c.console.assignment_payload = Mock(return_value=payload)
    client, adapter = real_client(monkeypatch, "success")
    c.writer.client = c.console.client = client
    c.writer.transport_guard = require_write_transport
    if method == "POST":
        c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    else:
        c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
    assert len(adapter.requests) == 1
    request = adapter.requests[0]
    assert request.method == method
    assert request.headers["Content-Type"] == "application/scim+json"
    body = json.loads(request.body)
    if method == "POST":
        assert (
            body["displayName"] == "otm-development-recovery-console" and len(body["members"]) == 1
        )
    else:
        assert body == payload and request.headers["If-Match"] == snapshot.etag


# Non-prod qualification proved the SCIM resource version protects updates without an ETag header.
def test_console_assignment_uses_qualified_scim_version_when_http_etag_is_absent():
    c = console_case()
    c.complete()
    original = c.client.base_client.call_api.side_effect

    # Model Oracle's actual GET shape while retaining changed SCIM versions after PATCH.
    def no_etag(path, method, **kwargs):
        result = original(path, method, **kwargs)
        if method == "GET":
            result.headers = {}
        return result

    c.client.base_client.call_api.side_effect = no_etag
    snapshot = c.console.policy()
    assert snapshot.etag is None
    result = c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
    assert c.console.applied(result, snapshot, c.receipts).revision != snapshot.version


# Optional stock activation metadata follows Oracle's preconfigured SignOn contract, not new rules.
@pytest.mark.parametrize("active", [None, True, False, 1, "true"])
def test_console_stock_activation_metadata_is_narrowly_interpreted(active):
    c = console_case()
    c.objects[("Rules", "OciConsoleAdminMFARule")]["active"] = active
    if active is None or active is True:
        assert c.console.policy().rules[0].value == "OciConsoleAdminMFARule"
    else:
        with pytest.raises(ValueError):
            c.console.policy()


# Administrator scope, default precedence and explicit recovery activation cannot be broadened.
@pytest.mark.parametrize(
    "damage",
    [
        "stock_order",
        "admin_group",
        "admin_predicate",
        "admin_operator",
        "admin_extra",
        "recovery_active",
        "version",
    ],
)
def test_console_structural_mfa_and_post_assignment_evidence_rejects_drift(damage):
    c = console_case()
    if damage == "stock_order":
        c.objects[("Policies", "OciConsolePolicy")]["rules"] = [
            {"value": "OciConsoleMFANonAdminRule", "sequence": 1},
            {"value": "OciConsoleAdminMFARule", "sequence": 2},
        ]
    elif damage == "admin_group":
        c.objects[("Conditions", "8" * 32)]["attributeValue"] = '["' + "e" * 32 + '"]'
    elif damage == "admin_predicate":
        c.objects[("Conditions", "7" * 32)]["attributeValue"] = '["false"]'
    elif damage == "admin_operator":
        c.objects[("ConditionGroups", "9" * 32)]["operator"] = "or"
    elif damage == "admin_extra":
        c.objects[("ConditionGroups", "9" * 32)]["conditions"].append(
            {"type": "Condition", "value": "6" * 32}
        )
    if damage.startswith("stock") or damage.startswith("admin"):
        with pytest.raises(ValueError):
            c.console.policy()
        return
    c.complete()
    snapshot = c.console.policy()
    result = c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
    if damage == "recovery_active":
        c.objects[("Rules", c.receipts["allow"].resource_id)].pop("active")
    else:
        c.objects[("Policies", "OciConsolePolicy")]["meta"]["version"] = snapshot.version
    with pytest.raises((ValueError, ChildConsoleBlocked)):
        c.console.applied(result, snapshot, c.receipts)


# Child IAM resources carry the same explicit environment naming used by parent infrastructure.
@pytest.mark.parametrize("environment", ["development", "staging", "production"])
def test_recovery_group_and_rule_names_use_consistent_environment(environment):
    c = console_case(environment=environment)
    group = c.console.payload("group", {})
    assert group["displayName"] == f"otm-{environment}-recovery-console"
    receipt = c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    assert c.console.payload("perimeter", {"group": receipt})["name"] == (
        f"otm-{environment}-recovery-perimeter"
    )


# Unknown environment text cannot become an OCI resource name through an implicit fallback.
def test_recovery_console_names_reject_unrecognized_environment():
    with pytest.raises(ValueError, match="OCI_RESOURCE_ENVIRONMENT_REQUIRED"):
        console_case(environment="dev")


# A wildcard or malformed compare token must never become a permission to overwrite policy edits.
@pytest.mark.parametrize("token", ["*", " * ", " ", "x\r\nIf-Match: *", "x\ty"])
@pytest.mark.parametrize("field", ["etag", "version"])
def test_console_snapshot_rejects_unsafe_compare_tokens(token, field):
    c = console_case()
    snapshot = c.console.policy()
    with pytest.raises(ValueError):
        type(snapshot).model_validate({**snapshot.model_dump(), field: token})


# Real group creation can assign the creator even with no membership; ownership gets one
# independently receipted conditional PATCH and readback before any other Console object.
@pytest.mark.parametrize(
    "damage", [None, "owner", "member", "dynamic", "version", "scope", "lost_ack", "readback"]
)
def test_ownerless_recipe_clears_only_exact_temporary_creator(damage):
    from otm.providers.onboarding_console_oci import OWNER_GROUP

    c = console_case()
    c.console.ownerless = True
    c.console.temporary_owner = "a" * 32
    c.console.keys = ("group", "group_ownership", *KEYS[1:])
    group = c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    value = c.objects[("Groups", group.resource_id)]
    value[OWNER_GROUP] = {"owners": [{"value": "a" * 32, "type": "User"}]}
    value["meta"] = {"version": "version-1"}
    original = c.client.base_client.call_api.side_effect
    patches = []
    captured = []

    # Keep the production transport and exact If-Match shape while emulating only this PATCH.
    def call(path, method, **kwargs):
        if method != "PATCH":
            result = original(path, method, **kwargs)
            if damage == "version":
                result.headers = {}
                result.data.pop("meta", None)
            return result
        assert path == "/admin/v1/Groups/" + group.resource_id
        assert kwargs["header_params"]["If-Match"] == "version-1"
        patches.append(json.loads(kwargs["body"]))
        value[OWNER_GROUP] = {"owners": []}
        if damage == "lost_ack":
            raise TimeoutError()
        return NS(data=deepcopy(value))

    c.client.base_client.call_api.side_effect = call
    if damage == "owner":
        value[OWNER_GROUP]["owners"][0]["value"] = "b" * 32
    elif damage == "member":
        value["members"].append({"value": "b" * 32, "type": "User"})
    elif damage == "dynamic":
        value[DYNAMIC_GROUP] = {"membershipType": "dynamic"}
    elif damage == "scope":
        value["tenancyOcid"] = "ocid1.tenancy.oc1..other"
    gate = Mock()
    if damage in {"owner", "member", "dynamic", "version", "scope"}:
        with pytest.raises((ValueError, ChildConsoleBlocked)):
            c.console.create(
                "group_ownership",
                {"group": group},
                before_write=gate,
                capture_receipt=captured.append,
            )
        assert not patches and not captured
        gate.assert_not_called()
    elif damage == "lost_ack":
        with pytest.raises(ChildConsoleBlocked):
            c.console.create(
                "group_ownership",
                {"group": group},
                before_write=gate,
                capture_receipt=captured.append,
            )
        assert len(patches) == 1 and not captured
    else:
        receipt = c.console.create(
            "group_ownership", {"group": group}, before_write=gate, capture_receipt=captured.append
        )
        assert captured == [receipt] and len(patches) == 1
        assert patches[0]["Operations"] == [
            {"op": "replace", "path": OWNER_GROUP + ":owners", "value": []}
        ]
        assert value["members"] == [{"value": c.binding.scim_id, "type": "User"}]
        if damage == "readback":
            value[OWNER_GROUP]["owners"] = [{"value": "a" * 32, "type": "User"}]
            with pytest.raises(ValueError):
                c.console.inspect(receipt, {"group": group})
        else:
            assert c.console.inspect(receipt, {"group": group}) == receipt
        assert len(patches) == 1


# An omitted/null extension and an explicit empty array are the only equivalent empty owner shapes.
@pytest.mark.parametrize(
    "bad",
    [False, "", [], {}, {"owners": False}, {"owners": ""}, {"owners": {}}, {"owners": [False]}],
)
def test_ownership_readback_rejects_malformed_empty_values(bad):
    from otm.providers.onboarding_console_oci import OWNER_GROUP

    c = console_case(ownerless=True)
    group = c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    value = c.objects[("Groups", group.resource_id)]
    value[OWNER_GROUP] = bad
    with pytest.raises(ValueError):
        c.console.ownership_state(value, group, cleared=True)


# The exact previous owner after an ACK can propagate, while no ownership mutation is repeated.
def test_owner_removal_readback_retries_only_exact_old_owner():
    from otm.providers.onboarding_console_oci import OWNER_GROUP
    from otm.providers.read_backoff_oci import retry_read

    c = console_case(ownerless=True)
    group = c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    receipt = c.console.create(
        "group_ownership", {"group": group}, before_write=Mock(), capture_receipt=Mock()
    )
    value = c.objects[("Groups", group.resource_id)]
    value[OWNER_GROUP] = {"owners": [{"value": "a" * 32, "type": "User"}]}

    # Oracle's positive acknowledgement is retained before a stale exact-owner GET becomes empty.
    def pause(_):
        value[OWNER_GROUP] = {"owners": []}

    assert retry_read(lambda: c.console.inspect(receipt, {"group": group}), pause=pause) == receipt
    assert sum(method == "PATCH" for _, method, _ in c.calls) == 1


# Empty or omitted preflight ownership cannot authorize an ownership-changing write.
@pytest.mark.parametrize("empty", [None, {}, {"owners": None}, {"owners": []}])
def test_owner_clear_requires_positive_creator_before_sending(empty):
    from otm.providers.onboarding_console_oci import OWNER_GROUP

    c = console_case(ownerless=True)
    group = c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    value = c.objects[("Groups", group.resource_id)]
    value[OWNER_GROUP] = empty
    gate, capture = Mock(), Mock()
    with pytest.raises(ValueError):
        c.console.create(
            "group_ownership", {"group": group}, before_write=gate, capture_receipt=capture
        )
    gate.assert_not_called()
    capture.assert_not_called()
    assert not any(method == "PATCH" for _, method, _ in c.calls)


# An exact creator becoming visible resumes preflight reads without allocating another mutation.
def test_owner_preflight_waits_for_exact_creator_visibility():
    from otm.providers.onboarding_console_oci import OWNER_GROUP
    from otm.providers.read_backoff_oci import DispatchReadGate

    c = console_case(ownerless=True)
    group = c.console.create("group", {}, before_write=Mock(), capture_receipt=Mock())
    value = c.objects[("Groups", group.resource_id)]
    value.pop(OWNER_GROUP)
    count = [0]

    # The next guarded read sees only the originally selected temporary creator, never a substitute.
    def guard():
        count[0] += 1
        if count[0] == 2:
            value[OWNER_GROUP] = {"owners": [{"value": "a" * 32, "type": "User"}]}

    send = Mock()
    capture = Mock()
    assert c.console.create(
        "group_ownership",
        {"group": group},
        before_write=DispatchReadGate(send, guard),
        capture_receipt=capture,
    )
    send.assert_called_once()
    capture.assert_called_once()
    assert count[0] == 2 and sum(method == "PATCH" for _, method, _ in c.calls) == 1
