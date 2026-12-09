"""Authenticate retained setup and subsequent exact recovery-network source evidence."""

import json

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from otm.contracts import Contract
from otm.operations.contracts import canonical_hash
from otm.providers.recovery_network_oci import oci_console_binding
from otm.storage.tables import audit_event, operation_step
from otm.storage.tables import user_presence_connection as connections
from otm.tenancies.onboarding_contracts import OnboardingEvidence
from otm.tenancies.recovery_replacement_records import (
    RecoveryReplacementEvidence,
    read_recovery_replacement,
)
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence


# Network repair uses original OCI resources and independent current observations.
class OciNetworkSource(Contract):
    recovery_console: ChildSetupEvidence | RecoveryReplacementEvidence


# Reuse verified registration receipts; the data selects exact IDs, never names or endpoints.
def oci_presence_details(connection, steps, proof):
    keys = {
        "oci:access:recovery:group": ("recovery", "group"),
        "oci:access:recovery:role": ("recovery", "role"),
        "oci:console:policy": None,
    }
    assignments = {
        ("automation", "group"): proof.signer.group,
        ("automation", "role"): proof.signer.role,
    }
    console = None
    rows = connection.execute(
        select(operation_step).where(
            operation_step.c.workspace_id == steps.workspace,
            operation_step.c.operation_id == proof.operation_id,
            operation_step.c.step_key.in_(keys),
            operation_step.c.state == "verified",
            operation_step.c.effect_knowledge == "known",
            operation_step.c.evidence_event_id.in_(proof.source_event_ids),
        )
    ).mappings()
    for row in rows:
        evidence = steps.evidence(connection, row)
        if (
            evidence.safe_code != "OCI_SETUP_VERIFIED"
            or evidence.plan.scope != proof.signer.subject.scope
        ):
            continue
        purpose = keys[row["step_key"]]
        if purpose is None:
            console = evidence
        else:
            assignments[purpose] = evidence.receipt
    return assignments, console


# Verify the original worker's OCI genesis and connection before reading through current custody.
def load_oci_presence_source(connection, snapshot):
    from otm.tenancies.automation_replacement_records import effective_management
    from otm.tenancies.management_oci import read_management_genesis
    from otm.tenancies.management_registration_oci import management_target

    workspace = snapshot.subjects[0].workspace_id
    binding = (
        connection.execute(
            select(connections).where(
                connections.c.workspace_id == workspace,
                connections.c.id == snapshot.connection_id,
                connections.c.tenancy_id == snapshot.tenancy_id,
                connections.c.revision == snapshot.connection_revision,
                connections.c.state == "active",
                connections.c.provider_mode == "oci",
                connections.c.contract_version == "oci-managed-connection-1",
            )
        )
        .mappings()
        .one_or_none()
    )
    if binding is None:
        raise ValueError("OCI_PRESENCE_SOURCE_INVALID")
    try:
        proof = read_management_genesis(
            connection,
            workspace,
            binding["created_operation_id"],
            binding["source_evidence_event_id"],
        )
    except NoResultFound:
        raise ValueError("OCI_PRESENCE_SOURCE_INVALID") from None
    proof = effective_management(connection, proof, binding["automation_binding_id"])
    automation, recovery = snapshot.subjects
    if proof.connection_id != snapshot.connection_id or automation != management_target(
        proof, "automation"
    ):
        raise ValueError("OCI_PRESENCE_SOURCE_INVALID")
    if recovery != management_target(proof, "recovery"):
        replaced = read_recovery_replacement(connection, recovery)
        if replaced.plan.registration_id != proof.operation_id:
            raise ValueError("OCI_PRESENCE_SOURCE_INVALID")
    return proof


# Pin the exact verified Console setup receipt for this registered recovery subject.
def load_oci_network_source(connection, steps, snapshot):
    proof = load_oci_presence_source(connection, snapshot)
    if snapshot.subjects[1].binding_generation > 1:
        return OciNetworkSource(
            recovery_console=read_recovery_replacement(connection, snapshot.subjects[1])
        )
    _, console = oci_presence_details(connection, steps, proof)
    if console is None or console.plan.inputs.recovery != proof.recovery.subject:
        raise ValueError("OCI_RECOVERY_NETWORK_SOURCE_INVALID")
    return OciNetworkSource(recovery_console=console)


# Both simulated captures and OCI setup evidence identify the same six kinds of provider object.
def network_binding(capture):
    if isinstance(capture, ChildSetupEvidence):
        return oci_console_binding(capture)
    return capture.binding


# Producer evidence is authenticated independently from current expected identity references.
def load_presence_source(connection, snapshot):
    binding = (
        connection.execute(
            select(connections).where(
                connections.c.workspace_id == snapshot.subjects[0].workspace_id,
                connections.c.tenancy_id == snapshot.tenancy_id,
                connections.c.id == snapshot.connection_id,
            )
        )
        .mappings()
        .one()
    )
    event = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == snapshot.subjects[0].workspace_id,
                audit_event.c.operation_id == binding["created_operation_id"],
                audit_event.c.id == binding["source_evidence_event_id"],
                audit_event.c.kind == "onboarding_outcome",
            )
        )
        .mappings()
        .one()
    )
    evidence = OnboardingEvidence.model_validate_json(json.dumps(event["data"]))
    if (
        canonical_hash(event["data"]) != event["data_hash"]
        or evidence.step != "capture_required_users"
        or evidence.outcome != "verified"
        or evidence.required_users is None
    ):
        raise ValueError("PRESENCE_SOURCE_INVALID")
    from otm.tenancies.recovery_network import latest_network_capture

    return latest_network_capture(
        connection, snapshot.subjects[0].workspace_id, snapshot, evidence.required_users
    )
