"""Read-only qualification of the exact activation administrator as the permanent owner."""

from otm.providers.onboarding_access_oci import ChildAccessReceipt, ChildAccessWriter
from otm.providers.onboarding_identity_oci import ChildUserBinding
from otm.providers.owner_transfer_oci import verify_owner_subject


# A redirected welcome address alone never identifies the accountable employee.
def activation_matches(request):
    return (
        request.purpose == "owner"
        and request.owner_profile == "email-1"
        and request.user_name.casefold()
        == request.contact.original_email.casefold()
        == request.contact.effective_email.casefold()
    )


# Recheck the handoff IDs and original mailbox even on permanent-signer verification.
def activation_subject(users, request, handoff, guard):
    if not activation_matches(request) or users.scope != handoff.scope:
        raise ValueError("OCI_ACTIVATION_OWNER_CHANGED")
    subject = ChildUserBinding(
        scope=handoff.scope,
        purpose="owner",
        adopted=True,
        external_id=None,
        user_ocid=handoff.activation_user_ocid,
        scim_id=handoff.activation_scim_id,
        user_name=request.user_name,
    )
    verify_owner_subject(users, subject, guard, primary_email=request.user_name)
    return subject


# Bootstrap discovery already proved the built-in targets. Read each binding once, with
# separate bounded retries. Service-manager and derived user rows are not direct grants.
def observe_activation_owner(users, request, handoff, guard):
    subject = activation_subject(users, request, handoff, guard)
    targets = handoff.administrator_targets
    writer = ChildAccessWriter(users, read_guard=guard)
    result = writer._provider_read(
        users.identity.list_user_group_memberships,
        users.scope.tenancy_ocid,
        user_id=subject.user_ocid,
        group_id=targets.group_ocid,
        limit=2,
    )
    if result.headers.get("opc-next-page") or len(result.data) != 1:
        raise ValueError("OCI_ACTIVATION_GROUP_UNVERIFIED")
    membership = result.data[0]
    if (
        membership.user_id != subject.user_ocid
        or membership.group_id != targets.group_ocid
        or membership.compartment_id != users.scope.tenancy_ocid
        or membership.lifecycle_state != "ACTIVE"
    ):
        raise ValueError("OCI_ACTIVATION_GROUP_UNVERIFIED")
    group = ChildAccessReceipt(
        kind="group", subject=subject, targets=targets, provider_id=membership.id
    )
    result = writer._provider_read(
        users.client.list_grants,
        filter=(
            f'(grantee.value eq "{subject.scim_id}" or grantee.value eq "{targets.group_id}")'
            f' and entitlement.attributeValue eq "{targets.role_id}"'
        ),
        count=100,
        attributes="id,grantee,app,entitlement,grantMechanism,isFulfilled,domainOcid,tenancyOcid,deleteInProgress",
    )
    rows = result.data.resources or ()
    if (
        type(result.data.total_results) is not int
        or result.data.total_results != len(rows)
        or len(rows) > 100
        or result.data.start_index not in (None, 1)
    ):
        raise ValueError("OCI_ACTIVATION_ROLE_UNVERIFIED")
    direct = [r for r in rows if r.grant_mechanism == "ADMINISTRATOR_TO_USER"]
    selected = direct or [r for r in rows if r.grant_mechanism == "ADMINISTRATOR_TO_GROUP"]
    if len(selected) != 1:
        raise ValueError("OCI_ACTIVATION_ROLE_UNVERIFIED")
    role = ChildAccessReceipt(
        kind="role",
        subject=subject,
        targets=targets,
        provider_id=selected[0].id,
        via_administrators=None if direct else True,
    )
    writer._grant(selected[0], role)
    return subject, group, role
