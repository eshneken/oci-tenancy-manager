"""Prove and retire only the exact registered recovery account during replacement."""

import json

import oci
from pydantic import model_validator

from otm.contracts import Contract, Text
from otm.providers.onboarding_access_oci import ChildAccessWriter
from otm.providers.onboarding_identity_oci import USER_EXTENSION, ChildUserBinding
from otm.providers.owner_transfer_oci import (
    prove_owner_access,
    verify_owner_subject,
    verify_root_administration_policy,
)
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.shared_member_retirement_oci import verify_member_absent

ATTRIBUTES = (
    "id,ocid,tenancyOcid,domainOcid,userName,externalId,deleteInProgress,meta,"
    + USER_EXTENSION
    + ":isFederatedUser"
)


# Only a sealed recovery binding and an observed revision can authorize the original user's DELETE.
class RecoveryUserCutover(Contract):
    subject: ChildUserBinding
    # None is reserved for a complete positive absence check; it never authorizes a write.
    revision: Text | None = None

    # Bind the reserved username and reject wildcard or unsafe revision tokens.
    @model_validator(mode="after")
    def exact_subject(self):
        if (
            self.subject.purpose != "recovery"
            or self.subject.user_name != "otm-recovery"
            or self.revision is not None
            and (self.revision == "*" or any(c.isspace() for c in self.revision))
        ):
            raise ValueError("OCI_RECOVERY_CUTOVER_SCOPE_CHANGED")
        return self


# Read the old immutable user ID with its ownership marker; capability drift is allowed here.
def recovery_account_revision(users, subject, guard, *, allow_missing=False):
    if subject.scope != users.scope or subject.purpose != "recovery":
        raise ValueError("OCI_RECOVERY_CUTOVER_SCOPE_CHANGED")

    # Handle a masked 404 as a distinct result that still requires two independent reads.
    def read():
        try:
            return users.client.get_user(
                subject.scim_id, attributes=ATTRIBUTES, retry_strategy=oci.retry.NoneRetryStrategy()
            )
        except oci.exceptions.ServiceError as error:
            if allow_missing and error.status == 404:
                return None
            raise

    response = retry_refresh_read(read, guard)
    if response is None:
        verify_member_absent(users, subject, guard, purpose="recovery")
        return None
    user = response.data
    extension = user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
    if (
        response.status != 200
        or (
            user.id,
            user.ocid,
            user.tenancy_ocid,
            user.domain_ocid,
            user.user_name,
            user.external_id,
        )
        != (
            subject.scim_id,
            subject.user_ocid,
            subject.scope.tenancy_ocid,
            subject.scope.domain_ocid,
            subject.user_name,
            subject.external_id,
        )
        or user.delete_in_progress not in (None, False)
        or extension is None
        or extension.is_federated_user is not False
        or user.meta is None
        or not user.meta.version
    ):
        raise ValueError("OCI_RECOVERY_CUTOVER_BINDING_CHANGED")
    return user.meta.version


# Confirm the fixed username is available without adopting any same-name account.
def require_recovery_name_available(users, guard, *, request_marker=None):
    lookup = 'userName eq "otm-recovery"'
    if request_marker is not None:
        lookup += " or externalId eq " + json.dumps(request_marker)
    response = retry_refresh_read(
        lambda: users.client.list_users(
            filter=lookup,
            count=2,
            attributes="id,ocid,userName,tenancyOcid,domainOcid",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ),
        guard,
    )
    page = response.data
    if (
        response.status != 200
        or type(page.total_results) is not int
        or page.total_results != 0
        or page.resources
        or page.start_index not in (None, 1)
    ):
        raise ValueError("OCI_RECOVERY_NAME_NOT_AVAILABLE")


# An independent active owner must retain both administrator grants before recovery can go offline.
def prove_recovery_cutover(users, old, automation, owner_access, guard, *, scope_verified=False):
    subject, group, role = owner_access
    if (
        old.user_name != "otm-recovery"
        or old.purpose != "recovery"
        or automation.purpose != "automation"
        or not old.scope == users.scope == automation.scope == subject.scope
        or len({old.user_ocid, automation.user_ocid, subject.user_ocid}) != 3
        or len({old.scim_id, automation.scim_id, subject.scim_id}) != 3
    ):
        raise ValueError("OCI_RECOVERY_CUTOVER_SCOPE_CHANGED")
    if not scope_verified:
        users.verify_scope(read_guard=guard)
    verify_owner_subject(users, subject, guard)
    access = ChildAccessWriter(users, read_guard=guard)
    access.verify_targets(group.targets, scope_verified=True)
    prove_owner_access(access, subject, group, role, targets_verified=True)
    verify_root_administration_policy(users.identity, users.scope, guard)
    revision = recovery_account_revision(users, old, guard, allow_missing=True)
    if revision is None:
        require_recovery_name_available(users, guard)
    return RecoveryUserCutover(subject=old, revision=revision)


# Send only after the caller's durable fence confirms password custody and cutover authority.
def retire_recovery_user(users, cutover, guard, before_send, capture):
    cutover = RecoveryUserCutover.model_validate(cutover)
    subject = cutover.subject
    if cutover.revision is None or subject.scope != users.scope:
        raise ValueError("OCI_RECOVERY_CUTOVER_SCOPE_CHANGED")
    users.transport_guard(users.client)
    # As in termination, OCI force-deletes user dependencies and cannot apply the user ETag to
    # those dependencies. Read the exact user revision immediately before committing the fence.
    if recovery_account_revision(users, subject, guard) != cutover.revision:
        raise ValueError("OCI_RECOVERY_CUTOVER_REVISION_CHANGED")
    if before_send() is not True:
        raise ValueError("OCI_RECOVERY_CUTOVER_FENCE_REQUIRED")
    response = users.client.delete_user(
        subject.scim_id, force_delete=True, retry_strategy=oci.retry.NoneRetryStrategy()
    )
    if response.status not in {202, 204} or response.data is not None:
        raise ValueError("OCI_RECOVERY_CUTOVER_DELETE_UNVERIFIED")
    capture(subject.scim_id)


# Acknowledged and uncertain deletes reconcile only via authorized reads; never send a second one.
def verify_recovery_user_retired(users, cutover, guard, *, request_marker=None):
    cutover = RecoveryUserCutover.model_validate(cutover)
    verify_member_absent(users, cutover.subject, guard, purpose="recovery")
    require_recovery_name_available(users, guard, request_marker=request_marker)
