"""Resolve worker-verified account and administrator receipts for a current OCI owner."""

import json

from sqlalchemy import select

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_access_oci import ChildAccessReceipt
from otm.providers.onboarding_identity_oci import ChildUserBinding
from otm.storage.tables import audit_event
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence


# Original setup evidence stays immutable and can identify only the registered child's exact owner.
def original_owner_access(connection, genesis, link):
    expected = {"oci:user:owner", "oci:access:owner:group", "oci:access:owner:role"}
    workspace = genesis.required_users.workspace_id
    results = connection.execute(
        select(audit_event).where(
            audit_event.c.workspace_id == workspace,
            audit_event.c.operation_id == genesis.operation_id,
            audit_event.c.id.in_(genesis.source_event_ids),
            audit_event.c.kind == "onboarding_outcome",
            audit_event.c.contract_version == "oci-setup-1",
            audit_event.c.data["plan"]["step_key"].astext.in_(expected),
        )
    ).mappings()
    receipts = {}
    for event in results:
        proof = ChildSetupEvidence.model_validate_json(json.dumps(event["data"]))
        key = proof.plan.step_key
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["actor_subject"] != "otm-worker:oci-onboarding"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
            or proof.operation_id != genesis.operation_id
            or proof.safe_code != "OCI_SETUP_VERIFIED"
            or key in receipts
        ):
            raise ValueError("OCI_TRANSFER_OWNER_EVIDENCE_CHANGED")
        receipts[key] = proof.receipt
    if receipts.keys() != expected:
        raise ValueError("OCI_TRANSFER_OWNER_EVIDENCE_REQUIRED")
    subject = receipts["oci:user:owner"]
    group = receipts["oci:access:owner:group"]
    role = receipts["oci:access:owner:role"]
    if (
        not isinstance(subject, ChildUserBinding)
        or not isinstance(group, ChildAccessReceipt)
        or not isinstance(role, ChildAccessReceipt)
        or (group.kind, role.kind) != ("group", "role")
        or subject.purpose != "owner"
        or subject.scope != genesis.signer.subject.scope
        or subject != group.subject
        or subject != role.subject
        or group.targets != genesis.signer.group.targets
        or role.targets != group.targets
        or link["tenancy_id"] != genesis.tenancy_id
        or link["role"] != "owner"
        or link["status"] != "active"
        or link["user_ocid"] != subject.user_ocid
        or link.get("imported_access") is not None
        or subject.user_ocid
        in {genesis.signer.subject.user_ocid, genesis.recovery.subject.user_ocid}
    ):
        raise ValueError("OCI_TRANSFER_OWNER_EVIDENCE_CHANGED")
    return subject, group, role


# Subsequent transfers use the verified current ownership receipt, retaining the original genesis.
def current_owner_access(connection, genesis, link):
    from sqlalchemy import and_

    from otm.storage.tables import operation, operation_step

    result = connection.execute(
        select(operation_step.c.inputs)
        .join(
            operation,
            and_(
                operation.c.id == operation_step.c.operation_id,
                operation.c.workspace_id == operation_step.c.workspace_id,
                operation.c.current_intent_event_id == operation_step.c.intent_event_id,
                operation.c.current_intent_revision == operation_step.c.intent_revision,
            ),
        )
        .join(audit_event, audit_event.c.id == operation_step.c.intent_event_id)
        .where(
            operation.c.workspace_id == genesis.required_users.workspace_id,
            operation.c.state == "succeeded",
            operation.c.kind == "organization_action",
            operation_step.c.state == "verified",
            operation_step.c.step_key == "apply_lifecycle",
            operation_step.c.effect_knowledge == "known",
            audit_event.c.data["intent"]["oci_owner_transfer"].astext == "owner-transfer-1",
            audit_event.c.data["intent"]["pending_tenancy_id"].astext == str(link["tenancy_id"]),
            operation_step.c.inputs["new_owner"].astext == str(link["id"]),
        )
    ).scalar_one_or_none()
    if result is None:
        return original_owner_access(connection, genesis, link)
    subject = ChildUserBinding.model_validate(result["recipient"]["ack"])
    group = ChildAccessReceipt.model_validate(result["group"]["ack"])
    role = ChildAccessReceipt.model_validate(result["role"]["ack"])
    if (
        subject.user_ocid != link["user_ocid"]
        or subject.purpose not in {"owner", "member"}
        or subject.user_ocid
        in {genesis.signer.subject.user_ocid, genesis.recovery.subject.user_ocid}
        or subject.scim_id in {genesis.signer.subject.scim_id, genesis.recovery.subject.scim_id}
        or link["tenancy_id"] != genesis.tenancy_id
        or link["role"] != "owner"
        or link["status"] != "active"
        or bool(link.get("imported_access")) != bool(subject.adopted)
        or group.subject != subject
        or role.subject != subject
        or (group.kind, role.kind) != ("group", "role")
        or group.targets != genesis.signer.group.targets
        or role.targets != group.targets
    ):
        raise ValueError("OCI_TRANSFER_OWNER_EVIDENCE_CHANGED")
    return subject, group, role


# A successful Keep receipt binds the old owner's unchanged shared-member association.
def retained_owner_access(connection, workspace, child, link):
    from otm.storage.tables import operation, operation_step, signing_credential
    from otm.tenancies.management_oci import read_management_genesis

    if child["kind"] != "shared" or link["role"] != "member" or link["status"] != "active":
        return None
    intent = audit_event.c.data["intent"]
    plan = intent["associations"][0]
    kept = connection.execute(
        select(operation.c.id)
        .join(
            operation_step,
            (operation_step.c.operation_id == operation.c.id)
            & (operation_step.c.workspace_id == operation.c.workspace_id)
            & (operation_step.c.intent_revision == operation.c.current_intent_revision)
            & (operation_step.c.intent_event_id == operation.c.current_intent_event_id),
        )
        .join(audit_event, audit_event.c.id == operation.c.current_intent_event_id)
        .where(
            operation.c.workspace_id == workspace,
            operation.c.kind == "organization_action",
            operation.c.state == "succeeded",
            operation_step.c.step_key == "apply_lifecycle",
            operation_step.c.state == "verified",
            operation_step.c.effect_knowledge == "known",
            operation_step.c.last_outcome["safe_code"].astext == "OCI_OWNER_TRANSFER_VERIFIED",
            intent["oci_owner_transfer"].astext == "owner-transfer-1",
            intent["pending_tenancy_id"].astext == str(child["id"]),
            plan["former_owner_disposition"].astext == "keep_member",
            plan["id"].astext == str(link["id"]),
            plan["person_id"].astext == str(link["person_id"]),
            plan["user_ocid"].astext == link["user_ocid"],
            operation_step.c.inputs["kept_owner"].astext == str(link["id"]),
        )
    ).scalar_one_or_none()
    if kept is None:
        return None
    head = (
        connection.execute(
            select(signing_credential).where(
                signing_credential.c.workspace_id == workspace,
                signing_credential.c.tenancy_id == child["id"],
                signing_credential.c.state == "usable",
            )
        )
        .mappings()
        .one()
    )
    genesis = read_management_genesis(
        connection, workspace, head["source_operation_id"], head["source_evidence_event_id"]
    )
    # The completed Keep proves this exact association was the owner and kept all its grants.
    return current_owner_access(connection, genesis, {**link, "role": "owner"})
