"""Temporary-user force deletion rejects unrelated references and incomplete inventories."""

from types import SimpleNamespace as NS
from unittest.mock import ANY, Mock

import pytest

from otm.providers.retirement_references_oci import check_temporary_references


# Synthetic IDs stand in for one frozen child and its approved built-in group/role references.
def reference_case():
    scope = NS(tenancy_ocid="child", domain_ocid="domain")
    targets = NS(group_ocid="group-ocid", group_id="group-guid", role_id="role-guid")
    extension = NS(
        accounts=[],
        synced_from_app=None,
        delegated_authentication_target_app=None,
        app_roles=[NS(app_id="IDCSAppId", value="role-guid", admin_role=True)],
        grants=[NS(value="grant-guid")],
    )
    user = NS(
        id="user-guid",
        ocid="user-ocid",
        groups=[NS(value="group-guid", ocid="group-ocid", membership_ocid="membership")],
        urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=extension,
    )
    grant = NS(
        id="grant-guid",
        grantee=NS(value="user-guid", type="User"),
        app=NS(value="IDCSAppId"),
        entitlement=NS(attribute_name="appRoles", attribute_value="role-guid"),
        grant_mechanism="GROUP_MEMBERSHIP",
        domain_ocid="domain",
        tenancy_ocid="child",
    )
    users = NS(scope=scope, identity=Mock(), client=Mock())
    members = [
        NS(id="membership", user_id="user-ocid", group_id="group-ocid", lifecycle_state="ACTIVE")
    ]
    users.identity.list_user_group_memberships.return_value = NS(data=members, headers={})
    for name in (
        "list_auth_tokens",
        "list_customer_secret_keys",
        "list_smtp_credentials",
        "list_db_credentials",
    ):
        getattr(users.identity, name).return_value = NS(data=[], headers={})
    users.client.list_grants.return_value = NS(data=NS(total_results=1, resources=[grant]))
    for name in ("list_groups", "list_users", "list_o_auth2_client_credentials"):
        getattr(users.client, name).return_value = NS(data=NS(total_results=0, resources=[]))
    return NS(
        users=users,
        handoff=NS(administrator_targets=targets),
        user=user,
        extension=extension,
        grant=grant,
        members=members,
    )


# Known references are exact-ID comparisons; no mutable user or app display name grants scope.
@pytest.mark.parametrize(
    "mechanism", ["GROUP_MEMBERSHIP", "SERVICE_MANAGER_TO_USER", "ADMINISTRATOR_TO_USER"]
)
def test_exact_builtin_references_and_empty_credentials_pass(mechanism):
    c = reference_case()
    c.grant.grant_mechanism = mechanism
    check_temporary_references(c.users, c.handoff, c.user)
    c.users.identity.list_user_group_memberships.assert_called_once_with(
        compartment_id="child", user_id="user-ocid", limit=100, retry_strategy=ANY
    )
    assert c.users.client.list_grants.call_args.kwargs["filter"] == (
        'grantee.value eq "user-guid" and grantee.type eq "User"'
    )
    assert c.users.client.list_o_auth2_client_credentials.call_args.kwargs["filter"] == (
        'user.value eq "user-guid"'
    )
    c.users.client.list_apps.assert_not_called()


# Each corrupted edge or incomplete result independently holds before the destructive call.
@pytest.mark.parametrize(
    "damage",
    [
        "member_user",
        "member_group",
        "member_state",
        "scim_group",
        "scim_ocid",
        "membership",
        "extension",
        "accounts",
        "synced",
        "delegated",
        "role_app",
        "role_id",
        "role_admin",
        "grant_count_type",
        "grant_count",
        "grant_limit",
        "extension_grants",
        "grantee",
        "grantee_type",
        "app",
        "entitlement_name",
        "entitlement_value",
        "mechanism",
        "domain",
        "tenancy",
        "owned_group",
        "managed_user",
        "inverse_count_type",
        "oauth",
        "oauth_count_type",
        "auth_tokens",
        "customer_secret_keys",
        "smtp_credentials",
        "db_credentials",
        "pagination",
    ],
)
def test_unexpected_or_incomplete_references_hold(damage):
    c = reference_case()
    if damage.startswith("member_"):
        setattr(
            c.members[0],
            {
                "member_user": "user_id",
                "member_group": "group_id",
                "member_state": "lifecycle_state",
            }[damage],
            "other",
        )
    elif damage in {"scim_group", "scim_ocid", "membership"}:
        setattr(
            c.user.groups[0],
            {"scim_group": "value", "scim_ocid": "ocid", "membership": "membership_ocid"}[damage],
            "other",
        )
    elif damage == "extension":
        c.user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user = None
    elif damage in {"accounts", "synced", "delegated"}:
        setattr(
            c.extension,
            {
                "accounts": "accounts",
                "synced": "synced_from_app",
                "delegated": "delegated_authentication_target_app",
            }[damage],
            ["other"],
        )
    elif damage.startswith("role_"):
        setattr(
            c.extension.app_roles[0],
            {"role_app": "app_id", "role_id": "value", "role_admin": "admin_role"}[damage],
            "other",
        )
    elif damage in {"grant_count_type", "grant_count", "grant_limit"}:
        c.users.client.list_grants.return_value.data.total_results = {
            "grant_count_type": True,
            "grant_count": 0,
            "grant_limit": 100,
        }[damage]
    elif damage == "extension_grants":
        c.extension.grants = []
    elif damage in {"grantee", "grantee_type"}:
        setattr(c.grant.grantee, "value" if damage == "grantee" else "type", "other")
    elif damage == "app":
        c.grant.app.value = "other"
    elif damage.startswith("entitlement_"):
        setattr(
            c.grant.entitlement,
            "attribute_name" if damage.endswith("name") else "attribute_value",
            "other",
        )
    elif damage in {"mechanism", "domain", "tenancy"}:
        setattr(
            c.grant,
            {"mechanism": "grant_mechanism", "domain": "domain_ocid", "tenancy": "tenancy_ocid"}[
                damage
            ],
            "other",
        )
    elif damage in {"owned_group", "managed_user", "inverse_count_type"}:
        result = getattr(
            c.users.client, "list_users" if damage == "managed_user" else "list_groups"
        ).return_value.data
        result.total_results = True if damage == "inverse_count_type" else 1
        result.resources = [NS(id="other")]
    elif damage in {"oauth", "oauth_count_type"}:
        result = c.users.client.list_o_auth2_client_credentials.return_value.data
        result.total_results = False if damage == "oauth_count_type" else 1
        result.resources = [NS(id="other")] if damage == "oauth" else []
    elif damage == "pagination":
        c.users.identity.list_auth_tokens.side_effect = [
            NS(data=[], headers={"opc-next-page": "second"}),
            NS(data=[NS(id="unexpected")], headers={}),
        ]
    else:
        getattr(c.users.identity, "list_" + damage).return_value.data = [NS(id="unexpected")]
    with pytest.raises(ValueError, match="OCI_"):
        check_temporary_references(c.users, c.handoff, c.user)


# A denied owner inventory cannot be interpreted as an empty reference list.
def test_failed_inverse_read_is_not_empty():
    c = reference_case()
    c.users.client.list_groups.side_effect = PermissionError("synthetic denied")
    with pytest.raises(PermissionError):
        check_temporary_references(c.users, c.handoff, c.user)
