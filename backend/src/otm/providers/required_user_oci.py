"""Read exactly the two registered accounts in one verified child domain."""

import re
from uuid import uuid4

import oci

from otm.providers.read_backoff_oci import retry_read, retry_refresh_read
from otm.providers.required_user_contracts import ObservedRequiredUser, RequiredUserObservation


# A check shares one verified endpoint and signer; each account GET has its own retry boundary.
class OciRequiredUserInspection:
    # Accept only the worker's frozen subjects and the one claimed read context.
    def __init__(self, users, subjects, context, clock, guard, *, detail_reader=None):
        self.users, self.subjects, self.context = users, subjects, context
        self.clock, self.guard = clock, guard
        self.detail_reader = detail_reader

    # Additional observations must belong to the same ordered subjects and claim.
    def details(self, commands):
        if (
            self.detail_reader is None
            or tuple(command.target for command in commands) != self.subjects
            or any(command.context != self.context for command in commands)
        ):
            return None, None, None, None
        return self.detail_reader.inspect(commands)

    # Confirm exact identity or verify authorization and absence through both provider surfaces.
    def inspect(self, command):
        target = command.target
        scope = self.users.scope
        if (
            command.context != self.context
            or target not in self.subjects
            or (target.parent_tenancy_ocid, target.tenancy_ocid, target.domain_ocid)
            != (scope.parent_tenancy_ocid, scope.tenancy_ocid, scope.domain_ocid)
        ):
            raise ValueError("OCI_PRESENCE_SUBJECT_CHANGED")

        # A 404 opens a separate scoped inventory check. A denial stops immediately.
        def read_user():
            try:
                value = self.users.client.get_user(
                    target.scim_resource_id,
                    attributes="id,ocid,tenancyOcid,domainOcid,userName",
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
            except oci.exceptions.ServiceError as error:
                if error.status == 404 and target.purpose == "recovery":
                    return None
                if error.status in {401, 403, 404}:
                    raise ValueError("OCI_PRESENCE_READ_UNVERIFIED") from None
                raise
            if value is None:
                raise ValueError("OCI_PRESENCE_READ_UNVERIFIED")
            return value

        user = retry_read(read_user, guard=self.guard, delays=(1, 2, 4))
        if user is None:
            self.require_missing(target)
        elif (user.id, user.ocid, user.tenancy_ocid, user.domain_ocid, user.user_name) != (
            target.scim_resource_id,
            target.provider_ocid,
            target.tenancy_ocid,
            target.domain_ocid,
            target.user_name,
        ):
            raise ValueError("OCI_PRESENCE_SUBJECT_CHANGED")
        return RequiredUserObservation(
            context=command.context,
            target=target,
            captured_at=self.clock(),
            read_id=uuid4(),
            checked_domain_ocid=target.domain_ocid,
            checked_scim_resource_id=target.scim_resource_id,
            state="present" if user is not None else "missing",
            safe_code="USER_PRESENT" if user is not None else "USER_MISSING",
            authorized=True,
            complete=True,
            observed=None
            if user is None
            else ObservedRequiredUser(
                domain_ocid=user.domain_ocid,
                scim_resource_id=user.id,
                provider_ocid=user.ocid,
                user_name=target.user_name,
            ),
        )

    # A native 404 alone is ambiguous. A successful exact SCIM inventory must also be empty.
    def require_missing(self, target):
        if re.fullmatch(r"[a-f0-9]{32}", target.scim_resource_id) is None:
            raise ValueError("OCI_PRESENCE_SUBJECT_CHANGED")

        # Use the same home-region child signer and treat any returned subject as inconclusive.
        def native():
            try:
                self.users.identity.get_user(
                    target.provider_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
                )
            except oci.exceptions.ServiceError as error:
                if error.status == 404:
                    return
                raise
            raise ValueError("OCI_PRESENCE_ABSENCE_UNVERIFIED")

        retry_refresh_read(native, self.guard)
        response = retry_refresh_read(
            lambda: self.users.client.list_users(
                filter=f'id eq "{target.scim_resource_id}"',
                count=2,
                attributes="id,ocid,domainOcid,tenancyOcid",
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ),
            self.guard,
        )
        page = response.data
        if (
            response.status != 200
            or type(page.total_results) is not int
            or page.total_results != 0
            or page.resources
            or page.start_index not in (None, 1)
        ):
            raise ValueError("OCI_PRESENCE_ABSENCE_UNVERIFIED")
