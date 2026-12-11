"""Authenticate real setup genesis and register existing credentials without generating material."""

import json
from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field, model_validator
from sqlalchemy import select

from otm.configuration.service import published_baseline
from otm.contracts import Contract
from otm.operations.contracts import canonical_hash
from otm.providers.lifecycle import OnboardingUsers
from otm.providers.onboarding_baseline_oci import (
    BaselineObjectBinding,
    ChildBaselineScope,
    ChildBaselineWriter,
)
from otm.providers.onboarding_password_oci import ChildRecoveryPasswordInstalled
from otm.providers.onboarding_signer_oci import ChildSignerCandidate
from otm.providers.required_user_contracts import ObservedRequiredUser
from otm.storage.tables import audit_event, tenancy
from otm.tenancies.automation_replacement_records import AutomationReplacement
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence
from otm.tenancies.setup_oci_inputs import ChildBaselineInput, ChildUserInput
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
    # A current-principal projection is never serialized back into onboarding genesis.
    automation_replacement: AutomationReplacement | None = Field(default=None, exclude=True)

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
    if "automation_replacement" in row["data"]:
        raise ValueError("OCI_MANAGEMENT_SOURCE_CHANGED")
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


# Resolve the exact audited baseline receipts pinned by management registration, never latest.
def registered_baseline_receipts(connection, proof, baseline_id):
    rows = connection.execute(
        select(audit_event).where(
            audit_event.c.workspace_id == proof.required_users.workspace_id,
            audit_event.c.operation_id == proof.operation_id,
            audit_event.c.id.in_(proof.source_event_ids),
            audit_event.c.kind == "onboarding_outcome",
            audit_event.c.contract_version == "oci-setup-1",
        )
    ).mappings()
    scope, baseline, bindings = None, None, []
    for row in rows:
        if (
            canonical_hash(row["data"]) != row["data_hash"]
            or row["actor_subject"] != "otm-worker:oci-onboarding"
            or row["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
        ):
            raise ValueError("OCI_BASELINE_SOURCE_CHANGED")
        evidence = ChildSetupEvidence.model_validate_json(json.dumps(row["data"]))
        inputs = evidence.plan.inputs
        if not isinstance(inputs, ChildBaselineInput):
            continue
        if (
            evidence.operation_id != proof.operation_id
            or evidence.safe_code != "OCI_SETUP_VERIFIED"
            or not isinstance(evidence.receipt, BaselineObjectBinding)
            or inputs.scope.tenancy_ocid != proof.required_users.tenancy_ocid
            or inputs.scope.parent_tenancy_ocid != proof.required_users.parent_tenancy_ocid
            or scope is not None
            and inputs.scope != scope
            or baseline is not None
            and inputs.baseline != baseline
        ):
            raise ValueError("OCI_BASELINE_SOURCE_CHANGED")
        scope, baseline = inputs.scope, inputs.baseline
        bindings.append(evidence.receipt)
    if scope is None:
        raise ValueError("OCI_BASELINE_SOURCE_UNAVAILABLE")
    observation = _baseline_observation(connection, proof, scope)
    assignment = observation.get("oci_assignment")
    if assignment is None:
        if baseline.id != baseline_id:
            raise ValueError("OCI_BASELINE_SOURCE_CHANGED")
    else:
        if assignment.get("baseline_id") != str(baseline_id):
            raise ValueError("OCI_BASELINE_SOURCE_CHANGED")
        scope = scope.model_copy(update={"ownership_baseline_id": baseline.id})
        baseline = published_baseline(connection, proof.required_users.workspace_id, baseline_id)
        writer = ChildBaselineWriter(scope, baseline, None, None, None, None)
        parsed = {
            key: BaselineObjectBinding.model_validate_json(json.dumps(value))
            for key, value in assignment["bindings"].items()
        }
        if parsed != writer.assignment_bindings(parsed):
            raise ValueError("OCI_BASELINE_SOURCE_CHANGED")
        bindings = tuple(parsed.values())
    return (
        scope,
        baseline,
        current_baseline_bindings(
            connection,
            proof,
            scope,
            bindings,
            observation=observation,
            qualified=assignment is not None,
        ),
    )


# Read the one exact managed registration for both assignment and later repair bindings.
def _baseline_observation(connection, proof, scope):
    return (
        connection.scalar(
            select(tenancy.c.configuration_observation).where(
                tenancy.c.workspace_id == proof.required_users.workspace_id,
                tenancy.c.id == proof.tenancy_id,
                tenancy.c.tenancy_ocid == scope.tenancy_ocid,
            )
        )
        or {}
    )


# Overlay exact child replacements and validate the tag hierarchy of a promoted assignment.
def current_baseline_bindings(
    connection, proof, scope, bindings, *, observation=None, qualified=False
):
    if observation is None:
        observation = _baseline_observation(connection, proof, scope)
    replacements = observation.get("oci_replacements", {})
    if replacements:
        originals = {binding.logical_key: binding for binding in bindings}
        if not replacements.keys() <= originals.keys():
            raise ValueError("OCI_BASELINE_REPLACEMENT_CHANGED")
        for key, value in replacements.items():
            binding = BaselineObjectBinding.model_validate_json(json.dumps(value))
            original = originals[key]
            if original.model_dump(
                exclude={"object_ocid", "parent_ocid", "revision"}
            ) != binding.model_dump(exclude={"object_ocid", "parent_ocid", "revision"}):
                raise ValueError("OCI_BASELINE_REPLACEMENT_CHANGED")
        bindings = [
            BaselineObjectBinding.model_validate_json(json.dumps(replacements[binding.logical_key]))
            if binding.logical_key in replacements
            else binding
            for binding in bindings
        ]
    if replacements or qualified:
        live = {binding.logical_key: binding for binding in bindings}
        for binding in bindings:
            key = binding.logical_key
            parent = (
                live.get("namespace")
                if key.startswith("tag:")
                else live.get("tag:" + key.removeprefix("default:"))
                if key.startswith("default:")
                else None
            )
            if binding.parent_ocid != (parent.object_ocid if parent else None):
                raise ValueError("OCI_BASELINE_REPLACEMENT_CHANGED")
    return tuple(bindings)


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
    purposes = ("automation", "recovery")
    if intent.import_adoption_contract is None:
        purposes += ("owner",)
    for key in (
        *("oci:user:" + p for p in purposes),
        *("oci:access:" + p + ":" + k for p in purposes for k in ("group", "role")),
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
