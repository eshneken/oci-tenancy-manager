"""Retire a shared member and prove exact child account absence through scoped inventories."""

import oci

from otm.providers.onboarding_identity_oci import ChildUserBinding
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.retirement_references_oci import REFERENCE_ATTRIBUTES, USER_EXTENSION

_ATTRIBUTES = (
    REFERENCE_ATTRIBUTES + ",externalId,userName,meta," + USER_EXTENSION + ":isFederatedUser"
)


# Inspect the original account and reject externally reassigned or protected directory identities.
def require_member_identity(users, binding, guard, *, purpose="member"):
    if (
        binding.scope != users.scope
        or binding.purpose != purpose
        or purpose not in {"owner", "member"}
    ):
        raise ValueError("OCI_MEMBER_RETIREMENT_SCOPE_CHANGED")

    # Read only the original SCIM ID. A same-name account cannot stand in for this binding.
    def read():
        response = users.client.get_user(
            binding.scim_id, attributes=_ATTRIBUTES, retry_strategy=oci.retry.NoneRetryStrategy()
        )
        user = response.data
        etag = response.headers.get("etag") or (user.meta.version if user.meta else None)
        extension = user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
        if (
            not isinstance(etag, str)
            or not etag
            or user.id != binding.scim_id
            or user.ocid != binding.user_ocid
            or user.tenancy_ocid != binding.scope.tenancy_ocid
            or user.domain_ocid != binding.scope.domain_ocid
            or user.user_name != binding.user_name
            or user.external_id != binding.external_id
            or user.delete_in_progress not in (None, False)
            or extension is None
            or extension.is_federated_user is not False
            or extension.accounts
            or extension.synced_from_app
            or extension.delegated_authentication_target_app
            or extension.app_roles
            or extension.grants
            or user.groups
        ):
            raise ValueError("OCI_MEMBER_RETIREMENT_BINDING_CHANGED")

        return etag

    return retry_refresh_read(read, guard)


# The confirmed operation can send one delete, with its durable fence immediately before egress.
def delete_member_identity(users, binding, etag, fence, capture, *, purpose="member"):
    if (
        binding.scope != users.scope
        or binding.purpose != purpose
        or purpose not in {"owner", "member"}
    ):
        raise ValueError("OCI_MEMBER_RETIREMENT_SCOPE_CHANGED")
    if not isinstance(etag, str) or not etag:
        raise ValueError("OCI_MEMBER_RETIREMENT_BINDING_CHANGED")
    users.transport_guard(users.client)
    fence()
    users.client.delete_user(
        binding.scim_id,
        if_match=etag,
        force_delete=False,
        retry_strategy=oci.retry.NoneRetryStrategy(),
    )
    capture(binding.scim_id)


# Require both an immutable native lookup and a positive, scoped SCIM inventory.
def verify_member_absent(users, binding, guard, *, purpose="member"):
    if (
        binding.scope != users.scope
        or binding.purpose != purpose
        or purpose not in {"owner", "member", "recovery"}
        or purpose == "recovery"
        and binding.user_name != "otm-recovery"
    ):
        raise ValueError("OCI_MEMBER_RETIREMENT_SCOPE_CHANGED")
    scope = binding.scope

    # A native 404 is accepted only alongside the separate positive scoped SCIM inventory.
    def native():
        try:
            entry = users.identity.get_user(
                binding.user_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
        except oci.exceptions.ServiceError as error:
            if error.status == 404:
                return
            raise
        if entry.id != binding.user_ocid or entry.compartment_id != scope.tenancy_ocid:
            raise ValueError("OCI_MEMBER_ABSENCE_UNVERIFIED")
        raise ValueError("OCI_SHARED_MEMBER_ABSENCE_PENDING")

    # A filtered SCIM inventory must return an exact singleton or a complete empty result.
    def directory():
        response = users.client.list_users(
            filter=f'id eq "{binding.scim_id}"',
            count=2,
            attributes="id,ocid,domainOcid,tenancyOcid",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        data = response.data
        resources = data.resources or ()
        if (
            (
                purpose == "recovery"
                and (response.status != 200 or data.start_index not in (None, 1))
            )
            or type(data.total_results) is not int
            or data.total_results != len(resources)
            or len(resources) > 1
        ):
            raise ValueError("OCI_MEMBER_ABSENCE_UNVERIFIED")
        for entry in resources:
            if (
                entry.id != binding.scim_id
                or entry.ocid != binding.user_ocid
                or entry.domain_ocid != scope.domain_ocid
                or entry.tenancy_ocid != scope.tenancy_ocid
            ):
                raise ValueError("OCI_MEMBER_ABSENCE_UNVERIFIED")
            raise ValueError("OCI_SHARED_MEMBER_ABSENCE_PENDING")

    retry_refresh_read(native, guard)
    retry_refresh_read(directory, guard)


# Re-read the exact adopted child account before granting rights or deleting its user record.
def adopted_member_identity(users, access, protected, guard, *, purpose):
    selected = access.identity
    if (
        access.domain_ocid != users.scope.domain_ocid
        or selected.user_name.casefold() in {"otm-automation", "otm-recovery"}
        or any(
            selected.user_ocid == x.user_ocid or selected.scim_id == x.scim_id for x in protected
        )
    ):
        raise ValueError("OCI_MEMBER_RETIREMENT_SCOPE_CHANGED")

    # A completed GET must prove the immutable local user and a usable non-federated profile.
    def read():
        response = users.client.get_user(
            selected.scim_id,
            attributes="id,ocid,tenancyOcid,domainOcid,userName,externalId,active,deleteInProgress,"
            + USER_EXTENSION
            + ":isFederatedUser",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        value = response.data
        extension = value.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
        if (
            value.id != selected.scim_id
            or value.ocid != selected.user_ocid
            or value.user_name != selected.user_name
            or value.tenancy_ocid != users.scope.tenancy_ocid
            or value.domain_ocid != access.domain_ocid
            or value.active is not True
            or value.delete_in_progress not in (None, False)
            or extension is None
            or extension.is_federated_user is not False
        ):
            raise ValueError("OCI_MEMBER_RETIREMENT_BINDING_CHANGED")
        return ChildUserBinding(
            scope=users.scope,
            purpose=purpose,
            scim_id=value.id,
            user_ocid=value.ocid,
            user_name=value.user_name,
            external_id=value.external_id,
            adopted=True,
        )

    return retry_refresh_read(read, guard)


# Cascade only the confirmed user's references. OCI applies a supplied ETag to those references too.
def retire_adopted_member(users, access, protected, receipts, guard, fence, capture, *, purpose):
    expected = access.identity
    if receipts is None:
        subject = adopted_member_identity(users, access, protected, guard, purpose=purpose)
        users.transport_guard(users.client)
        fence()
        result = users.client.delete_user(
            subject.scim_id, force_delete=True, retry_strategy=oci.retry.NoneRetryStrategy()
        )
        if result.status not in {202, 204}:
            raise ValueError("OCI_MEMBER_RETIREMENT_UNVERIFIED")
        capture(subject.scim_id)
    else:
        if receipts.get("ack", expected.scim_id) != expected.scim_id:
            raise ValueError("OCI_MEMBER_RETIREMENT_BINDING_CHANGED")
        subject = ChildUserBinding(
            scope=users.scope,
            purpose=purpose,
            scim_id=expected.scim_id,
            user_ocid=expected.user_ocid,
            user_name=expected.user_name,
            external_id=None,
            adopted=True,
        )
    verify_member_absent(users, subject, guard, purpose=purpose)
    if receipts == {"sent": True}:
        capture(subject.scim_id)
    return subject
