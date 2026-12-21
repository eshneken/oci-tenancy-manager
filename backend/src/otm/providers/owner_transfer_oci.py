"""Apply and independently prove a tenant-owner grant in the exact registered child."""

import oci

from otm.providers.onboarding_access_oci import ChildAccessReceipt
from otm.providers.onboarding_identity_oci import USER_EXTENSION
from otm.providers.read_backoff_oci import retry_refresh_read

_TENANT_ADMIN_POLICY = "Tenant Admin Policy"
_TENANT_ADMIN_STATEMENT = "allow group administrators to manage all-resources in tenancy"
_OWNER_ATTRIBUTES = (
    "id,ocid,tenancyOcid,domainOcid,userName,externalId,active,deleteInProgress,"
    + (USER_EXTENSION + ":isFederatedUser")
)


# A disabled, federated, substituted or renamed account must never receive administrator access.
def verify_owner_subject(users, subject, guard, *, primary_email=None):
    if subject.scope != users.scope or subject.purpose not in {"owner", "member"}:
        raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")

    # Obtain current identity facts using the immutable SCIM ID from approved enrollment.
    def read():
        user = users.client.get_user(
            subject.scim_id,
            attributes=_OWNER_ATTRIBUTES + (",emails" if primary_email else ""),
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        extension = user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
        if (
            user.id != subject.scim_id
            or user.ocid != subject.user_ocid
            or user.domain_ocid != subject.scope.domain_ocid
            or user.tenancy_ocid != subject.scope.tenancy_ocid
            or user.user_name != subject.user_name
            or (
                primary_email is not None
                and [e.value.casefold() for e in user.emails or () if e.primary is True]
                != [primary_email.casefold()]
            )
            or user.external_id != subject.external_id
            or user.active is not True
            or user.delete_in_progress not in (False, None)
            or extension is None
            or extension.is_federated_user is not False
        ):
            raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")

    retry_refresh_read(read, guard)


# Prove tenancy-wide resource access comes from the active, unconditional seeded root policy.
def verify_root_administration_policy(identity, scope, guard):
    # A named bounded list independently confirms the existing exact policy on a first transfer.
    def read():
        response = identity.list_policies(
            scope.tenancy_ocid,
            name=_TENANT_ADMIN_POLICY,
            limit=2,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        if response.headers.get("opc-next-page") or len(response.data) != 1:
            raise ValueError("OCI_OWNER_TRANSFER_ROOT_POLICY_UNVERIFIED")
        policy = response.data[0]
        if (
            policy.name != _TENANT_ADMIN_POLICY
            or policy.compartment_id != scope.tenancy_ocid
            or policy.lifecycle_state != "ACTIVE"
            or not policy.id.startswith("ocid1.policy.")
            or tuple(" ".join(statement.lower().split()) for statement in policy.statements)
            != (_TENANT_ADMIN_STATEMENT,)
        ):
            raise ValueError("OCI_OWNER_TRANSFER_ROOT_POLICY_UNVERIFIED")
        return policy.id

    return retry_refresh_read(read, guard)


# Both direct assignments must independently read back in the default identity domain.
def prove_owner_access(
    writer, subject, group, role, *, acknowledged_create=False, targets_verified=False
):
    group, role = (ChildAccessReceipt.model_validate(receipt) for receipt in (group, role))
    if (
        group.subject != subject
        or role.subject != subject
        or group.targets != role.targets
        or (group.kind, role.kind) != ("group", "role")
    ):
        raise ValueError("OCI_OWNER_TRANSFER_PROOF_CHANGED")
    # verify_targets cross-checks the built-in default-domain Administrators group as well as
    # the Identity Domain Administrator role on IDCSAppId. OCI's seeded policy gives this group
    # manage all-resources in tenancy. The two grants are independent and neither implies the other.
    if not targets_verified:
        writer.verify_targets(group.targets)
    writer._read_direct_assignment(group, acknowledged_create=acknowledged_create)
    writer._read_direct_assignment(role, acknowledged_create=acknowledged_create)


# Only the former owner's recorded direct assignments may be revoked, never shared policy or roles.
def revoke_owner_assignment(writer, receipt, guard, fence, capture):
    receipt = ChildAccessReceipt.model_validate(receipt)
    if (
        receipt.via_administrators
        or receipt.subject.purpose not in {"owner", "member"}
        or receipt.subject.scope != writer.scope
        or receipt.kind not in {"group", "role"}
    ):
        raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
    if receipt.kind == "group":
        identity = writer.identity

        # A native membership ID is immutable. OCI can omit an ETag on this read.
        def read_membership():
            response = identity.get_user_group_membership(
                receipt.provider_id, retry_strategy=oci.retry.NoneRetryStrategy()
            )
            value = response.data
            if (
                value.id != receipt.provider_id
                or value.user_id != receipt.subject.user_ocid
                or value.group_id != receipt.targets.group_ocid
                or value.compartment_id != writer.scope.tenancy_ocid
                or value.lifecycle_state != "ACTIVE"
            ):
                raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
            return response.headers.get("etag")

        etag = retry_refresh_read(read_membership, guard)
        writer.users.transport_guard(identity)
        fence()
        identity.remove_user_from_group(
            receipt.provider_id,
            retry_strategy=oci.retry.NoneRetryStrategy(),
            **({"if_match": etag} if etag else {}),
        )
    else:
        client = writer.client

        # Bind the exact direct assignment. A SCIM meta.version is not an HTTP ETag,
        # and forwarding it as If-Match can break the provider's app-role membership update.
        def read_grant():
            response = client.get_grant(
                receipt.provider_id, retry_strategy=oci.retry.NoneRetryStrategy()
            )
            writer._grant(response.data, receipt)
            etag = response.headers.get("etag")
            if etag is not None and (not isinstance(etag, str) or not etag.strip()):
                raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
            return etag

        etag = retry_refresh_read(read_grant, guard)
        writer.users.transport_guard(client)
        fence()
        client.delete_grant(
            receipt.provider_id,
            force_delete=False,
            retry_strategy=oci.retry.NoneRetryStrategy(),
            **({"if_match": etag} if etag else {}),
        )
    capture(receipt.provider_id)


# Empty authorized lists, scoped to immutable user IDs, prove old assignments are no longer active.
def verify_owner_assignments_absent(writer, subject, group, role, guard):
    scope = writer.scope
    if (
        scope != subject.scope
        or subject.purpose not in {"owner", "member"}
        or group.subject != subject
        or role.subject != subject
        or (group.kind, role.kind) != ("group", "role")
        or group.targets != role.targets
    ):
        raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")

    # Foreign native relationships stop retirement; the known old group can still be propagating.
    def native():
        response = writer.identity.list_user_group_memberships(
            scope.tenancy_ocid,
            user_id=subject.user_ocid,
            limit=2,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        if response.headers.get("opc-next-page") or len(response.data) > 1:
            raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
        for membership in response.data:
            if (
                membership.id != group.provider_id
                or membership.group_id != group.targets.group_ocid
                or membership.user_id != subject.user_ocid
                or membership.compartment_id != scope.tenancy_ocid
            ):
                raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
            raise ValueError("OCI_OWNER_TRANSFER_REVOCATION_PENDING")

    # Require a successful and complete grant result. Authorization errors cannot prove absence.
    def directory():
        grants = writer.client.list_grants(
            filter=f'grantee.value eq "{subject.scim_id}" and grantee.type eq "User"',
            count=2,
            attributes="id,grantee,tenancyOcid,domainOcid",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        resources = grants.resources or ()
        if (
            type(grants.total_results) is not int
            or grants.total_results != len(resources)
            or len(resources) > 1
        ):
            raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
        for grant in resources:
            if (
                grant.id != role.provider_id
                or grant.grantee is None
                or grant.grantee.value != subject.scim_id
                or grant.domain_ocid != scope.domain_ocid
                or grant.tenancy_ocid != scope.tenancy_ocid
            ):
                raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
            raise ValueError("OCI_OWNER_TRANSFER_REVOCATION_PENDING")

    retry_refresh_read(native, guard)
    retry_refresh_read(directory, guard)


# Reuse a positively observed built-in assignment before attempting to create a duplicate grant.
def existing_adopted_administrator_grant(writer, subject, targets, kind, guard):
    if not subject.adopted or subject.scope != writer.scope or targets.scope != writer.scope:
        raise ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")
    if kind == "group":
        # One complete list scoped to both immutable targets is enough to identify membership.
        def membership():
            result = writer.identity.list_user_group_memberships(
                writer.scope.tenancy_ocid,
                user_id=subject.user_ocid,
                group_id=targets.group_ocid,
                limit=2,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            if result.headers.get("opc-next-page") or len(result.data) > 1:
                raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
            return result.data[0].id if result.data else None

        identifier = retry_refresh_read(membership, guard)
        return (
            ChildAccessReceipt(kind=kind, subject=subject, targets=targets, provider_id=identifier)
            if identifier
            else None
        )

    # Bind the exact AppRole and grantee; unrelated application roles remain untouched.
    def role(grantee_type, grantee_id):
        response = writer.client.list_grants(
            filter=(
                f'grantee.value eq "{grantee_id}" and grantee.type eq "{grantee_type}" '
                'and app.value eq "IDCSAppId" '
                f'and entitlement.attributeValue eq "{targets.role_id}"'
            ),
            count=2,
            attributes="id",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        resources = response.resources or ()
        if (
            type(response.total_results) is not int
            or response.total_results != len(resources)
            or len(resources) > 1
        ):
            raise ValueError("OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED")
        return resources[0].id if resources else None

    identifier = retry_refresh_read(lambda: role("User", subject.scim_id), guard)
    if identifier:
        return ChildAccessReceipt(
            kind=kind, subject=subject, targets=targets, provider_id=identifier
        )
    identifier = retry_refresh_read(lambda: role("Group", targets.group_id), guard)
    return (
        ChildAccessReceipt(
            kind=kind,
            subject=subject,
            targets=targets,
            provider_id=identifier,
            via_administrators=True,
        )
        if identifier
        else None
    )
