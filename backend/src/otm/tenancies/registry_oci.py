"""Register only an independently observed OCI child, initially pending its verified setup."""

import json
from typing import Literal
from uuid import UUID

from sqlalchemy import or_, select, update

from otm.contracts import Contract, Text, UtcInstant
from otm.operations.contracts import canonical_hash
from otm.providers.creation_contracts import ChildBinding
from otm.storage.tables import (
    audit_event,
    operation,
    operation_step,
    org_person,
    org_workspace,
    tenancy,
    tenancy_membership,
)


# An actual work-request-derived child is distinct from admission's reserved local UUIDs.
class OciPendingRegistryEvidence(Contract):
    contract_version: Literal["oci-registry-pending-1"] = "oci-registry-pending-1"
    safe_code: Literal["OCI_CHILD_REGISTERED_PENDING"] = "OCI_CHILD_REGISTERED_PENDING"
    workspace_id: Text
    operation_id: UUID
    intent_event_id: UUID
    creation_event_id: UUID
    tenancy_id: UUID
    association_id: UUID
    person_id: UUID
    baseline_id: UUID
    child: ChildBinding
    registered_at: UtcInstant


# Retain child observation first; a registry failure must never erase its cloud receipt.
class OciPendingRegistry:
    # Reuse current-grant/baseline checks and the anchor/workspace/operation lock order.
    def __init__(self, authority):
        self.authority, self.engine, self.workspace = (
            authority,
            authority.engine,
            authority.workspace,
        )

    # Insert the pending child and owner together; duplicate delivery retains the original rows.
    def run(self, identifier):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            if row["state"] in {"succeeded", "cancelled", "failed"}:
                return
            intent = self.authority._intent(connection, row, writing=False)
            child = intent.oci_import_child
            source_event = row["current_intent_event_id"]
            origin = "import" if child else "create"
            if child is None:
                step = (
                    connection.execute(
                        select(operation_step)
                        .where(
                            operation_step.c.workspace_id == self.workspace,
                            operation_step.c.operation_id == identifier,
                            operation_step.c.intent_revision == row["current_intent_revision"],
                            operation_step.c.step_key == "oci:create_child",
                        )
                        .with_for_update()
                    )
                    .mappings()
                    .one()
                )
                proof = self.authority.step_evidence(connection, step)
                child = proof.child
                source_event = step["evidence_event_id"]
                if (
                    step["state"] != "verified"
                    or step["effect_knowledge"] != "known"
                    or proof.safe_code != "OCI_CREATE_VERIFIED"
                    or child is None
                    or step["intent_event_id"] != row["current_intent_event_id"]
                    or child.request_key != identifier
                    or child.observed_name != intent.name
                    or child.parent_tenancy_ocid != intent.parent_tenancy_ocid
                    or child.organization_id != intent.organization_id
                ):
                    raise ValueError("OCI_REGISTRY_CHILD_UNVERIFIED")
            control = (
                connection.execute(
                    select(org_person)
                    .where(
                        org_person.c.workspace_id == self.workspace,
                        org_person.c.id == intent.target.person_id,
                    )
                    .with_for_update()
                )
                .mappings()
                .one()
            )
            if control["pending_operation_id"] != identifier:
                raise ValueError("OCI_REGISTRY_OWNER_RESERVATION_CHANGED")
            existing = (
                connection.execute(
                    select(tenancy)
                    .where(
                        tenancy.c.workspace_id == self.workspace,
                        or_(
                            tenancy.c.id == intent.pending_tenancy_id,
                            tenancy.c.tenancy_ocid == child.tenancy_ocid,
                        ),
                    )
                    .with_for_update()
                )
                .mappings()
                .all()
            )
            members = (
                connection.execute(
                    select(tenancy_membership).where(
                        tenancy_membership.c.workspace_id == self.workspace,
                        tenancy_membership.c.id == intent.pending_association_id,
                    )
                )
                .mappings()
                .all()
            )
            if existing:
                if (
                    len(existing) != 1
                    or len(members) != 1
                    or existing[0]["id"] != intent.pending_tenancy_id
                    or existing[0]["tenancy_ocid"] != child.tenancy_ocid
                    or existing[0]["provider_mode"] != "oci"
                    or existing[0]["operation_id"] != identifier
                    or existing[0]["last_operation_id"] != identifier
                    or existing[0]["status"] != "pending"
                    or existing[0]["origin"] != origin
                    or existing[0]["kind"] != intent.tenancy_kind
                    or existing[0]["name"] != child.observed_name
                    or existing[0]["home_region"] != child.requested_home_region
                    or existing[0]["parent_tenancy_ocid"] != child.parent_tenancy_ocid
                    or existing[0]["organization_id"] != child.organization_id
                    or existing[0]["baseline_version_id"] != intent.baseline.id
                    or members[0]["tenancy_id"] != intent.pending_tenancy_id
                    or members[0]["person_id"] != intent.target.person_id
                    or members[0]["operation_id"] != identifier
                    or members[0]["role"] != "owner"
                    or members[0]["status"] != "pending"
                    or members[0]["user_ocid"] is not None
                    or members[0]["compartment_ocid"] is not None
                ):
                    raise ValueError("OCI_REGISTRY_CONFLICT")
                event = (
                    connection.execute(
                        select(audit_event).where(
                            audit_event.c.workspace_id == self.workspace,
                            audit_event.c.operation_id == identifier,
                            audit_event.c.kind == "onboarding_outcome",
                            audit_event.c.contract_version == "oci-registry-pending-1",
                        )
                    )
                    .mappings()
                    .one()
                )
                original = OciPendingRegistryEvidence.model_validate_json(json.dumps(event["data"]))
                if (
                    canonical_hash(event["data"]) != event["data_hash"]
                    or event["actor_subject"] != "otm-worker:oci-onboarding"
                    or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
                    or original.child != child
                    or original.workspace_id != self.workspace
                    or original.operation_id != identifier
                    or original.intent_event_id != row["current_intent_event_id"]
                    or original.creation_event_id != source_event
                    or original.tenancy_id != intent.pending_tenancy_id
                    or original.association_id != intent.pending_association_id
                    or original.person_id != intent.target.person_id
                    or original.baseline_id != intent.baseline.id
                    or existing[0]["created_at"] != original.registered_at
                ):
                    raise ValueError("OCI_REGISTRY_SOURCE_CHANGED")
                self.resume_handoff(
                    connection, row, imported=True
                ) if origin == "import" else self.resume_handoff(connection, row)
                return existing[0]["id"]
            if members:
                raise ValueError("OCI_REGISTRY_CONFLICT")
            at = self.authority.clock()
            evidence = OciPendingRegistryEvidence(
                workspace_id=self.workspace,
                operation_id=identifier,
                intent_event_id=row["current_intent_event_id"],
                creation_event_id=source_event,
                tenancy_id=intent.pending_tenancy_id,
                association_id=intent.pending_association_id,
                person_id=intent.target.person_id,
                baseline_id=intent.baseline.id,
                child=child,
                registered_at=at,
            )
            self.authority._audit(connection, row, evidence)
            connection.execute(
                tenancy.insert().values(
                    id=intent.pending_tenancy_id,
                    workspace_id=self.workspace,
                    name=child.observed_name,
                    tenancy_ocid=child.tenancy_ocid,
                    parent_tenancy_ocid=child.parent_tenancy_ocid,
                    organization_id=child.organization_id,
                    home_region=child.requested_home_region,
                    kind=intent.tenancy_kind,
                    status="pending",
                    provider_mode="oci",
                    origin=origin,
                    revision=1,
                    operation_id=identifier,
                    last_operation_id=identifier,
                    baseline_version_id=intent.baseline.id,
                    created_at=at,
                    updated_at=at,
                )
            )
            connection.execute(
                tenancy_membership.insert().values(
                    id=intent.pending_association_id,
                    workspace_id=self.workspace,
                    tenancy_id=intent.pending_tenancy_id,
                    person_id=intent.target.person_id,
                    role="owner",
                    status="pending",
                    user_ocid=None,
                    operation_id=identifier,
                    compartment_name="Root compartment",
                    revision=1,
                    created_at=at,
                    updated_at=at,
                )
            )
            connection.execute(
                update(org_workspace)
                .where(org_workspace.c.id == self.workspace)
                .values(registry_revision=org_workspace.c.registry_revision + 1)
            )
            self.resume_handoff(
                connection, row, imported=True
            ) if origin == "import" else self.resume_handoff(connection, row)
            return intent.pending_tenancy_id

    # Verified registration resolves earlier creation-observation or registry holds atomically.
    # Both first registration and exact replay authenticate the child, reservation and source audit.
    def resume_handoff(self, connection, row, *, imported=False):
        if row.get("wait_reason") in {"oci_registry", "oci_creation"} or (
            imported and row["stage"] == "OCI credential custody verified"
        ):
            connection.execute(
                update(operation)
                .where(operation.c.workspace_id == self.workspace, operation.c.id == row["id"])
                .values(
                    state="waiting",
                    stage="Set up bootstrap access"
                    if imported
                    else "Activate tenancy and set up bootstrap access",
                    wait_reason="onboarding_handoff",
                    effect_knowledge="known",
                    updated_at=self.authority.clock(),
                    revision=operation.c.revision + 1,
                )
            )
        notifications = getattr(self.authority, "notifications", None)
        if notifications is not None and (
            row.get("wait_reason") in {"oci_registry", "oci_creation", "onboarding_handoff"}
            or imported
            and row["stage"] == "OCI credential custody verified"
        ):
            notifications.stage_operation(connection, row, self.authority.clock())
