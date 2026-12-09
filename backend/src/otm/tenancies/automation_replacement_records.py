"""Fenced OCI automation cutover and authenticated current-principal projection."""

import json
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select, text, update

from otm.contracts import Contract, UtcInstant
from otm.operations.contracts import IntentEventData, canonical_hash
from otm.providers.automation_replacement_oci import AutomationReplacementProof
from otm.providers.required_user_contracts import RequiredUserTarget
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import (
    audit_event,
    operation,
    operation_step,
    signing_credential,
    user_presence_connection,
)
from otm.storage.tables import managed_object_binding as binding
from otm.tenancies.signing_key_contracts import SigningKeyIntent
from otm.tenancies.signing_key_records import admit

VERSION = "oci-automation-replacement-1"
ACTOR = "otm-worker:automation-replacement"
ACTOR_SNAPSHOT = {"kind": "worker", "subject": "automation-replacement"}


# Preserve onboarding provenance and seal the exact old/new principal and successor operation.
class AutomationReplacement(Contract):
    proof: AutomationReplacementProof
    target: RequiredUserTarget
    registration_id: UUID
    successor_id: UUID
    at: UtcInstant


# Only a pristine scheduled rotation can be superseded without uncertain OCI side effects.
def scheduled_rotation(connection, workspace, identifier, *, lock=False):
    statement = select(operation).where(
        operation.c.workspace_id == workspace,
        operation.c.id == identifier,
        operation.c.kind == "signing_key",
        operation.c.state == "waiting",
        operation.c.wait_reason == "signing_rotation_due",
        operation.c.effect_knowledge == "none",
        ~select(operation_step.c.step_key)
        .where(
            operation_step.c.workspace_id == workspace, operation_step.c.operation_id == identifier
        )
        .exists(),
    )
    row = (
        connection.execute(statement.with_for_update() if lock else statement)
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise OrganizationConflict("AUTOMATION_RECOVERY_UNAVAILABLE")
    event = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == workspace,
                audit_event.c.operation_id == identifier,
                audit_event.c.id == row["current_intent_event_id"],
                audit_event.c.kind == "operation_intent",
                audit_event.c.intent_revision == row["current_intent_revision"],
            )
        )
        .mappings()
        .one()
    )
    frozen = IntentEventData.model_validate_json(json.dumps(event["data"]))
    if (
        canonical_hash(event["data"]) != event["data_hash"]
        or not isinstance(frozen.intent, SigningKeyIntent)
        or frozen.intent.phase != "rotation"
    ):
        raise ValueError("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
    return frozen


# Authenticate the exact worker outcome that introduced this active or historical binding.
def replacement_for_binding(connection, user):
    event = (
        connection.execute(
            select(audit_event)
            .join(
                operation,
                (operation.c.workspace_id == audit_event.c.workspace_id)
                & (operation.c.id == audit_event.c.operation_id),
            )
            .where(
                audit_event.c.workspace_id == user["workspace_id"],
                audit_event.c.id == user["source_evidence_event_id"],
                audit_event.c.operation_id == user["created_operation_id"],
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == VERSION,
                operation.c.kind == "signing_key",
                operation.c.state == "succeeded",
            )
        )
        .mappings()
        .one()
    )
    result = AutomationReplacement.model_validate_json(json.dumps(event["data"]))
    target, subject = result.target, result.proof.user
    if (
        event["actor_subject"] != ACTOR
        or event["actor_snapshot"] != ACTOR_SNAPSHOT
        or canonical_hash(event["data"]) != event["data_hash"]
        or (
            target.workspace_id,
            target.tenancy_id,
            target.subject_binding_id,
            target.binding_generation,
            target.identity_domain_binding_id,
            target.provider_ocid,
            target.scim_resource_id,
            target.user_name,
        )
        != (
            user["workspace_id"],
            user["tenancy_id"],
            user["id"],
            user["generation"],
            user["identity_domain_binding_id"],
            user["provider_ocid"],
            user["scim_resource_id"],
            user["user_name"],
        )
        or (target.provider_ocid, target.scim_resource_id) != (subject.user_ocid, subject.scim_id)
    ):
        raise ValueError("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
    return result


# Project the new principal over verified genesis in memory; genesis remains the Vault anchor.
def effective_management(connection, genesis, binding_id):
    if binding_id == uuid5(genesis.operation_id, "oci-management:automation"):
        return genesis
    user = (
        connection.execute(
            select(binding).where(
                binding.c.workspace_id == genesis.required_users.workspace_id,
                binding.c.tenancy_id == genesis.tenancy_id,
                binding.c.id == binding_id,
                binding.c.logical_key == "identity/user/automation",
                binding.c.state == "active",
            )
        )
        .mappings()
        .one()
    )
    result = replacement_for_binding(connection, user)
    if result.registration_id != genesis.operation_id:
        raise ValueError("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
    subject = result.proof.user
    users = genesis.required_users.model_copy(
        update={
            "automation": genesis.required_users.automation.model_copy(
                update={
                    "provider_ocid": subject.user_ocid,
                    "scim_resource_id": subject.scim_id,
                }
            ),
        }
    )
    signer = genesis.signer.model_copy(
        update={
            "subject": subject,
            "group": result.proof.group,
            "role": result.proof.role,
        }
    )
    return genesis.model_copy(
        update={
            "required_users": users,
            "signer": signer,
            "automation_replacement": result,
        }
    )


# Cancel a never-dispatched rotation delivery in the same transaction as its succession.
def cancel_delivery(connection, identifier, queue):
    rows = connection.execute(
        text("""
        SELECT id, status::text FROM public.procrastinate_jobs
        WHERE task_name='otm.signing_key' AND queue_name=:queue
          AND lock=:lock AND args=jsonb_build_object('operation_id', CAST(:operation AS text))
          AND status IN ('todo','doing')
        FOR UPDATE
    """),
        {"queue": queue, "lock": f"operation:{identifier}", "operation": str(identifier)},
    ).all()
    if (
        len(rows) != 1
        or rows[0].status != "todo"
        or connection.scalar(
            text("SELECT public.procrastinate_cancel_job_v1(:job, false, false)"),
            {"job": rows[0].id},
        )
        != rows[0].id
    ):
        raise OrganizationConflict("AUTOMATION_RECOVERY_UNAVAILABLE")


# Switch exact identity, connection revision and scheduled rotation together, preserving key age.
def publish_replacement(connection, identifier, head, frozen, prior_intent, proof, at, enqueuer):
    intent = frozen.intent
    old = intent.subject
    binding_id = uuid5(identifier, "automation-replacement-binding")
    target = old.model_copy(
        update={
            "subject_binding_id": binding_id,
            "binding_generation": old.binding_generation + 1,
            "scim_resource_id": proof.user.scim_id,
            "provider_ocid": proof.user.user_ocid,
        }
    )
    key = proof.prior.model_copy(
        update={
            "version": proof.prior.version.model_copy(update={"target": target}),
        }
    )
    successor = prior_intent.model_copy(
        update={
            "subject": target,
            "old": key,
            "connection_revision": intent.connection_revision + 1,
        }
    )
    successor = SigningKeyIntent.model_validate_json(successor.model_dump_json())
    next_id = admit(connection, successor, frozen.actor, at, enqueuer, scheduled_rotation=True)
    payload = AutomationReplacement(
        proof=proof,
        target=target,
        registration_id=head["source_operation_id"],
        successor_id=next_id,
        at=at,
    ).model_dump(mode="json")
    event = uuid4()
    connection.execute(
        audit_event.insert().values(
            id=event,
            workspace_id=old.workspace_id,
            operation_id=identifier,
            actor=ACTOR,
            actor_subject=ACTOR,
            actor_snapshot=ACTOR_SNAPSHOT,
            kind="onboarding_outcome",
            at=at,
            contract_version=VERSION,
            data=payload,
            data_hash=canonical_hash(payload),
        )
    )
    connection.execute(
        update(binding)
        .where(
            binding.c.workspace_id == old.workspace_id,
            binding.c.id == old.subject_binding_id,
        )
        .values(state="retired", retired_operation_id=identifier, updated_at=at)
    )
    connection.execute(
        binding.insert().values(
            id=binding_id,
            workspace_id=old.workspace_id,
            tenancy_id=old.tenancy_id,
            generation=target.binding_generation,
            logical_key="identity/user/automation",
            kind="managed_user",
            provider_ocid=target.provider_ocid,
            scim_resource_id=target.scim_resource_id,
            user_name=target.user_name,
            ownership_mode="managed",
            handler_contract_version="required-user-binding-1",
            identity_domain_binding_id=target.identity_domain_binding_id,
            state="active",
            created_operation_id=identifier,
            source_evidence_event_id=event,
            created_at=at,
            updated_at=at,
        )
    )
    connection.execute(
        update(user_presence_connection)
        .where(
            user_presence_connection.c.workspace_id == old.workspace_id,
            user_presence_connection.c.id == intent.connection_id,
        )
        .values(
            automation_binding_id=binding_id, revision=successor.connection_revision, updated_at=at
        )
    )
    encoded_key, encoded_target = key.model_dump(mode="json"), target.model_dump(mode="json")
    connection.execute(
        update(signing_credential)
        .where(
            signing_credential.c.workspace_id == old.workspace_id,
            signing_credential.c.id == head["id"],
        )
        .values(
            principal_binding_id=binding_id,
            target=encoded_target,
            target_hash=canonical_hash(encoded_target),
            current_key=encoded_key,
            current_hash=canonical_hash(encoded_key),
            rotation_operation_id=next_id,
            updated_at=at,
        )
    )
    connection.execute(
        update(operation)
        .where(
            operation.c.workspace_id == old.workspace_id,
            operation.c.id == intent.replacement.rotation_id,
        )
        .values(
            state="cancelled",
            wait_reason=None,
            stage="Superseded by automation replacement",
            completed_at=at,
            updated_at=at,
        )
    )
