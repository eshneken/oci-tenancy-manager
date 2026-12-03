"""Child baseline writes retain actual resource IDs and independently verify every desired field."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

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
