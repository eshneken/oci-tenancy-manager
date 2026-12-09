"""Verify a manually recreated automation account with existing signing custody."""

import json
from copy import copy
from dataclasses import replace
from typing import Annotated

from pydantic import Field, model_validator

from otm.contracts import Contract, Text
from otm.providers.onboarding_access_oci import (
    ChildAccessReceipt,
    ChildAccessWriter,
    ChildAdministratorTargets,
)
from otm.providers.onboarding_identity_oci import USER_ATTRIBUTES, ChildUserBinding
from otm.providers.owner_transfer_oci import verify_root_administration_policy
from otm.providers.presence_details_oci import OciPresenceDetails
from otm.providers.required_user_contracts import UserOcid
from otm.providers.signing_key_rotation import ManagedSigningKey


# Keep provider evidence distinct from the later database cutover and secret version.
class AutomationReplacementProof(Contract):
    prior: ManagedSigningKey
    user: ChildUserBinding
    group: ChildAccessReceipt
    role: ChildAccessReceipt
    root_policy_ocid: Annotated[str, Field(pattern=r"^ocid1\.policy\.")]
    external_id: Text | None

    # A proof cannot transfer signing authority across child, domain or username.
    @model_validator(mode="after")
    def exact_replacement(self):
        target = self.prior.version.target
        if (
            (self.group.kind, self.role.kind) != ("group", "role")
            or self.group.subject != self.user
            or self.role.subject != self.user
            or self.group.targets != self.role.targets
            or self.user.purpose != "automation"
            or self.user.user_name != target.user_name
            or self.user.user_ocid == target.provider_ocid
            or self.user.scim_id == target.scim_resource_id
            or (
                self.user.scope.parent_tenancy_ocid,
                self.user.scope.tenancy_ocid,
                self.user.scope.domain_ocid,
            )
            != (target.parent_tenancy_ocid, target.tenancy_ocid, target.domain_ocid)
            or self.user.external_id != (self.external_id or "manual-replacement")
        ):
            raise ValueError("OCI_AUTOMATION_REPLACEMENT_SCOPE_CHANGED")
        return self


# Refuse a partial SCIM page, even when its visible rows happen to match.
def complete_resources(response, limit):
    rows = response.data.resources or ()
    total = response.data.total_results
    if (
        response.status != 200
        or type(total) is not int
        or total != len(rows)
        or total > limit
        or response.data.start_index not in (None, 1)
    ):
        raise ValueError("OCI_AUTOMATION_REPLACEMENT_INVENTORY_INCOMPLETE")
    return rows


# Prove loss of the old SCIM identity and verify a new one while signed as the replacement.
def verify_automation_replacement(runtime, proof, prior, replacement_ocid: UserOcid, guard):
    target = prior.version.target
    signer = proof.signer
    if replacement_ocid == target.provider_ocid:
        raise ValueError("OCI_AUTOMATION_REPLACEMENT_ACCOUNT_REQUIRED")
    material = runtime.signing.material(prior.version, read_guard=guard)
    candidate_target = target.model_copy(update={"provider_ocid": replacement_ocid})
    candidate_version = material.version.model_copy(update={"target": candidate_target})
    # This candidate signer can read OCI only. Its alternate target is never stored as custody.
    candidate = replace(material, version=candidate_version)
    users = runtime.clients(candidate, proof, read_guard=guard, stable_scope=True)
    reader = OciPresenceDetails(users, runtime.clock, guard, None, None, None)
    fields = dict(count=2, attributes=USER_ATTRIBUTES)
    prior_rows = complete_resources(
        reader.read(
            users.client.list_users,
            filter="id eq " + json.dumps(target.scim_resource_id),
            **fields,
        ),
        1,
    )
    if prior_rows:
        raise ValueError("OCI_AUTOMATION_REPLACEMENT_ORIGINAL_EXISTS")
    rows = complete_resources(
        reader.read(
            users.client.list_users,
            filter="ocid eq " + json.dumps(replacement_ocid),
            **fields,
        ),
        1,
    )
    if len(rows) != 1 or rows[0].ocid != replacement_ocid or rows[0].id == target.scim_resource_id:
        raise ValueError("OCI_AUTOMATION_REPLACEMENT_ACCOUNT_UNVERIFIED")

    actual = rows[0]
    original_marker = actual.external_id
    # The original creator marker cannot identify a manually created account. Reuse the strict
    # onboarding account validator for every other field, with the signed exact OCID above.
    actual = copy(actual)
    actual.external_id = signer.request.marker
    subject = users._binding(actual, signer.request, manual_automation_replacement=True).model_copy(
        update={"external_id": original_marker or "manual-replacement"}
    )

    targets: ChildAdministratorTargets = signer.group.targets
    membership = reader.read(
        users.identity.list_user_group_memberships,
        target.tenancy_ocid,
        user_id=subject.user_ocid,
        group_id=targets.group_ocid,
        limit=2,
    )
    if (
        membership.status != 200
        or membership.headers.get("opc-next-page")
        or not isinstance(membership.data, list)
        or len(membership.data) != 1
    ):
        raise ValueError("OCI_AUTOMATION_REPLACEMENT_GROUP_UNVERIFIED")
    value = membership.data[0]
    if (
        value.user_id != subject.user_ocid
        or value.group_id != targets.group_ocid
        or value.compartment_id != target.tenancy_ocid
        or value.lifecycle_state != "ACTIVE"
    ):
        raise ValueError("OCI_AUTOMATION_REPLACEMENT_GROUP_UNVERIFIED")
    group = ChildAccessReceipt(kind="group", subject=subject, targets=targets, provider_id=value.id)
    grants = complete_resources(
        reader.read(
            users.client.list_grants,
            filter=(
                f'(grantee.value eq "{subject.scim_id}" or grantee.value eq "{targets.group_id}")'
                f' and entitlement.attributeValue eq "{targets.role_id}"'
            ),
            count=100,
            attributes="id,grantee,app,entitlement,grantMechanism,isFulfilled,"
            "domainOcid,tenancyOcid,deleteInProgress",
        ),
        100,
    )
    matching = [
        grant
        for grant in grants
        if grant.grantee is not None
        and (grant.grantee.type, grant.grantee.value)
        in {("User", subject.scim_id), ("Group", targets.group_id)}
        and grant.app is not None
        and grant.app.value == "IDCSAppId"
        and grant.entitlement is not None
        and grant.entitlement.attribute_name == "appRoles"
        and grant.entitlement.attribute_value == targets.role_id
    ]
    direct = [grant for grant in matching if grant.grantee.type == "User"]
    inherited = [grant for grant in matching if grant.grantee.type == "Group"]
    selected = direct or inherited
    if len(selected) != 1 or selected[0].is_fulfilled is not True:
        raise ValueError("OCI_AUTOMATION_REPLACEMENT_ROLE_UNVERIFIED")
    grant = selected[0]
    role = ChildAccessReceipt(
        kind="role",
        subject=subject,
        targets=targets,
        provider_id=grant.id,
        via_administrators=True if grant.grantee.type == "Group" else None,
    )
    ChildAccessWriter(users)._grant(grant, role, acknowledged_create=True)
    root = verify_root_administration_policy(users.identity, users.scope, guard)
    guard()
    return AutomationReplacementProof(
        prior=prior,
        user=subject,
        group=group,
        role=role,
        root_policy_ocid=root,
        external_id=original_marker,
    )
