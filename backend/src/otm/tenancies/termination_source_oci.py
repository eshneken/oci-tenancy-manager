"""Authenticate OCI creation or completed import lineage before termination."""

import json

from sqlalchemy import and_, func, select

from otm.operations.contracts import canonical_hash
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import audit_event, operation, operation_step, user_presence_connection
from otm.tenancies.creation_contracts import OciCreationEvidence
from otm.tenancies.registry_oci import OciPendingRegistryEvidence


# Scope derives from the recorded child and trusted Organizations policy, never a display name.
def require_registered_child(connection, workspace, child, policy):
    if (
        policy.workspace_id != workspace
        or child["workspace_id"] != workspace
        or child["provider_mode"] != "oci"
        or child["origin"] not in {"create", "import"}
        or child["organization_id"] != policy.organization_id
        or child["parent_tenancy_ocid"] != policy.parent_tenancy_ocid
        or child["tenancy_ocid"] == policy.parent_tenancy_ocid
        or child["tenancy_ocid"].startswith("ocid1.tenancy.oc1..otmsim")
    ):
        raise OrganizationConflict("REGISTERED_CHILD_REQUIRED")
    if child["origin"] == "import":
        # The same sealed import evidence gates both worker dispatch and the database transition.
        source = connection.scalar(
            select(func.public.otm_termination_import_source(workspace, child["id"]))
        )
        if source is None:
            raise OrganizationConflict("REGISTERED_CHILD_REQUIRED")
        return source
    return _created_source(connection, workspace, child)


# Keep creation receipts tied to the original request and pending registry observation.
def _created_source(connection, workspace, child):
    registry = audit_event.alias("termination_registry")
    creation = audit_event.alias("termination_creation")
    record = (
        connection.execute(
            select(
                operation.c.id.label("source_operation"),
                registry.c.data.label("registry"),
                registry.c.data_hash.label("registry_hash"),
                creation.c.id.label("creation_event"),
                creation.c.data.label("creation"),
                creation.c.data_hash.label("creation_hash"),
            )
            .select_from(user_presence_connection)
            .join(
                operation,
                and_(
                    operation.c.workspace_id == user_presence_connection.c.workspace_id,
                    operation.c.id == user_presence_connection.c.created_operation_id,
                ),
            )
            .join(
                operation_step,
                and_(
                    operation_step.c.workspace_id == operation.c.workspace_id,
                    operation_step.c.operation_id == operation.c.id,
                    operation_step.c.intent_event_id == operation.c.current_intent_event_id,
                    operation_step.c.intent_revision == operation.c.current_intent_revision,
                ),
            )
            .join(
                creation,
                and_(
                    creation.c.workspace_id == operation.c.workspace_id,
                    creation.c.operation_id == operation.c.id,
                    creation.c.id == operation_step.c.evidence_event_id,
                ),
            )
            .join(
                registry,
                and_(
                    registry.c.workspace_id == operation.c.workspace_id,
                    registry.c.operation_id == operation.c.id,
                ),
            )
            .where(
                user_presence_connection.c.workspace_id == workspace,
                user_presence_connection.c.tenancy_id == child["id"],
                user_presence_connection.c.provider_mode == "oci",
                user_presence_connection.c.contract_version == "oci-managed-connection-1",
                user_presence_connection.c.state == "active",
                operation.c.kind == "organization_action",
                operation.c.state == "succeeded",
                operation_step.c.step_key == "oci:create_child",
                operation_step.c.state == "verified",
                operation_step.c.effect_knowledge == "known",
                registry.c.kind == "onboarding_outcome",
                registry.c.contract_version == "oci-registry-pending-1",
                registry.c.actor_subject == "otm-worker:oci-onboarding",
                creation.c.kind == "onboarding_outcome",
                creation.c.contract_version == "oci-creation-1",
                creation.c.actor_subject == "otm-worker:oci-onboarding",
            )
        )
        .mappings()
        .one_or_none()
    )
    if record is None or any(
        canonical_hash(record[field]) != record[field + "_hash"]
        for field in ("registry", "creation")
    ):
        raise OrganizationConflict("REGISTERED_CHILD_REQUIRED")
    original = OciPendingRegistryEvidence.model_validate_json(json.dumps(record["registry"]))
    evidence = OciCreationEvidence.model_validate_json(json.dumps(record["creation"]))
    if (
        evidence.safe_code != "OCI_CREATE_VERIFIED"
        or evidence.child != original.child
        or original.workspace_id != workspace
        or original.operation_id != record["source_operation"]
        or original.operation_id != evidence.request_key
        or original.creation_event_id != record["creation_event"]
        or original.tenancy_id != child["id"]
        or original.child.tenancy_ocid != child["tenancy_ocid"]
        or original.child.parent_tenancy_ocid != child["parent_tenancy_ocid"]
        or original.child.organization_id != child["organization_id"]
        or original.child.requested_home_region != child["home_region"]
        or original.registered_at != child["created_at"]
    ):
        raise OrganizationConflict("REGISTERED_CHILD_REQUIRED")
    return original.operation_id
