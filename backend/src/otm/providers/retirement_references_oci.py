"""Bound force-delete references to the approved temporary child administrator."""

import oci

from otm.providers.onboarding_bootstrap_oci import complete_native

USER_EXTENSION = "urn:ietf:params:scim:schemas:oracle:idcs:extension:user:User"
REFERENCE_ATTRIBUTES = "id,ocid,domainOcid,tenancyOcid,active,deleteInProgress,groups," + ",".join(
    USER_EXTENSION + ":" + name
    for name in (
        "grants",
        "appRoles",
        "accounts",
        "syncedFromApp",
        "delegatedAuthenticationTargetApp",
    )
)


# Complete, exact-user credential inventories distinguish empty metadata from an omitted SCIM
# extension. App secrets and credential values are never requested, logged or persisted here.
def check_temporary_references(users, handoff, user):
    scope, targets = users.scope, handoff.administrator_targets
    memberships = complete_native(
        users.identity.list_user_group_memberships,
        compartment_id=scope.tenancy_ocid,
        user_id=user.ocid,
        limit=100,
    )
    if (
        any(
            m.user_id != user.ocid
            or m.group_id != targets.group_ocid
            or m.lifecycle_state != "ACTIVE"
            for m in memberships
        )
        or any(
            g.value != targets.group_id or g.ocid != targets.group_ocid for g in user.groups or []
        )
        or {m.id for m in memberships} != {g.membership_ocid for g in user.groups or []}
    ):
        raise ValueError("OCI_TEMPORARY_REFERENCES_CHANGED")
    extension = user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
    if (
        extension is None
        or extension.accounts
        or extension.synced_from_app
        or extension.delegated_authentication_target_app
        or any(
            r.app_id != "IDCSAppId" or r.value != targets.role_id or r.admin_role is not True
            for r in extension.app_roles or []
        )
    ):
        raise ValueError("OCI_TEMPORARY_REFERENCES_CHANGED")
    grants = users.client.list_grants(
        filter=f'grantee.value eq "{user.id}" and grantee.type eq "User"',
        count=100,
        attributes="id,grantee,app,entitlement,grantMechanism,domainOcid,tenancyOcid",
        retry_strategy=oci.retry.NoneRetryStrategy(),
    ).data
    if (
        type(grants.total_results) is not int
        or grants.total_results != len(grants.resources or [])
        or grants.total_results >= 100
        or {g.value for g in extension.grants or []} != {g.id for g in grants.resources or []}
    ):
        raise ValueError("OCI_TEMPORARY_REFERENCES_UNVERIFIED")
    for grant in grants.resources or []:
        if (
            grant.grantee.value != user.id
            or grant.grantee.type != "User"
            or grant.app.value != "IDCSAppId"
            or grant.entitlement.attribute_name != "appRoles"
            or grant.entitlement.attribute_value != targets.role_id
            or grant.grant_mechanism
            not in {"GROUP_MEMBERSHIP", "SERVICE_MANAGER_TO_USER", "ADMINISTRATOR_TO_USER"}
            or grant.domain_ocid != scope.domain_ocid
            or grant.tenancy_ocid != scope.tenancy_ocid
        ):
            raise ValueError("OCI_TEMPORARY_REFERENCES_CHANGED")
    # Exact inverse ownership filters hold on a rejected query or nonempty result. Historical
    # creator metadata is not an ownership relation; no unfiltered application inventory is read.
    for method, expression in (
        (
            users.client.list_groups,
            "urn:ietf:params:scim:schemas:oracle:idcs:extension:group:Group:owners.value",
        ),
        (
            users.client.list_users,
            "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:manager.value",
        ),
    ):
        result = method(
            filter=expression + f' eq "{user.id}"',
            count=2,
            attributes="id",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        if type(result.total_results) is not int or result.total_results != 0 or result.resources:
            raise ValueError("OCI_TEMPORARY_REFERENCES_UNVERIFIED")
    for method in (
        users.identity.list_auth_tokens,
        users.identity.list_customer_secret_keys,
        users.identity.list_smtp_credentials,
        users.identity.list_db_credentials,
    ):
        if complete_native(method, user.ocid):
            raise ValueError("OCI_UNMANAGED_TEMPORARY_CREDENTIAL")
    credentials = users.client.list_o_auth2_client_credentials(
        filter=f'user.value eq "{user.id}"',
        count=2,
        attributes="id,user",
        retry_strategy=oci.retry.NoneRetryStrategy(),
    ).data
    if (
        type(credentials.total_results) is not int
        or credentials.total_results != 0
        or credentials.resources
    ):
        raise ValueError("OCI_UNMANAGED_TEMPORARY_CREDENTIAL")
