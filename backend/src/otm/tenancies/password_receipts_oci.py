"""Retain nonsecret OCI password-installation acknowledgements in the existing worker journal."""

import json
from typing import Literal
from uuid import UUID

from pydantic import model_validator
from sqlalchemy import select, update

from otm.contracts import Contract
from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_password_oci import ChildRecoveryPasswordInstalled
from otm.providers.recovery_password import PasswordVersion
from otm.providers.required_user_contracts import RequiredUserReadContext
from otm.storage.tables import audit_event, operation_step
from otm.tenancies.recovery_password_records import record_event


# This receipt proves accepted installation/readback, never successful password authentication.
class OciPasswordInstallation(Contract):
    contract_version: Literal["oci-password-install-1"] = "oci-password-install-1"
    safe_code: Literal["OCI_PASSWORD_INSTALL_RECORDED"] = "OCI_PASSWORD_INSTALL_RECORDED"
    context: RequiredUserReadContext
    version: PasswordVersion
    receipt: ChildRecoveryPasswordInstalled

    # Exact child/identity/version scopes are independent of the mutable operation projection.
    @model_validator(mode="after")
    def exact_candidate(self):
        target, receipt = self.version.location.target, self.receipt
        if (
            self.context.operation_id != self.version.operation_id
            or self.context.workspace_id != target.workspace_id
            or receipt.subject.user_ocid != target.provider_ocid
            or receipt.subject.scim_id != target.scim_resource_id
            or receipt.subject.scope.domain_ocid != target.domain_ocid
            or receipt.subject.scope.tenancy_ocid != target.tenancy_ocid
            or receipt.reference.secret_ocid != self.version.location.secret_reference
            or receipt.reference.binding.credential_id != self.version.location.credential_id
            or str(receipt.reference.version_number) != self.version.version
        ):
            raise ValueError("OCI_RECOVERY_RECEIPT_CHANGED")
        return self


# Authenticate the exact worker receipt referenced by a current step; no provider I/O occurs here.
def installation_event(connection, workspace, context, version, step):
    identifier = step["inputs"].get("installation_event_id")
    if identifier is None:
        return None
    row = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == workspace,
                audit_event.c.operation_id == context.operation_id,
                audit_event.c.id == UUID(identifier),
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == "oci-password-install-1",
            )
        )
        .mappings()
        .one()
    )
    proof = OciPasswordInstallation.model_validate_json(json.dumps(row["data"]))
    if (
        canonical_hash(row["data"]) != row["data_hash"]
        or row["actor_subject"] != "otm-worker:recovery-password"
        or row["actor_snapshot"] != {"kind": "worker", "subject": "recovery-password"}
        or proof.context != context
        or proof.version != version
    ):
        raise ValueError("OCI_RECOVERY_RECEIPT_CHANGED")
    return proof.receipt


# ACK and first state enrichment append separate immutable events while retaining candidate/context.
def record_installation(runtime, context, version, receipt):
    proof = OciPasswordInstallation(context=context, version=version, receipt=receipt)
    with runtime.engine.begin() as connection:
        runtime.password_context(connection, context, version.location)
        step = (
            connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.workspace_id == runtime.workspace,
                    operation_step.c.operation_id == context.operation_id,
                    operation_step.c.current_attempt_id == context.attempt_id,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        if (
            step["state"] != "running"
            or step["effect_knowledge"] != "unknown"
            or step["inputs"].get("candidate") != version.model_dump(mode="json")
        ):
            raise ValueError("OCI_RECOVERY_RECEIPT_CHANGED")
        previous = installation_event(connection, runtime.workspace, context, version, step)
        if previous is None and (
            receipt.revision is not None or receipt.password_set_at is not None
        ):
            raise ValueError("OCI_RECOVERY_ACK_REQUIRED")
        if previous is not None:
            excluded = {"revision", "password_set_at"} if previous.revision is None else set()
            if previous.model_dump(exclude=excluded) != receipt.model_dump(exclude=excluded):
                raise ValueError("OCI_RECOVERY_RECEIPT_CHANGED")
            if previous == receipt:
                return
        event = record_event(
            connection,
            runtime.workspace,
            context.operation_id,
            "onboarding_outcome",
            proof,
            runtime.clock(),
        )
        changed = connection.execute(
            update(operation_step)
            .where(
                operation_step.c.workspace_id == runtime.workspace,
                operation_step.c.operation_id == context.operation_id,
                operation_step.c.current_attempt_id == context.attempt_id,
                operation_step.c.state == "running",
            )
            .values(inputs={**step["inputs"], "installation_event_id": str(event)})
        )
        if changed.rowcount != 1:
            raise ValueError("OCI_RECOVERY_RECEIPT_CHANGED")


# A read cannot synthesize a successful installation if the acknowledged write was never retained.
def read_installation(runtime, context, version):
    with runtime.engine.begin() as connection:
        runtime.password_context(connection, context, version.location)
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.workspace_id == runtime.workspace,
                    operation_step.c.operation_id == context.operation_id,
                    operation_step.c.current_attempt_id == context.attempt_id,
                )
            )
            .mappings()
            .one()
        )
        receipt = installation_event(connection, runtime.workspace, context, version, step)
        if receipt is None:
            raise ValueError("OCI_RECOVERY_RECEIPT_REQUIRED")
        return receipt
