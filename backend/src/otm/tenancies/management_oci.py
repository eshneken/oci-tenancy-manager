"""Authenticate real setup genesis and register existing credentials without generating material."""

import json
from typing import Literal
from uuid import UUID, uuid5

from pydantic import model_validator
from sqlalchemy import select

from otm.contracts import Contract
from otm.operations.contracts import canonical_hash
from otm.providers.lifecycle import OnboardingUsers
from otm.providers.onboarding_baseline_oci import ChildBaselineScope, ChildBaselineWriter
from otm.providers.onboarding_password_oci import ChildRecoveryPasswordInstalled
from otm.providers.onboarding_signer_oci import ChildSignerCandidate
from otm.providers.required_user_contracts import ObservedRequiredUser
from otm.storage.tables import audit_event
from otm.tenancies.setup_oci_inputs import ChildUserInput
from otm.tenancies.signer_oci import OciAutomationSigner


# Nonsecret original versions remain immutable even after database heads advance through rotations.
class OciManagementGenesis(Contract):
    contract_version: Literal["oci-management-1"] = "oci-management-1"
    safe_code: Literal["OCI_MANAGEMENT_REGISTERED"] = "OCI_MANAGEMENT_REGISTERED"
    operation_id: UUID
    intent_event_id: UUID
    tenancy_id: UUID
    connection_id: UUID
    required_users: OnboardingUsers
    signer: ChildSignerCandidate
    recovery: ChildRecoveryPasswordInstalled
    recovery_input: ChildUserInput
    source_event_ids: tuple[UUID, ...]

    # Genesis binds the same immutable child, permanent identities, secret purposes and source op.
    @model_validator(mode="after")
    def exact_originals(self):
        users, signer, recovery = self.required_users, self.signer, self.recovery
        if (
            signer.child.request_key != self.operation_id
            or signer.credential.binding.credential_id
            != uuid5(self.operation_id, "automation-credential")
            or recovery.reference.binding.credential_id
            != uuid5(self.operation_id, "recovery-credential")
            or users.tenancy_ocid != signer.child.tenancy_ocid
            or users.parent_tenancy_ocid != signer.child.parent_tenancy_ocid
            or users.organization_id != signer.child.organization_id
            or users.automation.provider_ocid != signer.subject.user_ocid
            or users.automation.scim_resource_id != signer.subject.scim_id
            or users.recovery.provider_ocid != recovery.subject.user_ocid
            or users.recovery.scim_resource_id != recovery.subject.scim_id
            or recovery.subject.scope != signer.subject.scope
            or recovery.reference != self.recovery_input.credential
            or recovery.material_digest != self.recovery_input.material_digest
            or recovery.revision is None
            or self.recovery_input.request.operation_id != self.operation_id
            or self.recovery_input.request.workspace_id != users.workspace_id
            or signer.request.workspace_id != users.workspace_id
            or users.automation.user_name != signer.subject.user_name
            or users.recovery.user_name != recovery.subject.user_name
            or len(set(self.source_event_ids)) != len(self.source_event_ids)
            or not self.source_event_ids
        ):
            raise ValueError("OCI_MANAGEMENT_SOURCE_CHANGED")
        return self


# Worker-only immutable evidence is distinct from mutable credential heads or API-owned projections.
def read_management_genesis(connection, workspace, operation_id, event_id):
    row = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == workspace,
                audit_event.c.operation_id == operation_id,
                audit_event.c.id == event_id,
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == "oci-management-1",
            )
        )
        .mappings()
        .one()
    )
    proof = OciManagementGenesis.model_validate_json(json.dumps(row["data"]))
    if (
        canonical_hash(row["data"]) != row["data_hash"]
        or row["actor_subject"] != "otm-worker:oci-onboarding"
        or row["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
        or proof.operation_id != operation_id
        or proof.required_users.workspace_id != workspace
    ):
        raise ValueError("OCI_MANAGEMENT_SOURCE_CHANGED")
    return proof


# Authenticate every original setup source before genesis; no browser field can select credentials.
def management_setup_sources(steps, connection, row):
    intent = steps.authority._intent(connection, row, writing=False)
    signer, _ = OciAutomationSigner(steps).selection(connection, row)
    baseline = ChildBaselineWriter(
        ChildBaselineScope(
            parent_tenancy_ocid=signer.child.parent_tenancy_ocid,
            tenancy_ocid=signer.child.tenancy_ocid,
            environment=intent.oci_resource_environment,
            billing_currency=intent.oci_billing_currency,
        ),
        intent.baseline,
        None,
        None,
        None,
        None,
    )
    source_ids, receipts = [], {}
    for key in (
        *("oci:user:" + p for p in ("automation", "recovery", "owner")),
        *(
            "oci:access:" + p + ":" + k
            for p in ("automation", "recovery", "owner")
            for k in ("group", "role")
        ),
        "oci:access:automation:key",
        "oci:set_recovery_password",
        "oci:console:policy",
        *("oci:baseline:" + canonical_hash(k) for k in baseline.keys()),
    ):
        step = steps._step(connection, row["id"], key)
        if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
            raise ValueError("OCI_MANAGEMENT_SETUP_INCOMPLETE")
        evidence = steps.evidence(connection, step)
        steps.authorize(connection, row, evidence.plan, writing=False)
        if evidence.safe_code != "OCI_SETUP_VERIFIED":
            raise ValueError("OCI_MANAGEMENT_SETUP_INCOMPLETE")
        source_ids.append(step["evidence_event_id"])
        receipts[key] = evidence
    automation, recovery = (receipts["oci:user:" + p].receipt for p in ("automation", "recovery"))
    users = OnboardingUsers(
        workspace_id=steps.workspace,
        tenancy_ocid=signer.child.tenancy_ocid,
        parent_tenancy_ocid=signer.child.parent_tenancy_ocid,
        organization_id=signer.child.organization_id,
        domain_ocid=automation.scope.domain_ocid,
        automation=ObservedRequiredUser(
            domain_ocid=automation.scope.domain_ocid,
            scim_resource_id=automation.scim_id,
            provider_ocid=automation.user_ocid,
            user_name=automation.user_name,
        ),
        recovery=ObservedRequiredUser(
            domain_ocid=recovery.scope.domain_ocid,
            scim_resource_id=recovery.scim_id,
            provider_ocid=recovery.user_ocid,
            user_name=recovery.user_name,
        ),
    )
    password = receipts["oci:set_recovery_password"]
    return intent, signer, users, password.receipt, password.plan.inputs.user, tuple(source_ids)
