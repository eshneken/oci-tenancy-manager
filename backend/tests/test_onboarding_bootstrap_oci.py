"""Exact child handoff reads reject wrong parent, domain, region, accounts and Vault material."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from pydantic import SecretStr
from test_bootstrap_oci import bootstrap_case
from test_onboarding_access_oci import access_case

from otm.providers.creation_contracts import CreatedChildBinding
from otm.providers.onboarding_bootstrap_oci import (
    ChildBootstrapBlocked,
    ChildBootstrapHandoff,
    complete_native,
    inspect_child_bootstrap,
)
from otm.tenancies.bootstrap_oci import generate_bootstrap_material


# Real ephemeral RSA bytes stay in memory; SDK factories and every network response are synthetic.
def handoff_case(monkeypatch):
    c = access_case()
    b = bootstrap_case()
    material = generate_bootstrap_material()
    b.factory.side_effect = None
    b.factory.return_value = material
    c.prepared = b.preparer.run(b.identifier)
    c.vault = Mock()
    c.vault.material.return_value = material.private_pem
    c.child = CreatedChildBinding(
        request_key=b.identifier,
        parent_tenancy_ocid=c.scope.parent_tenancy_ocid,
        organization_id="synthetic-org",
        work_request_id="synthetic-request",
        tenancy_ocid=c.scope.tenancy_ocid,
        observed_name="syntheticchild",
        requested_home_region="us-ashburn-1",
    )
    c.handoff = ChildBootstrapHandoff(
        tenancy_ocid=c.scope.tenancy_ocid,
        bootstrap_user_ocid="ocid1.user.oc1..syntheticbootstrap",
        activation_user_ocid="ocid1.user.oc1..syntheticactivation",
    )
    c.discovery = Mock()
    c.discovery.discover.return_value = NS(
        parent_tenancy_ocid=c.scope.parent_tenancy_ocid,
        organization_id=c.child.organization_id,
        tenancies=[
            NS(
                tenancy_ocid=c.scope.tenancy_ocid,
                lifecycle_state="ACTIVE",
                name=c.child.observed_name,
            )
        ],
    )
    c.identity.get_tenancy.return_value = NS(
        data=NS(id=c.scope.tenancy_ocid, name=c.child.observed_name, home_region_key="IAD")
    )
    c.identity.list_region_subscriptions.return_value = NS(
        data=[
            NS(is_home_region=True, status="READY", region_name="us-ashburn-1", region_key="IAD")
        ],
        headers={},
    )
    c.identity.list_domains.return_value = NS(
        data=NS(
            items=[
                NS(
                    id=c.scope.domain_ocid,
                    compartment_id=c.scope.tenancy_ocid,
                    display_name="Default",
                    lifecycle_state="ACTIVE",
                )
            ]
        ),
        headers={},
    )
    users = {
        c.handoff.bootstrap_user_ocid: NS(
            id="a" * 32,
            ocid=c.handoff.bootstrap_user_ocid,
            tenancy_ocid=c.scope.tenancy_ocid,
            domain_ocid=c.scope.domain_ocid,
            active=True,
            delete_in_progress=False,
            user_name="otm-bootstrap-" + b.identifier.hex[:12],
        ),
        c.handoff.activation_user_ocid: NS(
            id="b" * 32,
            ocid=c.handoff.activation_user_ocid,
            tenancy_ocid=c.scope.tenancy_ocid,
            domain_ocid=c.scope.domain_ocid,
            active=True,
            delete_in_progress=False,
            user_name="syntheticactivation",
        ),
    }
    c.directory = users
    c.membership.user_id = c.handoff.bootstrap_user_ocid
    c.identity.list_user_group_memberships.return_value = NS(data=[c.membership], headers={})
    c.grant.grantee.value = users[c.handoff.bootstrap_user_ocid].id
    c.effective_role = NS(value=c.targets.role_id, admin_role=True, app_id="IDCSAppId")
    c.selected_bootstrap = NS(**vars(users[c.handoff.bootstrap_user_ocid]))
    c.selected_bootstrap.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user = NS(
        app_roles=[c.effective_role]
    )
    c.client.get_user.return_value = NS(data=c.selected_bootstrap)
    c.identity.get_user.side_effect = lambda identifier, **kw: NS(
        data=NS(id=identifier, compartment_id=c.scope.tenancy_ocid, lifecycle_state="ACTIVE")
    )

    # Simulate Oracle filtering by the actual native OCID; names never participate in this join.
    def directory(**kwargs):
        import json

        identifier = json.loads(kwargs["filter"].split(" eq ", 1)[1])
        return NS(data=NS(total_results=1, resources=[users[identifier]]))

    c.client.list_users.side_effect = directory
    c.identity.list_api_keys.return_value = NS(
        data=[
            NS(
                fingerprint=__import__(
                    "otm.providers.onboarding_access_oci", fromlist=["public_fingerprint"]
                ).public_fingerprint(material.public_pem),
                user_id=c.handoff.bootstrap_user_ocid,
                lifecycle_state="ACTIVE",
                key_value=material.public_pem,
            )
        ],
        headers={},
    )
    c.identity_factory = Mock(return_value=c.identity)
    c.user_factory = Mock(return_value=c.writer)
    monkeypatch.setattr(
        "otm.providers.onboarding_bootstrap_oci.oci.identity.IdentityClient", c.identity_factory
    )
    monkeypatch.setattr(
        "otm.providers.onboarding_bootstrap_oci.configured_child_identity_writer", c.user_factory
    )
    return c


# The successful proof binds actual child region, exact user pairs, installed public key and
# built-ins.
def test_bootstrap_handoff_uses_only_child_signer_and_exact_version(monkeypatch):
    c = handoff_case(monkeypatch)
    proof, users = inspect_child_bootstrap(
        c.child, c.handoff, c.prepared, c.vault, lambda: c.mail, c.discovery
    )
    assert users is c.writer and proof.scope == c.scope and proof.home_region == "us-ashburn-1"
    assert proof.bootstrap_scim_id == "a" * 32 and proof.activation_scim_id == "b" * 32
    config = c.identity_factory.call_args.args[0]
    assert (
        config["tenancy"] == c.scope.tenancy_ocid
        and config["user"] == c.handoff.bootstrap_user_ocid
    )
    assert c.identity_factory.call_args.kwargs["signer"].api_key.startswith(
        c.scope.tenancy_ocid + "/"
    )
    c.vault.material.assert_called_once_with(c.prepared.reference)
    c.client.create_user.assert_not_called()
    c.identity.upload_api_key.assert_not_called()
    with pytest.raises(ValueError):
        ChildBootstrapHandoff.model_validate(
            {**c.handoff.model_dump(), "activation_user_ocid": c.handoff.bootstrap_user_ocid}
        )


# All changed scope/account/custody facts fail closed without using a parent or alternate
# credential.
@pytest.mark.parametrize(
    "damage",
    [
        "child",
        "parent",
        "organization",
        "inactive",
        "name",
        "material",
        "home",
        "domain",
        "bootstrap_name",
        "user_scope",
        "key",
        "operation",
    ],
)
def test_bootstrap_handoff_rejects_changed_bindings(monkeypatch, damage):
    c = handoff_case(monkeypatch)
    if damage == "child":
        c.handoff = c.handoff.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
    elif damage == "parent":
        c.discovery.discover.return_value.parent_tenancy_ocid = "ocid1.tenancy.oc1..other"
    elif damage == "organization":
        c.discovery.discover.return_value.organization_id = "other"
    elif damage == "inactive":
        c.discovery.discover.return_value.tenancies[0].lifecycle_state = "INACTIVE"
    elif damage == "name":
        c.identity.get_tenancy.return_value.data.name = "other"
    elif damage == "material":
        c.vault.material.return_value = SecretStr("synthetic-wrong-material")
    elif damage == "home":
        c.identity.list_region_subscriptions.return_value.data[0].region_name = "us-phoenix-1"
    elif damage == "domain":
        c.identity.list_domains.return_value.data.items[
            0
        ].compartment_id = c.scope.parent_tenancy_ocid
    elif damage == "bootstrap_name":
        c.directory[c.handoff.bootstrap_user_ocid].user_name = "other"
    elif damage == "user_scope":
        c.directory[c.handoff.bootstrap_user_ocid].domain_ocid = "ocid1.domain.oc1..other"
    elif damage == "key":
        c.identity.list_api_keys.return_value.data = []
    else:
        c.child = c.child.model_copy(update={"request_key": __import__("uuid").UUID(int=999)})
    with pytest.raises(ChildBootstrapBlocked, match="CHILD_BOOTSTRAP_UNVERIFIED"):
        inspect_child_bootstrap(
            c.child, c.handoff, c.prepared, c.vault, lambda: c.mail, c.discovery
        )
    c.client.create_user.assert_not_called()
    c.identity.add_user_to_group.assert_not_called()


# Native collection pagination is complete or explicitly rejected, with no automatic SDK retries.
def test_native_collection_pages_are_bounded():
    call = Mock(
        side_effect=[
            NS(data=[1], headers={"opc-next-page": "next"}),
            NS(data=NS(items=[2]), headers={}),
        ]
    )
    assert complete_native(call) == [1, 2]
    call = Mock(return_value=NS(data=[], headers={"opc-next-page": "repeat"}))
    with pytest.raises(ValueError, match="CHILD_INVENTORY_INCOMPLETE"):
        complete_native(call)
    malformed = Mock(return_value=NS(data=NS(items=None), headers={}))
    with pytest.raises(ValueError, match="CHILD_INVENTORY_INCOMPLETE"):
        complete_native(malformed)


# Only the requested region or absent Default domain may recover through propagation reads.
@pytest.mark.parametrize("pending", ["home", "domain"])
def test_handoff_propagation_reloads_requested_home_and_default_domain(monkeypatch, pending):
    from otm.providers.read_backoff_oci import retry_read

    c = handoff_case(monkeypatch)
    if pending == "home":
        getter = c.identity.list_region_subscriptions
        old = NS(
            data=[
                NS(
                    is_home_region=True,
                    status="IN_PROGRESS",
                    region_name="us-ashburn-1",
                    region_key="IAD",
                )
            ],
            headers={},
        )
    else:
        getter = c.identity.list_domains
        old = NS(data=NS(items=[]), headers={})
    getter.side_effect = [old, getter.return_value]
    proof, _ = retry_read(
        lambda: inspect_child_bootstrap(
            c.child, c.handoff, c.prepared, c.vault, lambda: c.mail, c.discovery
        )
    )
    assert proof.child == c.child
    assert getter.call_count == 2
    c.client.create_user.assert_not_called()
    c.identity.upload_api_key.assert_not_called()


# Native scope mismatch stops before SCIM; zero results are pending, ambiguity never is.
@pytest.mark.parametrize(
    "damage,code",
    [
        ("native", "CHILD_USER_SCOPE_CHANGED"),
        ("missing", "CHILD_USER_NOT_VISIBLE"),
        ("ambiguous", "CHILD_USER_NOT_UNIQUE"),
    ],
)
def test_exact_directory_lookup_distinguishes_pending_from_foreign_or_ambiguous(
    monkeypatch, damage, code
):
    from otm.providers.onboarding_bootstrap_oci import exact_directory_user

    c = handoff_case(monkeypatch)
    if damage == "native":
        c.identity.get_user.side_effect = None
        c.identity.get_user.return_value = NS(
            data=NS(id="foreign", compartment_id=c.scope.tenancy_ocid, lifecycle_state="ACTIVE")
        )
    else:
        c.client.list_users.side_effect = None
        c.client.list_users.return_value = NS(
            data=NS(total_results=0 if damage == "missing" else True, resources=[])
        )
    with pytest.raises(ValueError, match=code):
        exact_directory_user(c.writer, c.handoff.bootstrap_user_ocid)
    if damage == "native":
        c.client.list_users.assert_not_called()


# A missing/misdirected public key or either administrative assignment holds the same child.
@pytest.mark.parametrize(
    "damage",
    [
        "missing_key",
        "wrong_key",
        "missing_membership",
        "wrong_group",
        "inactive_membership",
        "missing_role",
        "wrong_grantee",
        "unfulfilled_role",
        "wrong_role",
        "wrong_domain",
        "ambiguous_membership",
        "ambiguous_role",
        "group_target_missing",
        "role_target_missing",
    ],
)
def test_handoff_missing_operator_steps_never_write_or_fall_back(monkeypatch, damage):
    c = handoff_case(monkeypatch)
    extension = c.selected_bootstrap.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
    if damage == "missing_key":
        c.identity.list_api_keys.return_value.data = []
    elif damage == "wrong_key":
        c.identity.list_api_keys.return_value.data[
            0
        ].key_value = generate_bootstrap_material().public_pem
    elif damage == "missing_membership":
        c.identity.list_user_group_memberships.return_value.data = []
    elif damage == "ambiguous_membership":
        c.identity.list_user_group_memberships.return_value.data = [c.membership, c.membership]
    elif damage == "wrong_group":
        c.membership.group_id = "ocid1.group.oc1..other"
    elif damage == "inactive_membership":
        c.membership.lifecycle_state = "INACTIVE"
    elif damage == "missing_role":
        extension.app_roles = []
    elif damage == "ambiguous_role":
        extension.app_roles *= 2
    elif damage == "wrong_grantee":
        c.selected_bootstrap.id = "f" * 32
    elif damage == "unfulfilled_role":
        c.effective_role.admin_role = False
    elif damage == "wrong_role":
        c.effective_role.value = "f" * 32
    elif damage == "wrong_domain":
        c.selected_bootstrap.domain_ocid = "ocid1.domain.oc1..other"
    elif damage == "group_target_missing":
        c.client.list_groups.return_value.data = NS(total_results=0, resources=[])
    else:
        c.client.list_app_roles.return_value.data = NS(total_results=0, resources=[])
    with pytest.raises(ChildBootstrapBlocked, match="CHILD_BOOTSTRAP_UNVERIFIED"):
        inspect_child_bootstrap(
            c.child, c.handoff, c.prepared, c.vault, lambda: c.mail, c.discovery
        )
    c.client.create_user.assert_not_called()
    c.client.create_grant.assert_not_called()
    c.identity.add_user_to_group.assert_not_called()
    c.identity.upload_api_key.assert_not_called()
    c.client.delete_user.assert_not_called()
    c.vault.create.assert_not_called()


# Imports use exact parent evidence and authenticate only the submitted bootstrap identity.
def test_external_bootstrap_never_reads_an_activation_account(monkeypatch):
    from otm.providers.creation_contracts import ImportedChildBinding

    c = handoff_case(monkeypatch)
    child = ImportedChildBinding.model_validate(c.child.model_dump(exclude={"work_request_id"}))
    handoff = c.handoff.model_copy(update={"activation_user_ocid": None})
    c.discovery.parent = child.parent_tenancy_ocid
    c.discovery.clock.return_value = c.prepared.preparation.material_created_at
    org = c.discovery.organizations
    org.list_organizations.return_value = NS(
        headers={},
        data=NS(
            items=[
                NS(
                    id=child.organization_id,
                    compartment_id=child.parent_tenancy_ocid,
                    lifecycle_state="ACTIVE",
                )
            ]
        ),
    )
    org.get_organization_tenancy.return_value = NS(
        data=NS(
            tenancy_id=child.tenancy_ocid,
            role="CHILD",
            lifecycle_state="ACTIVE",
            time_left=None,
            name=child.observed_name,
        )
    )
    guard = Mock()
    proof, _ = inspect_child_bootstrap(
        child, handoff, c.prepared, c.vault, lambda: c.mail, c.discovery, read_guard=guard
    )
    assert proof.child == child and proof.activation_user_ocid is None
    assert proof.activation_scim_id is None
    assert c.identity.get_user.call_count == 1
    assert c.identity.get_user.call_args.args == (handoff.bootstrap_user_ocid,)
    c.discovery.discover.assert_not_called()
    org.get_organization_tenancy.assert_called_once()
    c.vault.material.assert_called_once_with(c.prepared.reference, read_guard=guard)
    with pytest.raises(ChildBootstrapBlocked):
        inspect_child_bootstrap(
            child, c.handoff, c.prepared, c.vault, lambda: c.mail, c.discovery, read_guard=guard
        )
    assert c.identity.get_user.call_count == 1
