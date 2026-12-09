"""Resolve a local shared membership to its worker-verified OCI account enrollment."""

from sqlalchemy import select

from otm.providers.onboarding_identity_oci import ChildUserBinding
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import operation, operation_step
from otm.tenancies.onboarding import load_intent


# Only the original worker-verified enrollment may authorize this exact local user for removal.
def member_enrollment(connection, workspace, child, link):
    result = (
        connection.execute(
            select(operation, operation_step.c.inputs)
            .join(
                operation_step,
                (operation_step.c.operation_id == operation.c.id)
                & (operation_step.c.workspace_id == operation.c.workspace_id)
                & (operation_step.c.intent_revision == operation.c.current_intent_revision)
                & (operation_step.c.intent_event_id == operation.c.current_intent_event_id),
            )
            .where(
                operation.c.workspace_id == workspace,
                operation.c.kind == "organization_action",
                operation.c.state == "succeeded",
                operation_step.c.step_key == "apply_lifecycle",
                operation_step.c.state == "verified",
                operation_step.c.effect_knowledge == "known",
                operation_step.c.inputs["binding"]["association_id"].astext == str(link["id"]),
            )
        )
        .mappings()
        .one_or_none()
    )
    if result is None:
        raise OrganizationConflict("EXACT_PERSONAL_IDENTITY_REQUIRED")
    intent = load_intent(connection, result, onboarding_only=False).intent
    binding = ChildUserBinding.model_validate(result["inputs"]["user"]["ack"])
    if (
        intent.action != "join_shared"
        or intent.oci_shared_member
        not in {"workload-1", "compartment-admin-2", "consolidated-admin-3"}
        or intent.pending_tenancy_id != child["id"]
        or intent.pending_association_id != link["id"]
        or intent.target.person_id != link["person_id"]
        or intent.target.tenancy_ocid != child["tenancy_ocid"]
        or link["role"] != "member"
        or link.get("imported_access") is not None
        or binding.purpose != "member"
        or binding.scope.tenancy_ocid != child["tenancy_ocid"]
        or binding.scope.parent_tenancy_ocid != child["parent_tenancy_ocid"]
        or binding.user_ocid != link["user_ocid"]
        or result["inputs"]["binding"]["compartment_ocid"] != link["compartment_ocid"]
    ):
        raise OrganizationConflict("EXACT_PERSONAL_IDENTITY_REQUIRED")
    return result["id"], binding
