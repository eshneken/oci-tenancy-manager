"""Freeze the exact people and existing account targets for native owner transfer."""

from uuid import uuid4

from pydantic import ValidationError

from otm.organization.review_rules import has_valid_accountability
from otm.storage.organization import OrganizationConflict
from otm.tenancies import owner_access
from otm.tenancies.contracts import FrozenAssociation
from otm.tenancies.import_contracts import AdoptedIdentity, stored_import
from otm.tenancies.member_enrollment_oci import member_enrollment
from otm.tenancies.owner_transfer_source_oci import retained_owner_access


# Resolve one reviewed active owner and an independently eligible, distinct recipient.
def freeze_owner_transfer(connection, state, command, person, child, links):
    recipient_id = command.recipient_person_id
    disposition = command.former_owner_disposition
    if (
        recipient_id == person.id
        or not state.eligible(recipient_id)
        or state.controls[recipient_id]["pending_operation_id"] is not None
        or not has_valid_accountability(state.people[recipient_id], state.config)
    ):
        raise OrganizationConflict("CURRENT_TRANSFER_RECIPIENT_REQUIRED")
    if disposition not in {"keep_member", "remove"}:
        raise OrganizationConflict("FORMER_OWNER_DISPOSITION_REQUIRED")
    if disposition == "keep_member" and child["kind"] != "shared":
        raise OrganizationConflict("RETAIN_MEMBER_REQUIRES_SHARED_TENANCY")
    if child["kind"] == "shared" and not command.confirm_shared:
        raise OrganizationConflict("SHARED_CONFIRMATION_REQUIRED")
    if (
        len(links) != 1
        or links[0]["role"] != "owner"
        or links[0]["status"] != "active"
        or not links[0]["user_ocid"]
    ):
        raise OrganizationConflict("EXACT_PERSONAL_IDENTITY_REQUIRED")
    (former,) = links
    active = state.associations(tenant=child["id"])
    if any(a["id"] != former["id"] and a["user_ocid"] == former["user_ocid"] for a in active):
        raise OrganizationConflict("EXACT_PERSONAL_IDENTITY_REQUIRED")
    recipients = tuple(a for a in active if a["person_id"] == recipient_id)
    recipient = recipients[0] if len(recipients) == 1 else None
    if recipients and (
        recipient is None or recipient["role"] != "member" or recipient["status"] != "active"
    ):
        raise OrganizationConflict("RECIPIENT_IDENTITY_UNVERIFIED")
    domain = owner_access.domain(connection, state.workspace, child["id"])
    scim_id, retained = None, None
    try:
        former_import = (
            stored_import(AdoptedIdentity, former["imported_access"])
            if former.get("imported_access") is not None
            else None
        )
        imported = (
            stored_import(AdoptedIdentity, recipient["imported_access"])
            if recipient and recipient.get("imported_access") is not None
            else None
        )
    except ValidationError:
        raise OrganizationConflict("EXACT_PERSONAL_IDENTITY_REQUIRED") from None
    if imported is not None:
        scim_id = imported.identity.scim_id
    elif recipient:
        if not (recipient["compartment_ocid"] or "").startswith("ocid1.compartment."):
            retained = retained_owner_access(connection, state.workspace, child, recipient)
        if retained:
            binding, _, _ = retained
        else:
            _, binding = member_enrollment(connection, state.workspace, child, recipient)
        if binding.scope.domain_ocid != domain:
            raise OrganizationConflict("RECIPIENT_IDENTITY_UNVERIFIED")
        scim_id = binding.scim_id
    candidate = state.people[recipient_id]
    plan = FrozenAssociation(
        id=former["id"],
        tenancy_id=child["id"],
        tenancy_revision=child["revision"],
        role="owner",
        action="transfer",
        person_id=person.id,
        former_owner_disposition=disposition,
        tenancy_ocid=child["tenancy_ocid"],
        parent_tenancy_ocid=child["parent_tenancy_ocid"],
        recipient_person_id=recipient_id,
        recipient_retained_owner=retained is not None,
        imported_access=former_import,
        recipient_imported_access=imported,
        recipient_display_name=candidate.full_name or candidate.email,
        recipient_association_id=recipient["id"] if recipient else None,
        recipient_user_ocid=recipient["user_ocid"] if recipient else None,
        recipient_compartment_ocid=recipient["compartment_ocid"] if recipient else None,
        recipient_compartment_name=recipient["compartment_name"] if recipient else None,
        recipient_parent_compartment_ocid=recipient["parent_compartment_ocid"]
        if recipient
        else None,
        recipient_scim_id=scim_id,
        recipient_domain_ocid=domain,
        new_association_id=uuid4(),
        owner_administration_required=True,
        user_ocid=former["user_ocid"],
        compartment_ocid=former["compartment_ocid"],
    )
    return plan
