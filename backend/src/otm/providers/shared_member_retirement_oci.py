"""Retire a shared member and prove exact child account absence through scoped inventories."""

import oci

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
