"""Child baseline writes retain actual resource IDs and independently verify every desired field."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import oci
import pytest
from test_baseline_authoring import content, row
from test_baseline_publication import published_row

from otm.configuration.service import draft_view
from otm.operations.contracts import ActorIdentity, canonical_hash
from otm.providers.onboarding_baseline_oci import (
    BaselineObjectBinding,
    ChildBaselineBlocked,
    ChildBaselineScope,
    ChildBaselineWriter,
)


# Use a published synthetic recipe and SDK-shaped responses; no clients can reach OCI.
def baseline_case(*, tag_value="Test"):
    scope = ChildBaselineScope(
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        environment="development",
        billing_currency="USD",
    )
    actor = ActorIdentity(issuer="synthetic", subject="operator", display_name="Operator")
    baseline = draft_view(
        published_row(
            row(content(tag_defaults=[{"key": "Environment", "value": tag_value}])),
            SimpleNamespace(actor=actor),
            publication_mode="oci",
        )
    )
    identity, quotas, budgets, verify = Mock(), Mock(), Mock(), Mock()
    writer = ChildBaselineWriter(
        scope, baseline, identity, quotas, budgets, verify, transport_guard=Mock()
    )
    objects = {}
    getters = {
        "policy": identity.get_policy,
        "quota": quotas.get_quota,
        "budget": budgets.get_budget,
        "namespace": identity.get_tag_namespace,
        "tag:Environment": identity.base_client.call_api,
        "default:Environment": identity.get_tag_default,
    }
    creators = {
        "policy": identity.create_policy,
        "quota": quotas.create_quota,
        "budget": budgets.create_budget,
        "namespace": identity.create_tag_namespace,
        "tag:Environment": identity.create_tag,
        "default:Environment": identity.create_tag_default,
    }
    for key in writer.keys():
        kind = {
            "namespace": "tagnamespace",
            "tag:Environment": "tagdefinition",
            "default:Environment": "tagdefault",
        }.get(key, key)
        identifier = "ocid1." + kind + ".oc1..synthetic"
        parent = (
            objects["namespace"].data.id
            if key.startswith("tag:")
            else objects["tag:Environment"].data.id
            if key.startswith("default:")
            else None
        )
        data = SimpleNamespace(
            is_retired=False,
            id=identifier,
            compartment_id=scope.tenancy_ocid,
            lifecycle_state="ACTIVE",
            freeform_tags={"otm-binding": writer.marker(key)},
            tag_namespace_id=parent,
            tag_definition_id=parent,
            **writer.desired(key),
        )
        response = SimpleNamespace(data=data, headers={"etag": "actual-revision"})
        objects[key] = response
        getters[key].return_value = response
        creators[key].return_value = SimpleNamespace(data=SimpleNamespace(id=identifier))
    return SimpleNamespace(
        scope=scope,
        writer=writer,
        identity=identity,
        quotas=quotas,
        budgets=budgets,
        verify=verify,
        objects=objects,
        getters=getters,
        creators=creators,
    )


# A durable binding uses the actual immutable resource ID and a canonical desired-content hash.
def binding(c, key):
    return BaselineObjectBinding(
        tenancy_ocid=c.scope.tenancy_ocid,
        baseline_id=c.writer.baseline.id,
        logical_key=key,
        object_ocid=c.objects[key].data.id,
        parent_ocid=(
            c.objects[key].data.tag_definition_id
            if key.startswith("default:")
            else c.objects[key].data.tag_namespace_id
            if key.startswith("tag:")
            else None
        ),
        payload_hash=canonical_hash(c.writer.desired(key)),
        revision="old",
    )


# Stale policy metadata is fetched again without rerunning already verified baseline objects.
def test_read_many_refreshes_semantic_cache_and_keeps_one_scope_pass():
    from copy import deepcopy

    from otm.providers.verification_reads_oci import VerificationReadClient

    c = baseline_case()
    stale = deepcopy(c.objects["policy"])
    stale.data.lifecycle_state = "CREATING"
    c.identity.get_policy.side_effect = [stale, c.objects["policy"]]
    c.writer.identity = VerificationReadClient(c.identity)
    actual = c.writer.read_many((binding(c, "quota"), binding(c, "policy")), read_guard=Mock())
    assert len(actual) == 2
    assert c.quotas.get_quota.call_count == 1
    assert c.identity.get_policy.call_count == 2
    c.verify.assert_called_once()


# Every resource kind uses its released SDK payload and a separate deterministic request token.
@pytest.mark.parametrize(
    "key", ["policy", "quota", "budget", "namespace", "tag:Environment", "default:Environment"]
)
def test_create_readback_and_exact_scope(key):
    c = baseline_case()
    parent_key = (
        "namespace"
        if key.startswith("tag:")
        else "tag:Environment"
        if key.startswith("default:")
        else None
    )
    gate = Mock()
    actual = c.writer.create(
        key, UUID(int=1), parent=binding(c, parent_key) if parent_key else None, before_send=gate
    )
    assert actual == binding(c, key).model_copy(update={"revision": "actual-revision"})
    gate.assert_called_once()
    call = c.creators[key].call_args
    details = call.args[-1]
    assert call.kwargs["opc_retry_token"]
    assert call.kwargs["retry_strategy"].__class__.__name__ == "NoneRetryStrategy"
    assert c.creators[key].call_count == 1
    if key == "tag:Environment":
        assert call.args[0] == c.objects["namespace"].data.id
        assert c.getters[key].call_args.kwargs["path_params"] == {
            "tagNamespaceId": c.objects["namespace"].data.id,
            "tagName": "Environment",
        }
    else:
        assert details.compartment_id == c.scope.tenancy_ocid
    if key == "budget":
        assert details.targets == [c.scope.tenancy_ocid] and details.amount == 200.0
    if key == "policy":
        assert details.statements == list(c.writer.baseline.content.policy_statements)
    c.identity.delete_policy.assert_not_called()
    c.identity.update_policy.assert_not_called()
    c.identity.create_user.assert_not_called()


# Wrong identity, ownership, state, hierarchy or any desired content cannot be called verified.
@pytest.mark.parametrize(
    "key,field,value",
    [
        ("policy", "id", "other"),
        ("quota", "compartment_id", "parent"),
        ("budget", "lifecycle_state", "CREATING"),
        ("namespace", "freeform_tags", {}),
        ("tag:Environment", "tag_namespace_id", "other"),
        ("default:Environment", "tag_definition_id", "other"),
        ("policy", "statements", ["unexpected permission"]),
        ("budget", "amount", 999),
        ("namespace", "is_retired", True),
        ("tag:Environment", "is_retired", True),
        ("tag:Environment", "is_cost_tracking", True),
        ("default:Environment", "value", "drifted"),
    ],
)
def test_readback_rejects_unrelated_or_drifted_objects(key, field, value):
    c = baseline_case()
    expected = binding(c, key)
    setattr(c.objects[key].data, field, value)
    with pytest.raises(ChildBaselineBlocked, match="BASELINE_OBJECT_UNVERIFIED"):
        c.writer.read(expected)
    assert not any(call.called for call in c.creators.values())


# Caller-supplied bindings cannot redirect baseline reads to another child or publication.
@pytest.mark.parametrize(
    "change",
    [
        {"tenancy_ocid": "ocid1.tenancy.oc1..other"},
        {"baseline_id": UUID(int=45)},
        {"payload_hash": "wrong"},
        {"logical_key": "unknown"},
    ],
)
def test_binding_and_revision_are_verified(change):
    c = baseline_case()
    with pytest.raises(ChildBaselineBlocked):
        c.writer.read(binding(c, "policy").model_copy(update=change))
    c = baseline_case()
    c.objects["policy"].headers = {}
    with pytest.raises(ChildBaselineBlocked):
        c.writer.read(binding(c, "policy"))


# Dependency and authority failures occur before a single external mutation is sent.
@pytest.mark.parametrize(
    "case", ["scope", "authority", "operation", "parent", "currency", "unknown"]
)
def test_preflight_failure_sends_nothing(case):
    c = baseline_case()
    gate = Mock()
    key, op, parent = "policy", UUID(int=1), None
    if case == "scope":
        c.verify.side_effect = RuntimeError("synthetic private provider detail")
    elif case == "authority":
        gate.side_effect = RuntimeError("revoked")
    elif case == "operation":
        op = "not-a-uuid"
    elif case == "parent":
        key, parent = "tag:Environment", binding(c, "policy")
    elif case == "currency":
        key = "budget"
        c.writer.scope = c.scope.model_copy(update={"billing_currency": "EUR"})
    else:
        key = "unknown"
    with pytest.raises(ChildBaselineBlocked, match="BASELINE_PREFLIGHT_FAILED"):
        c.writer.create(key, op, parent=parent, before_send=gate)
    assert not any(call.called for call in c.creators.values())


# A sent timeout or unverifiable returned identity is uncertain and never triggers a second write.
@pytest.mark.parametrize("case", ["timeout", "readback", "missing_id"])
def test_sent_failure_is_uncertain_without_retry(case):
    c = baseline_case()
    if case == "timeout":
        c.creators["policy"].side_effect = TimeoutError("sensitive provider response")
    elif case == "readback":
        c.objects["policy"].data.freeform_tags = {}
    else:
        c.creators["policy"].return_value.data.id = None
    with pytest.raises(ChildBaselineBlocked, match="^BASELINE_WRITE_OUTCOME_UNKNOWN$"):
        c.writer.create("policy", UUID(int=1), before_send=Mock())
    assert c.creators["policy"].call_count == 1


# Parent-tenancy and malformed currency scopes are rejected before constructing a writer.
@pytest.mark.parametrize(
    "changes",
    [
        {"tenancy_ocid": "ocid1.tenancy.oc1..syntheticparent"},
        {"billing_currency": "US1"},
        {"billing_currency": "usd"},
        {"billing_currency": "USDD"},
    ],
)
def test_scope_is_explicit_and_child_only(changes):
    c = baseline_case()
    with pytest.raises(ValueError, match="QUALIFIED_CHILD_BASELINE_SCOPE_REQUIRED"):
        ChildBaselineScope.model_validate({**c.scope.model_dump(), **changes})


# Missing hierarchy, extra hierarchy and unsupported kinds never fall through to an SDK call.
def test_closed_object_and_parent_dispatch():
    c = baseline_case()
    with pytest.raises(ValueError):
        c.writer._get("unknown", "id")
    with pytest.raises(ValueError):
        c.writer._get("tag:Environment", "id")
    with pytest.raises(ValueError):
        c.writer.parent("policy", binding(c, "namespace"))
    with pytest.raises(ValueError):
        c.writer.desired("unknown")


# OCI's printable tag-key rules are checked before any baseline object can be created.
@pytest.mark.parametrize(
    "key", ["has space", "has.dot", "line\nkey", "café", "ociInternal", "orclInternal"]
)
def test_invalid_tag_key_blocks_entire_recipe(key):
    c = baseline_case()
    changed = draft_view(
        published_row(
            row(content(tag_defaults=[{"key": key, "value": "synthetic"}])),
            SimpleNamespace(
                actor=ActorIdentity(issuer="synthetic", subject="operator", display_name="Operator")
            ),
            publication_mode="oci",
        )
    )
    with pytest.raises(ValueError, match="OCI_TAG_KEY_NOT_SUPPORTED"):
        ChildBaselineWriter(c.scope, changed, c.identity, c.quotas, c.budgets, c.verify)


# Dynamic tag names are percent-encoded while the readback must still return the exact OCI ID.
def test_tag_lookup_uses_strict_path_encoding():
    c = baseline_case()
    c.writer.read(binding(c, "tag:Environment"))
    args = c.identity.base_client.call_api.call_args
    assert args.args == ("/tagNamespaces/{tagNamespaceId}/tags/{tagName}", "GET")
    assert args.kwargs["enable_strict_url_encoding"] is True
    assert args.kwargs["path_params"]["tagName"] == "Environment"
    c.identity.get_tag.assert_not_called()


# Exercise the released SDK/session so unsupported wrapper keywords and path expansion cannot hide.
def test_tag_lookup_real_sdk_encodes_one_component_without_wrapper_keyword(monkeypatch):
    import oci
    from test_oci_write_transport import real_client

    client, adapter = real_client(monkeypatch, "success")
    identity = oci.identity.IdentityClient(
        dict(client.base_client.config),
        signer=client.base_client.signer,
        service_endpoint="https://identity.example.test",
        retry_strategy=oci.retry.NoneRetryStrategy(),
        log_requests=False,
    )
    identity.base_client.session.mount("https://", adapter)
    c = baseline_case()
    c.writer.identity = identity
    namespace = "ocid1.tagnamespace.oc1..synthetic"
    with pytest.raises(ValueError, match="unknown kwargs"):
        identity.get_tag(namespace, "Environment", enable_strict_url_encoding=True)
    assert adapter.sent == []
    c.writer._get("tag:segment/with%?#", "unused", namespace)
    assert len(adapter.sent) == 1 and adapter.sent[0][0] == "GET"
    assert adapter.sent[0][1].endswith("/tags/segment%2Fwith%25%3F%23")


# Path fragments and another resource kind are invalid even in an otherwise retained binding.
@pytest.mark.parametrize(
    "value", ["../policies", "ocid1.policy.oc1..wrong", "ocid1.tag.oc1..x/../y"]
)
def test_tag_binding_rejects_arbitrary_path(value):
    c = baseline_case()
    with pytest.raises(ValueError, match="BASELINE_RESOURCE_KIND_CHANGED"):
        BaselineObjectBinding.model_validate(
            {**binding(c, "tag:Environment").model_dump(), "object_ocid": value}
        )


# A readback outage preserves the actual accepted OCID before surfacing an uncertain result.
def test_baseline_receipt_is_captured_before_independent_readback():
    c = baseline_case()
    receipts = []
    c.identity.get_policy.side_effect = RuntimeError("synthetic transient read failure")
    c.writer.create("policy", UUID(int=4), before_send=Mock(), capture_receipt=receipts.append)
    c.identity.get_policy.assert_not_called()
    with pytest.raises(ChildBaselineBlocked, match="BASELINE_OBJECT_UNVERIFIED"):
        c.writer.read(receipts[0])
    assert len(receipts) == 1 and receipts[0].object_ocid == c.objects["policy"].data.id
    c.identity.create_policy.assert_called_once()
    c.identity.get_policy.side_effect = None
    assert c.writer.read(receipts[0]).object_ocid == receipts[0].object_ocid
    c.identity.create_policy.assert_called_once()


# Failing to durably capture the accepted response never permits an untracked readback or resend.
def test_baseline_receipt_failure_stops_before_readback():
    c = baseline_case()
    with pytest.raises(ChildBaselineBlocked, match="BASELINE_WRITE_OUTCOME_UNKNOWN"):
        c.writer.create(
            "policy",
            UUID(int=4),
            before_send=Mock(),
            capture_receipt=Mock(side_effect=RuntimeError()),
        )
    c.identity.get_policy.assert_not_called()
    c.identity.create_policy.assert_called_once()


# SDK defaults and independent readback preserve approved templates rather than Atlas identities.
@pytest.mark.parametrize(
    "template", ["${iam.principal.name}", "${iam.principal.type}", "created ${oci.datetime}"]
)
def test_tag_default_sends_and_verifies_unexpanded_oracle_template(template):
    c = baseline_case(tag_value=template)
    c.writer.create(
        "default:Environment", UUID(int=1), parent=binding(c, "tag:Environment"), before_send=Mock()
    )
    assert c.identity.create_tag_default.call_args.args[0].value == template
    assert c.objects["default:Environment"].data.value == template
    assert c.identity.create_tag_default.call_count == 1


# Parent discovery runs once for a bounded pass; every exact object still receives its own GET.
@pytest.mark.parametrize("damage", [None, "scope", "content", "etag", "parent"])
def test_baseline_batch_shares_scope_but_retains_every_object_check(damage):
    c = baseline_case()
    keys = c.writer.keys()
    rows = [binding(c, key) for key in keys]
    if damage == "scope":
        rows[-1] = rows[-1].model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
    elif damage == "content":
        c.objects["budget"].data.amount = -1
    elif damage == "etag":
        c.objects["quota"].headers.clear()
    elif damage == "parent":
        c.verify.side_effect = ValueError("changed")
    if damage:
        with pytest.raises(ChildBaselineBlocked, match="BASELINE_OBJECT_UNVERIFIED"):
            c.writer.read_many(rows)
        assert c.verify.call_count == (0 if damage == "scope" else 1)
    else:
        result = c.writer.read_many(rows)
        assert tuple(row.logical_key for row in result) == keys
        c.verify.assert_called_once()
        for getter in c.getters.values():
            getter.assert_called_once()


# An independent read reports real drift without exposing remote payloads or repeating good GETs.
def test_assigned_observations_preserve_each_success(monkeypatch):
    import oci

    c = baseline_case()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    c.objects["policy"].data.statements = ["externally changed"]
    c.getters["quota"].side_effect = [
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
        c.objects["quota"],
    ]
    c.getters["budget"].side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    observations = c.writer.observe_assigned(
        [binding(c, key) for key in c.writer.keys()], read_guard=Mock()
    )
    assert observations == {
        "policy": False,
        "quota": True,
        "budget": None,
        "namespace": True,
        "tag:Environment": True,
        "default:Environment": True,
    }
    c.verify.assert_called_once()
    assert c.getters["quota"].call_count == 2
    for key in set(c.writer.keys()) - {"quota"}:
        c.getters[key].assert_called_once()
    assert all(not creator.called for creator in c.creators.values())


# Incomplete, substituted or unguarded receipts stop before any OCI request.
@pytest.mark.parametrize("damage", ["missing", "duplicate", "parent", "hash", "unguarded"])
def test_assigned_observations_reject_invalid_receipts(damage):
    c = baseline_case()
    bindings = [binding(c, key) for key in c.writer.keys()]
    guard = Mock()
    if damage == "missing":
        bindings.pop()
    elif damage == "duplicate":
        bindings.append(bindings[0])
    elif damage == "parent":
        bindings[-1] = bindings[-1].model_copy(
            update={"parent_ocid": "ocid1.tagdefinition.oc1..foreign"}
        )
    elif damage == "hash":
        bindings[-1] = bindings[-1].model_copy(update={"payload_hash": "0" * 64})
    else:
        guard = None
    with pytest.raises(ValueError):
        c.writer.observe_assigned(bindings, read_guard=guard)
    c.verify.assert_not_called()
    assert all(not getter.called for getter in c.getters.values())


# Revocation between list entries ends the pass; earlier data cannot be published as current.
def test_assigned_observations_stop_when_authority_changes():
    from otm.providers.onboarding_baseline_oci import BaselineReadAuthorityChanged

    c = baseline_case()
    guard = Mock(side_effect=[None, None, ValueError("revoked")])
    with pytest.raises(BaselineReadAuthorityChanged, match="BASELINE_READ_AUTHORITY_CHANGED"):
        c.writer.observe_assigned([binding(c, key) for key in c.writer.keys()], read_guard=guard)
    c.getters["policy"].assert_called_once()
    c.getters["quota"].assert_not_called()


# A foreign binding or failed TLS transport stops subsequent reads in the pass.
@pytest.mark.parametrize("fault", ["foreign", "tls"])
def test_oci_observation_stops_on_invalid_binding_or_tls(fault):
    from oci._vendor.requests.exceptions import SSLError

    c = baseline_case()
    bindings = [binding(c, key) for key in c.writer.keys()]
    if fault == "foreign":
        c.objects["quota"].data.id = "ocid1.quota.oc1..foreign"
    else:
        c.getters["quota"].side_effect = SSLError("synthetic")
    with pytest.raises((ValueError, SSLError)):
        c.writer.observe_assigned(bindings, read_guard=Mock())
    c.getters["policy"].assert_called_once()
    c.getters["quota"].assert_called_once()
    c.getters["budget"].assert_not_called()


# Assigned override values do not change the original receipts that identify each object.
def test_oci_observations_compare_effective_overrides_instead_of_setup_recipe():
    from otm.configuration.override_contracts import OverrideValues, effective_content

    c = baseline_case()
    pinned = [binding(c, key) for key in c.writer.keys()]
    overrides = OverrideValues(
        policy_override_statements=("Allow group Other to inspect users in tenancy",),
        quota_override_statements=("zero compute-core quotas in tenancy",),
        monthly_budget_override_amount=Decimal("762"),
    )
    effective = effective_content(c.writer.baseline, overrides)
    changed = {"policy", "quota", "budget"}
    against_baseline = c.writer.observe_assigned(pinned, read_guard=Mock(), effective=effective)
    assert {key for key, match in against_baseline.items() if not match} == changed
    for key in changed:
        for attribute, value in c.writer.desired(key, content=effective).items():
            setattr(c.objects[key].data, attribute, value)
    assert all(c.writer.observe_assigned(pinned, read_guard=Mock(), effective=effective).values())


# One exact ETag update is followed by separate readback; a possible send never gets replayed.
@pytest.mark.parametrize("category", ["policy", "quota", "budget"])
@pytest.mark.parametrize(
    "interruption",
    [
        None,
        "preflight_429",
        "update_429",
        "readback_429",
        "resume",
        "revoked",
        "drift",
        "already_matching",
    ],
)
def test_native_override_uses_single_conditional_update(monkeypatch, category, interruption):
    from copy import deepcopy

    from otm.configuration.override_contracts import OverrideValues, effective_content

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    c = baseline_case()
    pinned = binding(c, category)
    old = c.writer.baseline.content
    new = effective_content(
        c.writer.baseline,
        OverrideValues(
            policy_override_statements=("Allow group Test to inspect instances in tenancy",),
            quota_override_statements=("zero compute-core quotas in tenancy",),
            monthly_budget_override_amount=Decimal("762"),
        ),
    )
    send = {
        "policy": c.identity.update_policy,
        "quota": c.quotas.update_quota,
        "budget": c.budgets.update_budget,
    }[category]
    expected = c.writer.desired(category, content=new)
    original = deepcopy(c.objects[category])
    throttle = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")
    guard, before = Mock(), Mock()

    # Simulate independent readback even when OCI's mutation response was lost.
    def update_object(identifier, details, *, if_match, retry_strategy):
        assert identifier == pinned.object_ocid and if_match == "actual-revision"
        assert isinstance(retry_strategy, oci.retry.NoneRetryStrategy)
        field = "amount" if category == "budget" else "statements"
        assert getattr(details, field) == expected[field]
        assert getattr(details, "freeform_tags", None) is None
        assert before.called and guard.call_count >= 2
        if interruption != "update_429":
            setattr(c.objects[category].data, field, expected[field])
        if interruption == "update_429":
            raise throttle

    send.side_effect = update_object
    if interruption in {"resume", "already_matching"}:
        for key, value in expected.items():
            setattr(c.objects[category].data, key, value)
    elif interruption == "preflight_429":
        c.getters[category].side_effect = [throttle, original, c.objects[category]]
    elif interruption == "readback_429":
        c.getters[category].side_effect = [original, throttle, c.objects[category]]
    elif interruption == "drift":
        field = "amount" if category == "budget" else "statements"
        setattr(c.objects[category].data, field, 42 if category == "budget" else ["foreign"])
    elif interruption == "revoked":
        guard.side_effect = [None, ValueError("revoked")]
    args = dict(guard=guard, checkpoint=interruption == "resume", before_send=before)
    errors = {
        "drift": "OVERRIDE_OBJECT_CHANGED",
        "revoked": "revoked",
        "update_429": "BASELINE_OBJECT_NOT_READY",
    }
    if interruption in errors:
        with pytest.raises(ValueError, match=errors[interruption]):
            c.writer.apply_override(pinned, old, new, **args)
    else:
        c.writer.apply_override(pinned, old, new, **args)
    wanted = interruption not in {"resume", "revoked", "drift", "already_matching"}
    assert send.call_count == int(wanted)
    assert before.call_count == int(wanted or interruption == "revoked")
    assert c.getters[category].call_count == {
        "preflight_429": 3,
        "readback_429": 3,
        "resume": 1,
        "already_matching": 1,
        "drift": 1,
        "revoked": 1,
        "update_429": 5,
    }.get(interruption, 2)
    assert all(not getter.called for key, getter in c.getters.items() if key != category)


# Definitive post-dispatch rejection or TLS errors hold without reading or repeating the write.
@pytest.mark.parametrize(
    "reason", ["tls", "denied", "denied-with-timeout", "denied-with-429", "etag"]
)
def test_override_stops_on_definitive_mutation_failure(reason):
    from oci._vendor.requests.exceptions import SSLError

    from otm.configuration.override_contracts import OverrideValues, effective_content

    c = baseline_case()
    old = c.writer.baseline.content
    new = effective_content(
        c.writer.baseline, OverrideValues(monthly_budget_override_amount=Decimal("762"))
    )

    # The pinned SDK wraps TLS errors, retaining their causal exception.
    def reject(*args, **kwargs):
        if reason == "tls":
            raise oci.exceptions.RequestException("synthetic") from SSLError("synthetic TLS")
        if reason == "denied-with-timeout":
            raise oci.exceptions.ServiceError(403, "Rejected", {}, "synthetic") from TimeoutError
        if reason == "denied-with-429":
            prior = oci.exceptions.ServiceError(429, "Throttled", {}, "synthetic")
            raise oci.exceptions.ServiceError(403, "Rejected", {}, "synthetic") from prior
        raise oci.exceptions.ServiceError(
            403 if reason == "denied" else 412,
            "Rejected",
            {},
            "synthetic",
        )

    c.budgets.update_budget.side_effect = reject
    before = Mock()
    with pytest.raises((oci.exceptions.RequestException, oci.exceptions.ServiceError)):
        c.writer.apply_override(
            binding(c, "budget"),
            old,
            new,
            guard=Mock(),
            checkpoint=None,
            before_send=before,
        )
    before.assert_called_once()
    c.budgets.update_budget.assert_called_once()
    c.budgets.get_budget.assert_called_once()


# A late successful GET cannot verify the write after authority expired during the read.
def test_override_rechecks_authority_after_readback():
    from otm.configuration.override_contracts import OverrideValues, effective_content

    c = baseline_case()
    c.objects["budget"].data.amount = 762
    desired = effective_content(
        c.writer.baseline, OverrideValues(monthly_budget_override_amount=Decimal("762"))
    )
    guard = Mock(side_effect=[None, ValueError("deadline elapsed")])
    with pytest.raises(ValueError, match="deadline elapsed"):
        c.writer.apply_override(
            binding(c, "budget"),
            c.writer.baseline.content,
            desired,
            guard=guard,
            checkpoint=True,
            before_send=Mock(),
        )
    c.budgets.get_budget.assert_called_once()
    c.budgets.update_budget.assert_not_called()


# An explicit validation response is distinguished from uncertainty only around the one PUT.
def test_override_classifies_direct_400_without_postread():
    from otm.configuration.override_contracts import OverrideValues, effective_content
    from otm.providers.onboarding_baseline_oci import OverrideUpdateRejected

    c = baseline_case()
    old = c.writer.baseline.content
    new = effective_content(
        c.writer.baseline, OverrideValues(monthly_budget_override_amount=Decimal("762"))
    )
    c.budgets.update_budget.side_effect = oci.exceptions.ServiceError(
        400, "InvalidParameter", {}, "synthetic"
    )
    claim = Mock()
    with pytest.raises(OverrideUpdateRejected):
        c.writer.apply_override(
            binding(c, "budget"), old, new, guard=Mock(), checkpoint=None, before_send=claim
        )
    claim.assert_called_once()
    c.budgets.update_budget.assert_called_once()
    c.budgets.get_budget.assert_called_once()


# A reviewed repair can update only the same owned editable observation with the same ETag.
@pytest.mark.parametrize("change", [None, "etag", "payload", "target_type", "http412"])
def test_native_repair_fences_reviewed_amount_and_keeps_unselected_reads_out(change):
    from otm.providers.onboarding_baseline_oci import OverrideUpdateRejected

    c = baseline_case()
    budget = c.objects["budget"]
    desired = c.writer.baseline.content
    budget.data.amount = 762
    reviewed = c.writer.observe_assigned(
        [binding(c, key) for key in c.writer.keys()],
        read_guard=Mock(),
        evidence=True,
    )["budget"]["repair_fingerprint"]
    for getter in c.getters.values():
        getter.reset_mock()
    if change == "etag":
        budget.headers["etag"] = "changed"
    elif change == "payload":
        budget.data.amount = 763
    elif change == "target_type":
        budget.data.target_type = "TAG"

    # Simulate OCI visibility through the independent GET after an accepted update.
    def send(identifier, details, *, if_match, retry_strategy):
        assert identifier == budget.data.id and if_match == "actual-revision"
        assert isinstance(retry_strategy, oci.retry.NoneRetryStrategy)
        if change == "http412":
            raise oci.exceptions.ServiceError(412, "ConcurrentUpdate", {}, "synthetic")
        budget.data.amount = details.amount

    c.budgets.update_budget.side_effect = send
    args = dict(guard=Mock(), checkpoint=None, before_send=Mock(), repair_fingerprint=reviewed)
    if change in {"etag", "payload", "target_type"}:
        with pytest.raises(ValueError, match="OCI_REPAIR_OBSERVATION_CHANGED"):
            c.writer.apply_override(binding(c, "budget"), desired, desired, **args)
    elif change == "http412":
        with pytest.raises(OverrideUpdateRejected, match="412"):
            c.writer.apply_override(binding(c, "budget"), desired, desired, **args)
    else:
        outcome = c.writer.apply_override(binding(c, "budget"), desired, desired, **args)
        assert outcome["matching"] and budget.data.amount == float(desired.monthly_budget_amount)
    assert c.getters["budget"].call_count == (2 if change is None else 1)
    assert c.budgets.update_budget.call_count == int(change in {None, "http412"})
    assert all(not entry.called for key, entry in c.getters.items() if key != "budget")


# A masked GET 404 becomes Missing only after a complete, authorized inventory proves absence.
@pytest.mark.parametrize(
    "case", ["empty", "renamed", "same_name", "denied", "truncated", "throttled"]
)
def test_oci_missing_policy_requires_positive_inventory(monkeypatch, case):
    import oci

    from otm.configuration.observations import oci_configuration_results

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    c = baseline_case()
    policies = c.identity.list_policies
    old = c.objects["policy"].data
    policies.return_value = SimpleNamespace(data=[], headers={})
    if case == "renamed":
        old.name = "renamed"
        policies.return_value.data = [old]
    if case == "same_name":
        old.id = "ocid1.policy.oc1..somebodyelsespolicy"
        policies.return_value.data = [old]
    if case == "denied":
        policies.side_effect = oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
    if case == "truncated":
        policies.side_effect = [
            SimpleNamespace(data=[], headers={"opc-next-page": str(page)}) for page in range(10)
        ]
    if case == "throttled":
        policies.side_effect = [
            SimpleNamespace(data=[], headers={"opc-next-page": "second"}),
            oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
            SimpleNamespace(data=[], headers={}),
        ]
    c.getters["policy"].side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    original = binding(c, "policy").model_copy(
        update={"object_ocid": "ocid1.policy.oc1..synthetic"}
    )
    inventory = tuple(original if key == "policy" else binding(c, key) for key in c.writer.keys())
    observed = c.writer.observe_assigned(inventory, read_guard=Mock(), evidence=True)
    results, state = oci_configuration_results(inventory, observed)
    policy = next(item for item in results if item.category == "policy")
    assert state == ("drifted" if case in {"empty", "throttled"} else "unavailable")
    assert (
        policy.state
        == {
            "empty": "missing",
            "throttled": "missing",
            "renamed": "unavailable",
            "same_name": "conflict",
            "denied": "unavailable",
            "truncated": "unavailable",
        }[case]
    )
    assert bool(policy.repair_missing) == (state == "drifted")
    c.getters["policy"].assert_called_once()
    if case == "throttled":
        assert [call.kwargs.get("page") for call in policies.call_args_list] == [
            None,
            "second",
            "second",
        ]
    assert all(not create.called for create in c.creators.values())


# The same onboarding payload restores effective values, and receipt replay performs reads only.
@pytest.mark.parametrize(
    "key", ["policy", "quota", "budget", "tag:Environment", "default:Environment"]
)
def test_oci_recreate_uses_onboarding_shape_and_never_replays_create(key):
    import oci

    c = baseline_case()
    parent = (
        binding(c, "namespace")
        if key.startswith("tag:")
        else binding(c, "tag:Environment")
        if key.startswith("default:")
        else None
    )
    listers = {
        "policy": c.identity.list_policies,
        "quota": c.quotas.list_quotas,
        "budget": c.budgets.list_budgets,
        "tag:Environment": c.identity.list_tags,
        "default:Environment": c.identity.list_tag_defaults,
    }
    original = binding(c, key)
    operation = UUID(int=3)
    desired = c.writer.baseline.content.model_copy(update={"monthly_budget_amount": Decimal("800")})
    expectation = c.writer.desired(key, content=desired)
    observed = c.writer.missing_object(original, desired)
    replacement_id = original.object_ocid + "replacement"
    listers[key].return_value = SimpleNamespace(data=[], headers={})
    if key.startswith("tag:"):
        listers[key].return_value.data = [
            oci.identity.models.TagSummary(
                compartment_id=c.scope.tenancy_ocid,
                id="ocid1.tagdefinition.oc1..sibling",
                name="Sibling",
            )
        ]
    getter = c.getters[key]
    getter.side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )

    # The fake OCI create independently changes the next GET and returns a newly scoped OCID.
    def create(*args, **kwargs):
        details = args[-1]
        assert all(getattr(details, field) == value for field, value in expectation.items())
        assert isinstance(kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
        value = c.objects[key].data
        value.id = replacement_id
        for field, desired_value in expectation.items():
            setattr(value, field, desired_value)
        if not key.startswith("default:"):
            value.freeform_tags = details.freeform_tags
        getter.side_effect = None
        if key == "budget":
            listers[key].return_value.data = [value]
        return SimpleNamespace(data=SimpleNamespace(id=replacement_id))

    c.creators[key].side_effect = create
    guard, send, ack = Mock(), Mock(), Mock()
    replaced, check = c.writer.recreate_object(
        original,
        desired,
        operation,
        observed["repair_fingerprint"],
        guard,
        send,
        ack,
        receipt=None,
        parent=parent,
    )
    assert replaced.object_ocid == replacement_id and check["matching"] is True
    assert replaced.payload_hash == original.payload_hash
    send.assert_called_once()
    ack.assert_called_once_with(replacement_id)
    c.creators[key].assert_called_once()
    assert listers[key].call_count == (2 if key == "budget" else 1)
    assert getter.call_count == 2
    assert c.writer.recreate_object(
        original,
        desired,
        operation,
        observed["repair_fingerprint"],
        guard,
        send,
        ack,
        receipt={"candidate": replacement_id},
        parent=parent,
    ) == (replaced, check)
    assert getter.call_count == 3
    c.creators[key].assert_called_once()
    assert listers[key].call_count == (3 if key == "budget" else 1)


# Only an operation-marked policy can reconcile when the create response was lost.
@pytest.mark.parametrize("marked", [False, True])
def test_oci_policy_reconciliation_distinguishes_competing_object(marked):
    from uuid import uuid5

    c = baseline_case()
    original = binding(c, "policy")
    operation = UUID(int=4)
    content = c.writer.baseline.content
    value = c.objects["policy"].data
    candidate = original.object_ocid + "new"
    value.id = candidate
    if marked:
        value.freeform_tags["otm-repair"] = str(uuid5(operation, "replace:policy"))
    c.identity.list_policies.return_value = SimpleNamespace(data=[value], headers={})
    fingerprint = c.writer.missing_object(original, content)["repair_fingerprint"]
    send, ack = Mock(), Mock()
    if marked:
        binding_seen, observed = c.writer.recreate_object(
            original, content, operation, fingerprint, Mock(), send, ack, receipt={"state": "sent"}
        )
        assert binding_seen.object_ocid == candidate and observed["matching"]
        ack.assert_called_once_with(candidate)
    else:
        with pytest.raises(ValueError, match="CONFIGURATION_UNVERIFIED"):
            c.writer.recreate_object(
                original,
                content,
                operation,
                fingerprint,
                Mock(),
                send,
                ack,
                receipt={"state": "sent"},
            )
        c.getters["policy"].assert_not_called()
        ack.assert_not_called()
    send.assert_not_called()
    c.creators["policy"].assert_not_called()


# Nonunique budget names need slot verification even after exact-ID readback succeeds.
def test_oci_budget_replacement_rejects_concurrent_duplicate():
    from copy import deepcopy
    from uuid import uuid5

    c = baseline_case()
    before = binding(c, "budget")
    operation = UUID(int=4)
    content = c.writer.baseline.content
    value = c.objects["budget"].data
    value.id = before.object_ocid + "new"
    value.freeform_tags["otm-repair"] = str(uuid5(operation, "replace:budget"))
    competitor = deepcopy(value)
    competitor.id = before.object_ocid + "other"
    c.budgets.list_budgets.return_value = SimpleNamespace(data=[value, competitor], headers={})
    with pytest.raises(ValueError, match="BASELINE_INVENTORY_INVALID"):
        c.writer.recreate_object(
            before,
            content,
            operation,
            c.writer.missing_object(before, content)["repair_fingerprint"],
            Mock(),
            Mock(),
            Mock(),
            receipt={"state": "sent", "candidate": value.id},
        )
    c.getters["budget"].assert_called_once()
    c.creators["budget"].assert_not_called()


# Capture retired-definition evidence with or without a missing default.
@pytest.mark.parametrize(
    ("missing_default", "retired"), [(False, True), (True, True), (True, False)]
)
def test_oci_retired_tag_is_confirmed_drift(missing_default, retired):
    import oci

    from otm.configuration.observations import oci_configuration_results

    c = baseline_case()
    tag, default = "tag:Environment", "default:Environment"
    inventory = tuple(binding(c, key) for key in c.writer.keys())
    c.objects[tag].data.is_retired = retired
    c.objects[tag].data.lifecycle_state = "INACTIVE"
    if missing_default:
        c.getters[default].side_effect = oci.exceptions.ServiceError(
            404, "NotAuthorizedOrNotFound", {}, "synthetic"
        )
        c.identity.list_tag_defaults.return_value = SimpleNamespace(data=[], headers={})
    results, state = oci_configuration_results(
        inventory, c.writer.observe_assigned(inventory, read_guard=Mock(), evidence=True)
    )
    tags = next(result for result in results if result.category == "tags")
    if retired:
        assert state == "drifted" and tags.state == "different"
        assert tags.repair_missing[tag].reactivate
        assert set(tags.repair_missing) == ({tag, default} if missing_default else {tag})
    else:
        assert state == "unavailable" and not tags.repair_missing
    c.identity.list_tags.assert_not_called()
    c.identity.update_tag.assert_not_called()


# Reactivation verifies an exact owned ETag and retries only the independent readback.
@pytest.mark.parametrize(
    "case", ["fresh", "propagation", "stale", "sent", "rejected", "foreign", "revoked"]
)
def test_oci_tag_reactivation_is_conditional_and_durable(monkeypatch, case):
    from copy import deepcopy

    import oci

    from otm.providers.onboarding_baseline_oci import OverrideUpdateRejected

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    c = baseline_case()
    key = "tag:Environment"
    original = binding(c, key)
    response = c.objects[key]
    response.data.is_retired = True
    response.data.lifecycle_state = "INACTIVE"
    fingerprint = c.writer._retired_tag_observation(original, response, c.writer.desired(key))[
        "repair_fingerprint"
    ]
    before_send, guard = Mock(), Mock()
    if case == "stale":
        response.headers["etag"] = "changed"
    if case == "sent":
        response.data.is_retired = False
        response.data.lifecycle_state = "ACTIVE"
    if case == "foreign":
        response.data.freeform_tags = {}
    if case == "revoked":
        guard.side_effect = [None, None, None, ValueError("TAG_AUTHORITY_CHANGED")]

    # OCI flips the existing tag instead of allocating a replacement ID.
    def apply(namespace, name, details, **options):
        assert (namespace, name) == (original.parent_ocid, "Environment")
        assert details.is_retired is False and options["if_match"] == "actual-revision"
        assert isinstance(options["retry_strategy"], oci.retry.NoneRetryStrategy)
        if case == "rejected":
            raise oci.exceptions.ServiceError(412, "PreconditionFailed", {}, "synthetic")
        stale = deepcopy(response)
        response.data.is_retired = False
        response.data.lifecycle_state = "ACTIVE"
        if case == "propagation":
            c.getters[key].side_effect = [stale, response]

    c.identity.update_tag.side_effect = apply
    if case in {"stale", "rejected", "foreign", "revoked"}:
        error, code = {
            "stale": (ValueError, "OCI_REPAIR_OBSERVATION_CHANGED"),
            "foreign": (ValueError, "BASELINE_OWNERSHIP_UNVERIFIED"),
            "rejected": (OverrideUpdateRejected, "412"),
            "revoked": (ValueError, "TAG_AUTHORITY_CHANGED"),
        }[case]
        with pytest.raises(error, match=code):
            c.writer.reactivate_tag(original, fingerprint, guard, before_send, receipt=None)
    else:
        assert c.writer.reactivate_tag(
            original,
            fingerprint,
            guard,
            before_send,
            receipt={"state": "sent"} if case == "sent" else None,
        ) == (original, {"matching": True})
    assert c.identity.update_tag.call_count == int(
        case in {"fresh", "propagation", "rejected", "revoked"}
    )
    assert before_send.call_count == c.identity.update_tag.call_count
    assert c.getters[key].call_count == {"fresh": 2, "propagation": 3, "revoked": 2}.get(case, 1)
    c.identity.create_tag.assert_not_called()


# Authorized inventory identifies an orphan only after the original definition is gone.
@pytest.mark.parametrize("case", ["orphaned", "absent", "deleting", "foreign"])
def test_oci_deleted_tag_with_retained_default(case):
    import oci

    from otm.configuration.observations import oci_configuration_results

    c = baseline_case()
    tag, default = "tag:Environment", "default:Environment"
    inventory = tuple(binding(c, key) for key in c.writer.keys())
    c.objects[tag].data.lifecycle_state = "DELETING" if case == "deleting" else "DELETED"
    c.objects[tag].data.is_retired = True
    c.identity.list_tags.return_value = SimpleNamespace(data=[], headers={})
    original = c.objects[default].data
    listed = oci.identity.models.TagDefault(
        id=original.id,
        compartment_id=c.scope.tenancy_ocid,
        tag_definition_id=(
            "ocid1.tagdefinition.oc1..different"
            if case == "foreign"
            else original.tag_definition_id
        ),
    )
    c.identity.list_tag_defaults.return_value = SimpleNamespace(
        data=[] if case == "absent" else [listed], headers={}
    )
    c.getters[default].side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    # The receipt rows may arrive in any database order; check tags before dependent defaults.
    observed = c.writer.observe_assigned(
        tuple(reversed(inventory)), read_guard=Mock(), evidence=True
    )
    results, state = oci_configuration_results(inventory, observed)
    tags = next(result for result in results if result.category == "tags")
    if case == "orphaned":
        assert state == "drifted" and tags.state == "different"
        assert tags.repair_missing[default].orphaned and not tags.repair_missing[tag].orphaned
        assert tags.repair_missing[default].binding_ocid == original.id
    elif case == "absent":
        assert tags.state == "missing" and not tags.repair_missing[default].orphaned
    else:
        assert state == "unavailable" and not tags.repair_missing
    assert c.getters[default].call_count == int(case == "deleting")
    c.identity.list_tag_defaults.assert_called_once()
    c.identity.delete_tag_default.assert_not_called()


# Creating a default on a new parent leaves the old slot alone and fences destination conflicts.
@pytest.mark.parametrize(
    "case", ["retained", "vanished", "occupied", "moved", "same_parent", "sent"]
)
def test_oci_orphan_default_uses_only_new_parent(case):
    import oci

    c = baseline_case()
    key = "default:Environment"
    previous = binding(c, key)
    parent = binding(c, "tag:Environment")
    if case != "same_parent":
        parent = parent.model_copy(update={"object_ocid": parent.object_ocid + "new"})
    expected = c.writer.baseline.content
    fingerprint = c.writer._orphan_default_observation(previous, expected)["repair_fingerprint"]
    new_id = previous.object_ocid + "replacement"
    listed = oci.identity.models.TagDefault(
        id=previous.object_ocid,
        compartment_id=c.scope.tenancy_ocid,
        tag_definition_id=parent.object_ocid if case == "moved" else previous.parent_ocid,
    )
    response = c.objects[key]
    c.identity.list_tag_defaults.return_value = SimpleNamespace(
        data=[] if case == "vanished" else [listed], headers={}
    )
    if case == "occupied":
        c.identity.list_tag_defaults.return_value.data.append(
            oci.identity.models.TagDefault(
                id="ocid1.tagdefault.oc1..competing",
                compartment_id=c.scope.tenancy_ocid,
                tag_definition_id=parent.object_ocid,
            )
        )

    # Acknowledgement and readback refer only to the default on the new verified definition.
    def create(details, **options):
        assert details.tag_definition_id == parent.object_ocid
        response.data.id = new_id
        response.data.tag_definition_id = parent.object_ocid
        return response

    c.creators[key].side_effect = create
    send, acknowledge = Mock(), Mock()
    if case == "sent":
        response.data.id = new_id
        response.data.tag_definition_id = parent.object_ocid
    receipt = {"candidate": new_id} if case == "sent" else None
    if case in {"occupied", "moved", "same_parent"}:
        with pytest.raises(ValueError, match="OCI_REPAIR_OBSERVATION_CHANGED"):
            c.writer.recreate_object(
                previous,
                expected,
                UUID(int=1),
                fingerprint,
                Mock(),
                send,
                acknowledge,
                receipt=receipt,
                parent=parent,
                orphaned=True,
            )
    else:
        replacement, result = c.writer.recreate_object(
            previous,
            expected,
            UUID(int=1),
            fingerprint,
            Mock(),
            send,
            acknowledge,
            receipt=receipt,
            parent=parent,
            orphaned=True,
        )
        assert replacement.parent_ocid == parent.object_ocid and result["matching"]
        assert c.getters[key].call_args.args[0] == new_id
    assert c.creators[key].call_count == send.call_count == int(case in {"retained", "vanished"})
    assert c.getters[key].call_count == int(case in {"retained", "vanished", "sent"})
    c.identity.delete_tag_default.assert_not_called()


# Namespace reactivation respects the exact binding and leaves child reactions to their own steps.
@pytest.mark.parametrize("case", ["fresh", "sent", "foreign", "stale", "inactive"])
def test_oci_reactivate_managed_namespace(case):
    import oci

    from otm.configuration.observations import oci_configuration_results

    c = baseline_case()
    original = binding(c, "namespace")
    inventory = tuple(binding(c, key) for key in c.writer.keys())
    namespace = c.objects["namespace"]
    namespace.data.is_retired = case != "inactive"
    namespace.data.lifecycle_state = "INACTIVE"
    if case == "foreign":
        namespace.data.freeform_tags = {}
        with pytest.raises(ValueError, match="BASELINE_OWNERSHIP_UNVERIFIED"):
            c.writer.observe_assigned(inventory, evidence=True, read_guard=Mock())
        c.identity.update_tag_namespace.assert_not_called()
        return
    results, state = oci_configuration_results(
        inventory, c.writer.observe_assigned(inventory, evidence=True, read_guard=Mock())
    )
    tags = next(result for result in results if result.category == "tags")
    if case == "inactive":
        assert state == "unavailable" and not tags.repair_missing
        c.identity.update_tag_namespace.assert_not_called()
        return
    assert state == "drifted"
    reviewed = tags.repair_missing["namespace"]
    assert reviewed.reactivate and reviewed.binding_ocid == original.object_ocid
    if case == "stale":
        namespace.headers["etag"] = "changed"
    if case == "sent":
        namespace.data.is_retired = False
        namespace.data.lifecycle_state = "ACTIVE"

    # OCI's namespace update changes only retirement and accepts no conditional request header.
    def update_namespace(identifier, details, **kwargs):
        assert identifier == original.object_ocid and details.is_retired is False
        assert "if_match" not in kwargs
        assert isinstance(kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
        namespace.data.is_retired = False
        namespace.data.lifecycle_state = "ACTIVE"

    c.identity.update_tag_namespace.side_effect = update_namespace
    before_send = Mock()
    if case == "stale":
        with pytest.raises(ValueError, match="OCI_REPAIR_OBSERVATION_CHANGED"):
            c.writer.reactivate_tag(
                original, reviewed.fingerprint, Mock(), before_send, receipt=None
            )
    else:
        assert c.writer.reactivate_tag(
            original,
            reviewed.fingerprint,
            Mock(),
            before_send,
            receipt={"state": "sent"} if case == "sent" else None,
        ) == (original, {"matching": True})
    assert (
        before_send.call_count == c.identity.update_tag_namespace.call_count == int(case == "fresh")
    )
    c.identity.update_tag.assert_not_called()
    c.identity.create_tag_default.assert_not_called()


# Child tag absence follows only a qualified namespace inventory; defaults are checked separately.
@pytest.mark.parametrize("case", ["deleted", "no_default", "deleting", "same_name", "denied"])
def test_oci_deleted_namespace_observation(case):
    import oci

    from otm.configuration.observations import oci_configuration_results

    c = baseline_case()
    tag, default = "tag:Environment", "default:Environment"
    inventory = tuple(binding(c, key) for key in c.writer.keys())
    namespace_list = c.identity.list_tag_namespaces
    namespace_list.return_value = SimpleNamespace(data=[], headers={})
    c.getters["namespace"].side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    if case in {"deleting", "same_name"}:
        namespace = c.objects["namespace"].data
        if case == "deleting":
            namespace.lifecycle_state = "DELETING"
        else:
            namespace.id += "competing"
        namespace_list.return_value.data = [namespace]
    if case == "denied":
        namespace_list.side_effect = oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
    c.identity.list_tag_defaults.return_value = SimpleNamespace(
        data=[] if case == "no_default" else [c.objects[default].data], headers={}
    )
    observed = c.writer.observe_assigned(inventory, read_guard=Mock(), evidence=True)
    results, state = oci_configuration_results(inventory, observed)
    tags = next(category for category in results if category.category == "tags")
    if case in {"deleted", "no_default"}:
        assert state == "drifted"
        assert set(tags.repair_missing) == {"namespace", tag, default}
        assert tags.repair_missing[default].orphaned == (case == "deleted")
        c.identity.list_tag_defaults.assert_called_once()
    else:
        assert state == "unavailable" and not tags.repair_missing
        c.identity.list_tag_defaults.assert_not_called()
    namespace_list.assert_called_once()
    assert namespace_list.call_args.args[0] == c.scope.tenancy_ocid
    c.getters[tag].assert_not_called()
    c.getters[default].assert_not_called()
    c.identity.list_tags.assert_not_called()
    c.identity.create_tag_namespace.assert_not_called()


# A definition is recreated only in the verified replacement namespace's available slot.
def test_oci_recreate_tag_on_new_namespace():
    c = baseline_case()
    key = "tag:Environment"
    tag = binding(c, key)
    namespace = binding(c, "namespace")
    parent = namespace.model_copy(update={"object_ocid": namespace.object_ocid + "replacement"})
    new_tag_id = tag.object_ocid + "replacement"
    expected = c.writer.baseline.content
    observation = c.writer.missing_object(tag, expected)
    c.identity.list_tags.return_value = SimpleNamespace(data=[], headers={})

    # Create mutates the fake destination object, then an independent GET verifies the new parent.
    def create(identifier, details, **options):
        assert identifier == parent.object_ocid
        response = c.objects[key]
        response.data.id = new_tag_id
        response.data.tag_namespace_id = parent.object_ocid
        response.data.freeform_tags = details.freeform_tags
        return response

    c.creators[key].side_effect = create
    replacement, verified = c.writer.recreate_object(
        tag,
        expected,
        UUID(int=1),
        observation["repair_fingerprint"],
        Mock(),
        Mock(),
        Mock(),
        receipt=None,
        parent=parent,
    )
    assert verified["matching"] and replacement.parent_ocid == parent.object_ocid
    assert c.identity.list_tags.call_args.args[0] == parent.object_ocid
    assert c.getters[key].call_count == 1
    assert c.getters[key].call_args.kwargs["path_params"]["tagNamespaceId"] == parent.object_ocid
    c.creators[key].assert_called_once()


# A promoted recipe keeps the initial ownership marker on each retained OCI resource.
def test_oci_rollout_rebinds_recipe_without_replacing_ownership():
    c = baseline_case()
    old = c.writer.baseline
    current = old.model_copy(update={"id": UUID(int=99)})
    successor = ChildBaselineWriter(
        c.scope,
        current,
        None,
        None,
        None,
        None,
        ownership_baseline_id=old.id,
    )
    bindings = {key: binding(c, key) for key in c.writer.keys()}
    assigned = successor.assignment_bindings(bindings)
    assert successor.marker("namespace") == c.writer.marker("namespace")
    assert all(item.baseline_id == current.id for item in assigned.values())
    assert {key: item.object_ocid for key, item in assigned.items()} == {
        key: item.object_ocid for key, item in bindings.items()
    }
    invalid = bindings | {"policy": bindings["quota"]}
    with pytest.raises(ValueError, match="BASELINE_BINDING_CHANGED"):
        successor.assignment_bindings(invalid)
    with pytest.raises(ValueError, match="BASELINE_INVENTORY_INCOMPLETE"):
        successor.assignment_bindings({})


# New leaves require an empty exact slot, a durable single send, and independent readback.
@pytest.mark.parametrize(
    "case",
    [
        "tag",
        "default",
        "collision",
        "replay",
        "unknown",
        "recover_tag",
        "foreign_tag",
        "wrong_parent",
        "denied",
        "readback_drift",
        "readback_delayed",
    ],
)
def test_oci_rollout_add_verified_leaf(case, monkeypatch):
    from uuid import uuid5

    c = baseline_case()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    is_tag = case in {"tag", "recover_tag", "foreign_tag"}
    key = "tag:Environment" if is_tag else "default:Environment"
    parent = binding(c, "namespace" if is_tag or case == "wrong_parent" else "tag:Environment")
    getter = c.getters[key]
    response = c.objects[key]
    lister = c.identity.list_tags if is_tag else c.identity.list_tag_defaults
    lister.return_value = SimpleNamespace(
        data=[response.data] if case == "collision" else [], headers={}
    )
    operation = UUID(int=8)
    if case in {"recover_tag", "foreign_tag"}:
        response.data.freeform_tags["otm-repair"] = (
            str(uuid5(operation, "baseline-rollout:" + key)) if case == "recover_tag" else "foreign"
        )
        lister.return_value.data = [response.data]
    if case == "readback_drift":
        response.data.value = "Changed outside the operation"
    if case == "readback_delayed":
        absent = oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic")
        getter.side_effect = [absent, response]

    # Supply OCI's response independently of the dispatch callback.
    def create(*args, **options):
        details = args[-1]
        if is_tag:
            assert args[0] == parent.object_ocid
            response.data.freeform_tags = details.freeform_tags
        if case == "unknown":
            raise TimeoutError("synthetic")
        if case == "denied":
            raise oci.exceptions.ServiceError(403, "NotAuthorized", {}, "synthetic")
        return response

    c.creators[key].side_effect = create
    sent, ack = Mock(), Mock()
    receipt = (
        {"candidate": response.data.id}
        if case == "replay"
        else {"state": "sent"}
        if case in {"recover_tag", "foreign_tag"}
        else None
    )
    errors = {
        "collision": "BASELINE_DESTINATION_OCCUPIED",
        "unknown": "CONFIGURATION_UNVERIFIED",
        "foreign_tag": "CONFIGURATION_UNVERIFIED",
        "wrong_parent": "BASELINE_PARENT_CHANGED",
        "denied": "NotAuthorized",
        "readback_drift": "BASELINE_CONTENT_UNVERIFIED",
    }
    if case in errors:
        with pytest.raises((ValueError, oci.exceptions.ServiceError), match=errors[case]):
            c.writer.add_rollout_leaf(key, operation, parent, Mock(), sent, ack, receipt=receipt)
        assert getter.call_count == int(case == "readback_drift")
    else:
        result = c.writer.add_rollout_leaf(
            key,
            operation,
            parent,
            Mock(),
            sent,
            ack,
            receipt=receipt,
        )
        assert result.parent_ocid == parent.object_ocid and result.object_ocid == response.data.id
        assert getter.call_count == (2 if case == "readback_delayed" else 1)
        if is_tag:
            assert response.data.freeform_tags["otm-repair"] == str(
                uuid5(operation, "baseline-rollout:" + key)
            )
    assert (
        c.creators[key].call_count
        == sent.call_count
        == int(
            case in {"tag", "default", "unknown", "denied", "readback_drift", "readback_delayed"}
        )
    )
    assert ack.call_count == int(
        case in {"tag", "default", "recover_tag", "readback_drift", "readback_delayed"}
    )


# Only the exact root default is removed; a 404 must also pass authorized inventory.
@pytest.mark.parametrize(
    "case",
    [
        "fresh",
        "already_absent",
        "replay",
        "changed",
        "competing",
        "deleting",
        "denied",
        "write_timeout",
        "wrong_kind",
    ],
)
def test_oci_rollout_removes_exact_default(case, monkeypatch):
    import oci

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    c = baseline_case()
    key = "default:Environment"
    original = binding(c, key)
    absent = oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic")
    if case in {"already_absent", "replay", "competing"}:
        c.getters[key].side_effect = absent
    if case == "changed":
        c.objects[key].data.value = "Outside edit"
    c.identity.list_tag_defaults.return_value = SimpleNamespace(data=[], headers={})
    if case == "competing":
        c.objects[key].data.id += "foreign"
        c.identity.list_tag_defaults.return_value.data = [c.objects[key].data]

    # Delete changes the independent provider lookup; the definition always survives.
    def remove(identifier, **options):
        assert identifier == original.object_ocid and options["if_match"] == "actual-revision"
        assert isinstance(options["retry_strategy"], oci.retry.NoneRetryStrategy)
        if case == "denied":
            raise oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
        if case == "deleting":
            response = c.objects[key]
            response.data.lifecycle_state = "DELETING"
            c.getters[key].side_effect = [response, absent]
        else:
            c.getters[key].side_effect = absent
        if case == "write_timeout":
            raise TimeoutError("synthetic")

    c.identity.delete_tag_default.side_effect = remove
    sent = Mock()
    errors = {
        "changed": "BASELINE_CONTENT_UNVERIFIED",
        "competing": "CONFIGURATION_UNVERIFIED",
        "denied": "Denied",
        "wrong_kind": "BASELINE_DEFAULT_REQUIRED",
    }
    if case in errors:
        invalid = binding(c, "quota") if case == "wrong_kind" else original
        with pytest.raises((ValueError, oci.exceptions.ServiceError), match=errors[case]):
            c.writer.remove_rollout_default(invalid, Mock(), sent, receipt=None)
    else:
        c.writer.remove_rollout_default(
            original, Mock(), sent, receipt={"state": "sent"} if case == "replay" else None
        )
    wrote = case in {"fresh", "deleting", "denied", "write_timeout"}
    assert c.identity.delete_tag_default.call_count == sent.call_count == int(wrote)
    assert c.getters[key].call_count == {
        "fresh": 2,
        "deleting": 3,
        "denied": 1,
        "write_timeout": 2,
        "wrong_kind": 0,
    }.get(case, 1)
    c.identity.delete_tag.assert_not_called()


# Account for owner and orphaned defaults in the same root before rollout mutations.
@pytest.mark.parametrize("case", ["fits", "over", "partial", "foreign"])
def test_oci_rollout_default_capacity(case):
    c = baseline_case()
    items = [
        SimpleNamespace(
            compartment_id=c.scope.tenancy_ocid, id=f"default-{index}", lifecycle_state="ACTIVE"
        )
        for index in range(20)
    ]
    kwargs = {"data": items, "headers": {}}
    if case == "partial":
        kwargs["headers"] = {"opc-next-page": "same"}
    if case == "foreign":
        items[0].compartment_id = c.scope.parent_tenancy_ocid
    c.identity.list_tag_defaults.return_value = SimpleNamespace(**kwargs)
    if case == "fits":
        c.writer.require_rollout_default_capacity(Mock(), 1, {"default-0"})
    else:
        with pytest.raises(
            ValueError,
            match=(
                "BASELINE_TAG_DEFAULT_CAPACITY" if case == "over" else "BASELINE_INVENTORY_INVALID"
            ),
        ):
            c.writer.require_rollout_default_capacity(Mock(), 1, set())
    c.identity.create_tag_default.assert_not_called()
