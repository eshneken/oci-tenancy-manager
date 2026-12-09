"""Publish or resolve one authenticated recovery replacement without changing automation custody."""

import json
from typing import Literal
from uuid import uuid4, uuid5

from pydantic import model_validator
from sqlalchemy import select, update

from otm.contracts import Contract, Generation, UtcInstant
from otm.operations.contracts import canonical_hash
from otm.providers.recovery_password import PasswordVersion
from otm.providers.recovery_replacement_oci import (
    RecoveryReplacementPlan,
    RecoveryReplacementResult,
)
from otm.providers.required_user_contracts import RequiredUserTarget
from otm.storage.tables import (
    audit_event,
    managed_object_binding,
    operation,
    recovery_credential,
    recovery_version,
)
from otm.tenancies.recovery_password_lifecycle import unsent_recovery_rotation
from otm.tenancies.recovery_password_records import location_of, version_of
from otm.tenancies.recovery_replacement_steps import ACTOR

VERSION = "oci-recovery-replacement-1"


# The worker seals the old and new exact targets and stable Vault custody in one publication.
class RecoveryReplacementEvidence(Contract):
    contract_version: Literal["oci-recovery-replacement-1"] = VERSION
    prior: PasswordVersion
    next: PasswordVersion
    prior_generation: Generation
    plan: RecoveryReplacementPlan
    result: RecoveryReplacementResult
    verified_at: UtcInstant

    # The replacement binding and its custody cannot cross workspace, child, domain or secret.
    @model_validator(mode="after")
    def sealed_targets(self):
        old, new = self.prior.location.target, self.next.location.target
        previous, current = self.plan.previous, self.result.current
        replaced, created = self.plan.cutover.subject, self.result.subject
        scoped = {"scim_resource_id", "provider_ocid", "subject_binding_id", "binding_generation"}
        if (
            old.purpose != "recovery"
            or old.model_dump(exclude=scoped) != new.model_dump(exclude=scoped)
            or old.scim_resource_id != replaced.scim_id
            or old.provider_ocid != replaced.user_ocid
            or not old.domain_ocid == replaced.scope.domain_ocid == created.scope.domain_ocid
            or (old.parent_tenancy_ocid, old.tenancy_ocid)
            != (created.scope.parent_tenancy_ocid, created.scope.tenancy_ocid)
            or replaced.scope != created.scope
            or new.scim_resource_id != created.scim_id
            or new.provider_ocid != created.user_ocid
            or new.scim_resource_id == old.scim_resource_id
            or new.provider_ocid == old.provider_ocid
            or new.binding_generation != old.binding_generation + 1
            or new.subject_binding_id
            != uuid5(self.next.operation_id, "recovery-replacement-binding")
            or new.subject_binding_id == old.subject_binding_id
            or self.plan.request.marker != created.external_id
            or set(self.plan.retiring_rules).intersection(
                rule.value for rule in self.result.console.rules
            )
            or self.plan.request.workspace_id != old.workspace_id
            or self.plan.request.operation_id != self.next.operation_id
            or self.prior.location.credential_id != self.next.location.credential_id
            or self.next.location.credential_id != previous.binding.credential_id
            or self.prior.location.secret_reference != self.next.location.secret_reference
            or not previous.secret_ocid
            == current.secret_ocid
            == self.next.location.secret_reference
            or previous.binding != current.binding
            or str(previous.version_number) != self.prior.version
            or str(current.version_number) != self.next.version
            or current.version_number < previous.version_number
            or self.verified_at < self.result.installation.checked_at
            or self.result.authentication is not None
            and self.verified_at < self.result.authentication.checked_at
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_EVIDENCE_CHANGED")
        return self


# Resolve publication by the active binding's exact provenance, never by newest event or name.
def read_recovery_replacement(connection, target: RequiredUserTarget):
    binding = (
        connection.execute(
            select(managed_object_binding).where(
                managed_object_binding.c.workspace_id == target.workspace_id,
                managed_object_binding.c.tenancy_id == target.tenancy_id,
                managed_object_binding.c.id == target.subject_binding_id,
                managed_object_binding.c.logical_key == "identity/user/recovery",
                managed_object_binding.c.state == "active",
            )
        )
        .mappings()
        .one()
    )
    evidence = recovery_replacement_for_binding(connection, binding)
    if evidence.next.location.target != target:
        raise ValueError("OCI_RECOVERY_REPLACEMENT_SOURCE_CHANGED")
    return evidence


# Read sealed publication for an exact active or historical recovery binding, without OCI I/O.
def recovery_replacement_for_binding(connection, binding):
    event = (
        connection.execute(
            select(audit_event)
            .join(
                operation,
                (operation.c.workspace_id == audit_event.c.workspace_id)
                & (operation.c.id == audit_event.c.operation_id),
            )
            .where(
                audit_event.c.workspace_id == binding["workspace_id"],
                audit_event.c.id == binding["source_evidence_event_id"],
                audit_event.c.operation_id == binding["created_operation_id"],
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == VERSION,
                operation.c.kind == "recovery_network_repair",
                operation.c.state == "succeeded",
            )
        )
        .mappings()
        .one()
    )
    evidence = RecoveryReplacementEvidence.model_validate_json(json.dumps(event["data"]))
    target = evidence.next.location.target
    if (
        target.purpose != "recovery"
        or (
            target.workspace_id,
            target.tenancy_id,
            target.subject_binding_id,
            target.binding_generation,
            target.identity_domain_binding_id,
            target.scim_resource_id,
            target.provider_ocid,
            target.user_name,
        )
        != (
            binding["workspace_id"],
            binding["tenancy_id"],
            binding["id"],
            binding["generation"],
            binding["identity_domain_binding_id"],
            binding["scim_resource_id"],
            binding["provider_ocid"],
            binding["user_name"],
        )
        or evidence.next.operation_id != event["operation_id"]
        or canonical_hash(event["data"]) != event["data_hash"]
        or event["actor_subject"] != ACTOR
        or event["actor_snapshot"] != {"kind": "worker", "subject": "recovery-replacement"}
    ):
        raise ValueError("OCI_RECOVERY_REPLACEMENT_SOURCE_CHANGED")
    return evidence


# Commit old binding retirement and new credential publication together under the child lock.
def publish_recovery_replacement(connection, head, plan, result, at):
    old_location = location_of(head)
    old = old_location.target
    previous = version_of(connection, head, head["current_version_id"])
    identifier = plan.request.operation_id
    if head["first_disclosure_at"] is not None:
        rotation = head["rotation_operation_id"]
        if not unsent_recovery_rotation(connection, old.workspace_id, rotation, lock=True):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_ROTATION_CHANGED")
    else:
        rotation = identifier
    if plan.previous != result.current:
        raise ValueError("OCI_RECOVERY_REPLACEMENT_CURRENT_CHANGED")
    binding_id = uuid5(identifier, "recovery-replacement-binding")
    target = old.model_copy(
        update={
            "subject_binding_id": binding_id,
            "binding_generation": old.binding_generation + 1,
            "scim_resource_id": result.subject.scim_id,
            "provider_ocid": result.subject.user_ocid,
        }
    )
    location = old_location.model_copy(update={"target": target})
    candidate = PasswordVersion(
        location=location, version=str(result.current.version_number), operation_id=identifier
    )
    evidence = RecoveryReplacementEvidence(
        prior=previous,
        next=candidate,
        prior_generation=head["generation"],
        plan=plan,
        result=result,
        verified_at=at,
    )
    data, event, version_id = evidence.model_dump(mode="json"), uuid4(), uuid4()
    connection.execute(
        audit_event.insert().values(
            id=event,
            workspace_id=old.workspace_id,
            operation_id=identifier,
            actor=ACTOR,
            actor_subject=ACTOR,
            actor_snapshot={"kind": "worker", "subject": "recovery-replacement"},
            kind="onboarding_outcome",
            at=at,
            contract_version=VERSION,
            data=data,
            data_hash=canonical_hash(data),
        )
    )
    binding = managed_object_binding
    changed = connection.execute(
        update(binding)
        .where(
            binding.c.workspace_id == old.workspace_id,
            binding.c.tenancy_id == old.tenancy_id,
            binding.c.id == old.subject_binding_id,
            binding.c.state == "active",
        )
        .values(state="retired", retired_operation_id=identifier, updated_at=at)
    ).rowcount
    if changed != 1:
        raise ValueError("OCI_RECOVERY_REPLACEMENT_SOURCE_CHANGED")
    connection.execute(
        binding.insert().values(
            id=binding_id,
            workspace_id=old.workspace_id,
            tenancy_id=old.tenancy_id,
            generation=target.binding_generation,
            logical_key="identity/user/recovery",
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
    encoded = candidate.model_dump(mode="json")
    connection.execute(
        recovery_version.insert().values(
            id=version_id,
            workspace_id=old.workspace_id,
            credential_id=head["id"],
            version_number=head["generation"] + 1,
            reference=encoded,
            reference_hash=canonical_hash(encoded),
            created_operation_id=identifier,
            created_at=at,
        )
    )
    stored = location.model_dump(mode="json")
    changed = connection.execute(
        update(recovery_credential)
        .where(
            recovery_credential.c.workspace_id == old.workspace_id,
            recovery_credential.c.id == head["id"],
            recovery_credential.c.current_version_id == head["current_version_id"],
            recovery_credential.c.generation == head["generation"],
            recovery_credential.c.state == "usable",
            recovery_credential.c.staged_version_id.is_(None),
        )
        .values(
            current_version_id=version_id,
            generation=head["generation"] + 1,
            principal_binding_id=binding_id,
            location=stored,
            location_hash=canonical_hash(stored),
            rotation_operation_id=rotation,
            updated_at=at,
        )
    ).rowcount
    if changed != 1:
        raise ValueError("OCI_RECOVERY_REPLACEMENT_CREDENTIAL_CHANGED")
    return evidence
