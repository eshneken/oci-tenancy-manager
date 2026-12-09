"""Child-only assignment deltas reject changed scopes, public keys and grant targets."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from test_onboarding_identity_oci import identity_case

from otm.providers.onboarding_access_oci import (
    ChildAccessBlocked,
    ChildAccessReceipt,
    ChildAccessWriter,
    public_fingerprint,
)
from otm.tenancies.bootstrap_oci import generate_bootstrap_material


# SDK-shaped responses contain synthetic immutable identifiers and no network-capable clients.
def access_case(purpose="automation"):
    c = identity_case(purpose)
    c.binding = c.writer._binding(c.user, c.request)
    c.access = ChildAccessWriter(c.writer)
    scope = dict(tenancy_ocid=c.scope.tenancy_ocid, domain_ocid=c.scope.domain_ocid)
    group = NS(
        id="c" * 32,
        ocid="ocid1.group.oc1..synthetic",
        display_name="Administrators",
        delete_in_progress=False,
        **scope,
    )
    role = NS(
        id="d" * 32,
        app=NS(value="IDCSAppId"),
        admin_role=True,
        display_name="Identity Domain Administrator",
        delete_in_progress=False,
        **scope,
    )
    c.client.get_group.return_value = NS(data=group)
    c.client.get_app_role.return_value = NS(data=role)
    c.client.list_groups.return_value = NS(data=NS(total_results=1, resources=[group]))
    c.client.list_app_roles.return_value = NS(data=NS(total_results=1, resources=[role]))
    c.identity.get_group.return_value = NS(
        data=NS(id=group.ocid, compartment_id=c.scope.tenancy_ocid, lifecycle_state="ACTIVE")
    )
    c.membership = NS(
        id="ocid1.groupmembership.oc1..synthetic",
        user_id=c.binding.user_ocid,
        group_id=group.ocid,
        compartment_id=c.scope.tenancy_ocid,
        lifecycle_state="ACTIVE",
    )
    c.identity.add_user_to_group.return_value = (
        c.identity.get_user_group_membership.return_value
    ) = NS(data=c.membership)
    c.grant = NS(
        id="e" * 32,
        grantee=NS(type="User", value=c.binding.scim_id),
        app=NS(value="IDCSAppId"),
        entitlement=NS(attribute_name="appRoles", attribute_value=role.id),
        is_fulfilled=True,
        delete_in_progress=False,
        grant_mechanism="ADMINISTRATOR_TO_USER",
        **scope,
    )
    c.client.create_grant.return_value = c.client.get_grant.return_value = NS(data=c.grant)
    c.pem = generate_bootstrap_material().public_pem
    fingerprint = public_fingerprint(c.pem)
    c.identity.upload_api_key.return_value = NS(data=NS(fingerprint=fingerprint))
    c.identity.list_api_keys.return_value = NS(
        data=[
            NS(
                fingerprint=fingerprint,
                user_id=c.binding.user_ocid,
                key_value=c.pem,
                lifecycle_state="ACTIVE",
            )
        ],
        headers={},
    )
    c.targets = c.access.discover()
    return c


# Each privileged delta captures its exact response before independent verification and touches no
# peer.
@pytest.mark.parametrize("kind", ["group", "role", "key"])
def test_child_assignment_deltas(kind):
    c = access_case()
    receipts, gate = [], Mock()
    receipt = c.access.create(
        kind,
        c.binding,
        c.request,
        c.targets,
        before_send=gate,
        capture_receipt=receipts.append,
        public_pem=c.pem if kind == "key" else None,
    )
    assert receipts == [receipt]
    gate.assert_called_once()
    if kind == "group":
        value = c.identity.add_user_to_group.call_args.args[0]
        assert (value.user_id, value.group_id) == (c.binding.user_ocid, c.targets.group_ocid)
        c.client.create_grant.assert_not_called()
        c.identity.upload_api_key.assert_not_called()
    elif kind == "role":
        value = c.client.create_grant.call_args.kwargs["grant"]
        assert value["grantee"] == {"type": "User", "value": c.binding.scim_id}
        assert value["entitlement"]["attributeValue"] == c.targets.role_id
        c.identity.add_user_to_group.assert_not_called()
        c.identity.upload_api_key.assert_not_called()
    else:
        assert c.identity.upload_api_key.call_args.args[0] == c.binding.user_ocid
        c.client.create_grant.assert_not_called()
        c.identity.add_user_to_group.assert_not_called()
    c.client.patch_group.assert_not_called()
    c.client.delete_user.assert_not_called()
    c.identity.delete_policy.assert_not_called()


# Scope, exact built-in references, completeness and user capability failures precede every write.
@pytest.mark.parametrize(
    "damage",
    ["scope", "native", "group", "role", "app", "domain", "deleted", "user", "kind", "key_purpose"],
)
def test_child_access_preflight_rejects_changed_target(damage):
    c = access_case()
    targets, subject, kind = c.targets, c.binding, "group"
    if damage == "scope":
        targets = targets.model_copy(
            update={
                "scope": targets.scope.model_copy(
                    update={"tenancy_ocid": targets.scope.parent_tenancy_ocid}
                )
            }
        )
    elif damage == "native":
        c.identity.get_group.return_value.data.compartment_id = c.scope.parent_tenancy_ocid
    elif damage == "group":
        c.client.get_group.return_value.data.ocid = "ocid1.group.oc1..other"
    elif damage == "role":
        c.client.get_app_role.return_value.data.admin_role = False
    elif damage == "app":
        c.client.get_app_role.return_value.data.app.value = "other"
    elif damage == "domain":
        c.client.get_group.return_value.data.domain_ocid = "ocid1.domain.oc1..other"
    elif damage == "deleted":
        c.client.get_app_role.return_value.data.delete_in_progress = True
    elif damage == "user":
        c.user.active = False
    elif damage == "kind":
        kind = "unknown"
    elif damage == "key_purpose":
        kind = "key"
        subject = subject.model_copy(update={"purpose": "owner"})
    with pytest.raises(ChildAccessBlocked, match="CHILD_ACCESS_PREFLIGHT_FAILED"):
        c.access.create(
            kind,
            subject,
            c.request,
            targets,
            before_send=Mock(),
            capture_receipt=Mock(),
            public_pem=c.pem,
        )
    c.identity.add_user_to_group.assert_not_called()
    c.identity.upload_api_key.assert_not_called()
    c.client.create_grant.assert_not_called()


# An uncertain readback preserves the receipt and never resends any accepted assignment.
@pytest.mark.parametrize("kind", ["group", "role", "key"])
def test_readback_outage_preserves_exact_receipt(kind):
    c = access_case()
    reader = {
        "group": c.identity.get_user_group_membership,
        "role": c.client.get_grant,
        "key": c.identity.list_api_keys,
    }[kind]
    reader.side_effect = TimeoutError()
    receipts = []
    c.access.create(
        kind,
        c.binding,
        c.request,
        c.targets,
        before_send=Mock(),
        capture_receipt=receipts.append,
        public_pem=c.pem,
    )

    with pytest.raises(ChildAccessBlocked, match="CHILD_ACCESS_UNVERIFIED"):
        c.access.read(receipts[0], c.request, public_pem=c.pem)
    assert len(receipts) == 1
    reader.side_effect = None
    assert c.access.read(receipts[0], c.request, public_pem=c.pem) == receipts[0]
    writes = [c.identity.add_user_to_group, c.client.create_grant, c.identity.upload_api_key]
    assert sum(x.call_count for x in writes) == 1


# Exact grant, membership and key readback refuses unrelated subjects or insufficient fulfillment.
@pytest.mark.parametrize(
    "damage", ["membership", "grant", "unfulfilled", "public_key", "fingerprint", "missing_key"]
)
def test_assignment_readback_detects_drift(damage):
    c = access_case()
    kind = (
        "group"
        if damage == "membership"
        else "role"
        if damage in {"grant", "unfulfilled"}
        else "key"
    )
    receipt = c.access.create(
        kind,
        c.binding,
        c.request,
        c.targets,
        before_send=Mock(),
        capture_receipt=Mock(),
        public_pem=c.pem,
    )
    if damage == "membership":
        c.membership.user_id = "ocid1.user.oc1..other"
    elif damage == "grant":
        c.grant.entitlement.attribute_value = "f" * 32
    elif damage == "unfulfilled":
        c.grant.is_fulfilled = False
    elif damage == "public_key":
        c.pem = generate_bootstrap_material().public_pem
    elif damage == "fingerprint":
        c.identity.list_api_keys.return_value.data[
            0
        ].key_value = generate_bootstrap_material().public_pem
    else:
        c.identity.list_api_keys.return_value.data = []
    with pytest.raises(ChildAccessBlocked, match="CHILD_ACCESS_UNVERIFIED"):
        c.access.read(receipt, c.request, public_pem=c.pem)


# Filtered discovery never treats a partial result or a custom display name as a built-in identity.
@pytest.mark.parametrize("count", [0, 2, True])
def test_ambiguous_builtin_discovery(count):
    c = access_case()
    c.client.list_groups.return_value.data.total_results = count
    with pytest.raises(ChildAccessBlocked, match="CHILD_ADMINISTRATOR_TARGET_UNVERIFIED"):
        c.access.discover()


# Receipt validation and RSA-only derivation cannot authorize a console subject or a private PEM.
def test_access_receipts_and_public_key_are_closed():
    c = access_case()
    receipt = c.access.create(
        "group", c.binding, c.request, c.targets, before_send=Mock(), capture_receipt=Mock()
    )
    for changes in [
        {"provider_id": "foreign"},
        {"kind": "key"},
        {"kind": "role"},
        {
            "targets": c.targets.model_copy(
                update={
                    "scope": c.targets.scope.model_copy(
                        update={"domain_ocid": "ocid1.domain.oc1..other"}
                    )
                }
            )
        },
    ]:
        with pytest.raises(ValueError):
            ChildAccessReceipt.model_validate({**receipt.model_dump(), **changes})
    with pytest.raises(ValueError):
        public_fingerprint(generate_bootstrap_material().private_pem.get_secret_value())


# A parser-accepted public-plus-private input must never reach the key upload SDK.
def test_public_key_upload_rejects_appended_private_material():
    c = access_case()
    mixed = c.pem + generate_bootstrap_material().private_pem.get_secret_value()
    with pytest.raises(ChildAccessBlocked, match="CHILD_ACCESS_PREFLIGHT_FAILED"):
        c.access.create(
            "key",
            c.binding,
            c.request,
            c.targets,
            before_send=Mock(),
            capture_receipt=Mock(),
            public_pem=mixed,
        )
    c.identity.upload_api_key.assert_not_called()


# Key inventory pagination is explicit, bounded and rejects a repeated continuation token.
def test_key_inventory_pagination_is_complete_or_rejected():
    c = access_case()
    c.identity.list_api_keys.side_effect = [
        NS(data=[], headers={"opc-next-page": "next"}),
        NS(data=c.identity.list_api_keys.return_value.data, headers={}),
    ]
    assert len(c.access._keys(c.binding.user_ocid)) == 1
    assert c.identity.list_api_keys.call_args.kwargs["page"] == "next"
    c.identity.list_api_keys.side_effect = None
    c.identity.list_api_keys.return_value = NS(data=[], headers={"opc-next-page": "repeat"})
    with pytest.raises(ValueError, match="CHILD_PUBLIC_KEY_INVENTORY_INCOMPLETE"):
        c.access._keys(c.binding.user_ocid)


# Retain OCI's actual key upload timestamp so publication cannot renew its original lifetime.
def test_key_receipt_keeps_upload_time_and_rejects_changed_inventory():
    from datetime import UTC, datetime, timedelta

    c = access_case()
    at = datetime(2026, 11, 30, tzinfo=UTC)
    c.identity.upload_api_key.return_value.data.time_created = at
    c.identity.list_api_keys.return_value.data[0].time_created = at
    receipt = c.access.create(
        "key",
        c.binding,
        c.request,
        c.targets,
        before_send=Mock(),
        capture_receipt=Mock(),
        public_pem=c.pem,
    )
    assert receipt.uploaded_at == at and receipt.provider_id == receipt.fingerprint
    assert c.access.read(receipt, c.request, public_pem=c.pem) == receipt
    c.identity.list_api_keys.return_value.data[0].time_created = at + timedelta(seconds=1)
    with pytest.raises(ChildAccessBlocked):
        c.access.read(receipt, c.request, public_pem=c.pem)
