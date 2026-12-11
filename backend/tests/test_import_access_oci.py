"""Shared import inventory observes positive scope and never invents human privileges."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest

from otm.operations.contracts import canonical_hash
from otm.providers.import_access_oci import observe_import_access
from otm.providers.onboarding_identity_oci import USER_EXTENSION
from otm.tenancies.views import CompartmentOption

ROOT = "ocid1.tenancy.oc1..external"
SUB = "ocid1.compartment.oc1..workload"
DOMAIN = "ocid1.domain.oc1..synthetic"


# Produce SDK-shaped Default-domain accounts without email or secret fixtures.
def user(name, groups=(), roles=()):
    return NS(
        id=name,
        ocid="ocid1.user.oc1.." + name,
        user_name=name,
        tenancy_ocid=ROOT,
        domain_ocid=DOMAIN,
        active=True,
        delete_in_progress=False,
        emails=[],
        groups=groups,
        urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=NS(app_roles=roles),
    )


# Verify exact scopes, positive administration and a retry of only the failed policy page.
def test_shared_inventory_observes_only_supported_grants_and_retries_the_failed_list(monkeypatch):
    provider = Mock()
    provider.scope = NS(tenancy_ocid=ROOT, domain_ocid=DOMAIN)
    proof = NS(
        scope=provider.scope,
        child=NS(observed_name="external"),
        bootstrap_user_ocid="ocid1.user.oc1..bootstrap",
        administrator_targets=NS(group_id="admin", role_id="role"),
    )
    group = NS(value="admin", display="Administrators")
    role = NS(value="role", admin_role=True, app_id="IDCSAppId")
    member_group = NS(value="member", display="Workload")
    records = [
        user("bootstrap"),
        user("owner", [group], [role]),
        user("member", [member_group]),
        user("other"),
    ]
    records[0].name = NS(given_name="Temporary", family_name="Administrator")
    records[1].name = NS(given_name=" Sample ", family_name=" Owner ")
    records[2].name = NS(given_name=None, family_name="Member")
    provider.client.list_users.return_value = NS(
        data=NS(total_results=len(records), start_index=1, resources=records)
    )
    compartments = Mock(
        return_value=(
            (CompartmentOption(ocid=ROOT, name="external"), None),
            (CompartmentOption(ocid=SUB, name="Workload"), ROOT),
        )
    )
    monkeypatch.setattr("otm.providers.import_access_oci.child_compartments", compartments)
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
    provider.identity.list_policies.side_effect = [
        NS(
            headers={},
            data=[
                NS(
                    compartment_id=ROOT,
                    lifecycle_state="ACTIVE",
                    statements=[
                        "Allow group Administrators to manage all-resources in tenancy",
                        "Allow group Default/Workload to manage all-resources in compartment id "
                        + SUB,
                    ],
                )
            ],
        ),
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
        NS(headers={}, data=[]),
    ]
    names = {}
    checked = observe_import_access(provider, proof, Mock(), account_names=names)
    found = {r.user_name: r for r in checked.users}
    assert checked.complete and set(found) == {"owner", "member", "other"}
    assert found["owner"].administrator and found["owner"].scopes[0].ocid == ROOT
    assert not found["member"].administrator and found["member"].scopes[0].ocid == SUB
    assert not found["other"].scopes
    assert names == {found["owner"].user_ocid: "Sample Owner", found["member"].user_ocid: "Member"}
    assert [call.args[0] for call in provider.identity.list_policies.call_args_list] == [
        ROOT,
        SUB,
        SUB,
    ]
    assert provider.client.list_users.call_count == 1
    attributes = provider.client.list_users.call_args.kwargs["attributes"].split(",")
    assert "name" in attributes and attributes[-1] == USER_EXTENSION
    provider.client.get_user.assert_not_called()
    compartments.assert_called_once()

    records[-1].tenancy_ocid = "ocid1.tenancy.oc1..foreign"
    provider.identity.list_policies.side_effect = None
    provider.identity.list_policies.return_value = NS(headers={}, data=[])
    with pytest.raises(ValueError, match="IMPORT_INVENTORY_UNVERIFIED"):
        observe_import_access(provider, proof, Mock())


# An interrupted or inconsistent inventory cannot be mistaken for complete enumeration.
@pytest.mark.parametrize(
    "defect", ["repeated_token", "scope", "foreign_policy", "time", "compartments"]
)
def test_invalid_inventory_stops_before_scim_reads(defect, monkeypatch):
    from otm.providers.import_access_oci import observe_import_access

    provider = Mock()
    scope = NS(tenancy_ocid=ROOT, domain_ocid=DOMAIN)
    provider.scope = scope if defect != "scope" else object()
    proof = NS(scope=scope, child=NS(observed_name="external"))
    root = (CompartmentOption(ocid=ROOT, name="external"), None)
    monkeypatch.setattr(
        "otm.providers.import_access_oci.child_compartments",
        Mock(return_value=(root,) * (52 if defect == "compartments" else 1)),
    )
    provider.identity.list_policies.return_value = NS(
        headers={"opc-next-page": "repeat"} if defect == "repeated_token" else {},
        data=[NS(compartment_id=SUB)] if defect == "foreign_policy" else [],
    )
    elapsed = Mock(side_effect=([0, 46] if defect == "time" else [0] * 10))
    with pytest.raises(ValueError, match="IMPORT_INVENTORY_UNVERIFIED"):
        observe_import_access(provider, proof, Mock(), elapsed=elapsed)
    provider.client.list_users.assert_not_called()


# SCIM must preserve a stable total, exact page offsets and unique IDs before publishing a result.
@pytest.mark.parametrize("defect", ["duplicate", "empty", "unstable", None])
def test_scim_inventory_requires_a_complete_exact_prefix(defect):
    from otm.providers.import_access_oci import _scim_users

    first, last = user("first"), user("last")
    client = Mock()
    client.list_users.side_effect = [
        NS(data=NS(start_index=1, total_results=2, resources=[first])),
        NS(
            data=NS(
                start_index=2,
                total_results=3 if defect == "unstable" else 2,
                resources=[] if defect == "empty" else [first if defect == "duplicate" else last],
            )
        ),
    ]
    if defect is None:
        assert _scim_users(client, Mock()) == [first, last]
    else:
        with pytest.raises(ValueError, match="IMPORT_INVENTORY_UNVERIFIED"):
            _scim_users(client, Mock())
    assert [call.kwargs["start_index"] for call in client.list_users.call_args_list] == [1, 2]


# The same inventory scan allows a fingerprint delta only for the exact bound, unchanged baseline.
@pytest.mark.parametrize(
    "change",
    ["none", "already_present", "other_policy", "scope", "id", "content", "marker", "inactive"],
)
def test_finalization_inventory_accounts_for_verified_baseline(monkeypatch, change):
    provider = Mock()
    provider.scope = NS(tenancy_ocid=ROOT, domain_ocid=DOMAIN)
    proof = NS(
        scope=provider.scope,
        child=NS(observed_name="external"),
        bootstrap_user_ocid="ocid1.user.oc1..bootstrap",
        administrator_targets=NS(group_id="admin", role_id="role"),
    )
    person = user("member", [NS(value="member", display="Workload")])
    provider.client.list_users.return_value = NS(
        data=NS(total_results=1, start_index=1, resources=[person])
    )
    monkeypatch.setattr(
        "otm.providers.import_access_oci.child_compartments",
        Mock(return_value=((CompartmentOption(ocid=ROOT, name="external"), None),)),
    )
    original = NS(
        id="original",
        compartment_id=ROOT,
        lifecycle_state="ACTIVE",
        statements=["Endorse group External to inspect all-resources in any-tenancy"],
    )
    baseline = NS(
        id="baseline",
        name="otm-development-application",
        compartment_id=ROOT,
        lifecycle_state="ACTIVE",
        freeform_tags={"otm-binding": "reviewed-marker"},
        statements=[
            "Allow group Workload to manage all-resources in tenancy"
            if change == "scope"
            else "Define tenancy Other as ocid1.tenancy.oc1..externalother"
        ],
    )
    binding = NS(
        logical_key="policy",
        tenancy_ocid=ROOT,
        object_ocid=baseline.id,
        payload_hash=canonical_hash({"name": baseline.name, "statements": baseline.statements}),
    )
    policies = [original]
    if change == "already_present":
        policies.append(baseline)
    provider.identity.list_policies.return_value = NS(headers={}, data=policies)
    reviewed = observe_import_access(provider, proof, Mock())
    if change == "other_policy":
        original.statements.append("Endorse group External to use all-resources in any-tenancy")
    if change == "id":
        baseline.id = "different"
    if change == "content":
        baseline.statements = ["Define tenancy Other as ocid1.tenancy.oc1..changed"]
    if change == "marker":
        baseline.freeform_tags = {"otm-binding": "different"}
    if change == "inactive":
        baseline.lifecycle_state = "DELETING"
    if change != "already_present":
        policies.append(baseline)
    guard = Mock()
    if change in {"id", "content", "marker", "inactive"}:
        with pytest.raises(ValueError, match="IMPORT_BASELINE_POLICY_UNVERIFIED"):
            observe_import_access(
                provider,
                proof,
                guard,
                baseline_policy=(binding, "reviewed-marker"),
                reviewed=reviewed,
            )
        assert provider.client.list_users.call_count == 1
    else:
        current = observe_import_access(
            provider, proof, guard, baseline_policy=(binding, "reviewed-marker"), reviewed=reviewed
        )
        assert (current == reviewed) == (change in {"none", "already_present"})
        if change == "scope":
            assert current.users[0].scopes[0].ocid == ROOT
        assert provider.client.list_users.call_count == 2
    assert provider.identity.list_policies.call_count == 2
    provider.identity.get_policy.assert_not_called()
