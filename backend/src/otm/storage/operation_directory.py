"""Workspace-scoped, read-only views over existing operation, intent and step authorities."""

import json
from datetime import UTC
from uuid import UUID

from sqlalchemy import String, and_, cast, func, or_, select, tuple_
from sqlalchemy.engine import Engine

from otm.configuration.drift_contracts import ConfigurationCheckEvidence
from otm.configuration.rollout_contracts import ConfigurationOutcome, ConfigurationRetryEvidence
from otm.financial.contracts import CostEvidence
from otm.notifications.contracts import NotificationEvidence
from otm.notifications.service import list_for_operation
from otm.operations.contracts import IntentEventData, canonical_hash
from otm.operations.execution_contracts import InspectionOutcome
from otm.operations.responsibility import ResponsibilityEvidence, eligible, execution_authority
from otm.operations.views import (
    CreationCorrection,
    OperationDetail,
    OperationDirectory,
    OperationEventView,
    OperationQuery,
    OperationStepView,
    OperationSummary,
    RecoveryPasswordProgress,
    UserCheckFact,
    UserCheckSection,
)
from otm.storage.read_snapshot import read_snapshot
from otm.storage.tables import (
    administrator,
    audit_event,
    operation,
    operation_step,
    org_person,
    recovery_grant,
    tenancy,
)
from otm.tenancies.automation_keys import inventory_view
from otm.tenancies.automation_replacement_records import (
    ACTOR as AUTOMATION_REPLACEMENT_ACTOR,
)
from otm.tenancies.automation_replacement_records import (
    ACTOR_SNAPSHOT as AUTOMATION_REPLACEMENT_ACTOR_SNAPSHOT,
)
from otm.tenancies.automation_replacement_records import (
    VERSION as AUTOMATION_REPLACEMENT_VERSION,
)
from otm.tenancies.automation_replacement_records import AutomationReplacement
from otm.tenancies.bootstrap_oci_contracts import BootstrapPreparationEvidence
from otm.tenancies.contracts import OrganizationActionOutcome, OrganizationIntent
from otm.tenancies.creation_contracts import OciCreationEvidence
from otm.tenancies.finalization_oci_contracts import OciFinalizationEvidence
from otm.tenancies.handoff_oci_contracts import OciHandoffEvidence, OciSetupApproval
from otm.tenancies.labels import ACTION_LABELS
from otm.tenancies.management_oci import OciManagementGenesis
from otm.tenancies.onboarding_contracts import ONBOARDING_OUTCOME_VERSIONS, OnboardingEvidence
from otm.tenancies.password_receipts_oci import OciPasswordInstallation
from otm.tenancies.presence_contracts import PresenceCheckEvidence
from otm.tenancies.read_oci_contracts import OciReadEvidence
from otm.tenancies.recovery_network_contracts import RecoveryNetworkEvidence
from otm.tenancies.recovery_password_contracts import (
    RecoveryDisclosureEvidence,
    RecoveryPasswordEvidence,
)
from otm.tenancies.registry_oci import OciPendingRegistryEvidence
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence
from otm.tenancies.signer_oci_contracts import OciSignerEvidence
from otm.tenancies.signing_key_contracts import (
    SigningKeyEvidence,
    SigningKeyRequestEvidence,
    signing_event_summary,
)
from otm.tenancies.termination_oci import (
    OciTerminationEvidence,
    OciTerminationRefusal,
    OciTerminationUnverified,
)

OCI_TERMINATION_STEP_OUTCOMES = {
    "OCI_TERMINATION_REJECTED": OciTerminationRefusal,
    "OCI_TERMINATION_OUTCOME_UNVERIFIED": OciTerminationUnverified,
}


# Reconstruct only the five historical check summaries from validated immutable event evidence.
def user_check_sections(evidence):
    sections = []
    for observation, assignment in zip(
        evidence.results,
        (evidence.administrator_access, evidence.recovery_administrator_access),
        strict=True,
    ):
        purpose = observation.target.purpose
        sections.append(
            UserCheckSection(
                anchor=f"{purpose}-presence",
                checked_at=observation.captured_at,
                facts=(UserCheckFact(label="Presence", state=observation.state),),
            )
        )
        sections.append(
            UserCheckSection(
                anchor=f"{purpose}-assignment",
                checked_at=assignment.checked_at if assignment else None,
                facts=tuple(
                    UserCheckFact(
                        label=label,
                        state=getattr(assignment.result, key) if assignment else "not_checked",
                    )
                    for label, key in (
                        ("Administrators group", "group"),
                        ("Domain administrator role", "domain_role"),
                    )
                ),
            )
        )
    policy = evidence.recovery_console
    sections.append(
        UserCheckSection(
            anchor="recovery-policy",
            checked_at=policy.checked_at if policy else None,
            facts=tuple(
                UserCheckFact(
                    label=label, state=getattr(policy.result, key) if policy else "not_checked"
                )
                for label, key in (
                    ("Console MFA exemption", "mfa_exemption"),
                    ("Approved-network restriction", "network_boundary"),
                )
            ),
        )
    )
    return tuple(sections)


# Read the original window; later rotations and current heads cannot rewrite its history.
def password_progress(connection, row, intent):
    if intent.kind != "recovery_password" or row["kind"] != intent.kind:
        raise ValueError("INVALID_RECOVERY_PROGRESS")
    first = None
    count = 0
    if intent.phase == "rotation":
        count, first, last, earliest_due, latest_due = connection.execute(
            select(
                func.count(),
                func.min(recovery_grant.c.first_disclosure_attempt_at),
                func.max(recovery_grant.c.first_disclosure_attempt_at),
                func.min(recovery_grant.c.due_at),
                func.max(recovery_grant.c.due_at),
            ).where(
                recovery_grant.c.workspace_id == row["workspace_id"],
                recovery_grant.c.accepted_operation_id == row["id"],
                recovery_grant.c.credential_id == intent.credential_id,
                recovery_grant.c.tenancy_id == intent.location.target.tenancy_id,
                recovery_grant.c.exposure_generation == intent.exposure_generation,
            )
        ).one()
        if first != last or earliest_due != intent.due_at or latest_due != intent.due_at:
            raise ValueError("INVALID_RECOVERY_PROGRESS")
    return RecoveryPasswordProgress(
        phase=intent.phase,
        tenancy_id=intent.location.target.tenancy_id,
        user_name=intent.location.target.user_name,
        first_request_at=utc(first),
        rotation_due_at=intent.due_at,
        request_count=count,
    )


# Convert stored timestamps to UTC without substituting a retrieval time for missing evidence.
def utc(value):
    return value.astimezone(UTC) if value is not None else None


# Reuse the original form only for an authenticated no-child rejection whose person is available.
def creation_correction(connection, row, intent, steps):
    if (
        row["kind"] != "organization_action"
        or row["state"] != "failed"
        or not isinstance(intent, OrganizationIntent)
        or intent.onboarding_version != 5
        or intent.oci_creation_request is None
        or intent.oci_creation_request.request_key != row["id"]
    ):
        return None
    step = next((s for s in steps if s["step_key"] == "oci:create_child"), None)
    if (
        step is None
        or step["contract_version"] != "oci-creation-1"
        or step["command_kind"] != "oci_onboarding"
        or step["state"] != "needs_attention"
        or step["inputs"] != {"request_key": str(row["id"])}
        or step["effect_knowledge"] != "none"
        or step["intent_revision"] != row["current_intent_revision"]
        or step["intent_event_id"] != row["current_intent_event_id"]
    ):
        return None
    event = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == row["workspace_id"],
                audit_event.c.operation_id == row["id"],
                audit_event.c.id == step["evidence_event_id"],
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == "oci-creation-1",
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        event is None
        or event["data"] != step["last_outcome"]
        or canonical_hash(event["data"]) != event["data_hash"]
        or event["actor_subject"] != "otm-worker:oci-onboarding"
        or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
    ):
        return None
    proof = OciCreationEvidence.model_validate_json(json.dumps(event["data"]))
    if (
        proof.safe_code != "OCI_CREATE_NAME_TAKEN"
        or proof.request_key != row["id"]
        or proof.attempt_id != step["current_attempt_id"]
        or connection.scalar(
            select(tenancy.c.id).where(
                tenancy.c.workspace_id == row["workspace_id"], tenancy.c.operation_id == row["id"]
            )
        )
        is not None
    ):
        return None
    person = connection.scalar(
        select(org_person.c.id).where(
            org_person.c.workspace_id == row["workspace_id"],
            org_person.c.id == intent.target.person_id,
            org_person.c.pending_operation_id.is_(None),
        )
    )
    if person is None:
        return None
    return CreationCorrection(
        person_id=person,
        name=intent.oci_creation_request.name,
        home_region=intent.oci_creation_request.home_region,
        tenancy_kind=intent.tenancy_kind,
    )


# Read existing authorities without starting jobs, changing status or touching provider credentials.
class SqlOperationDirectory:
    # Use the explicitly injected restricted application engine; construction opens no connection.
    def __init__(self, engine: Engine):
        self.engine = engine
        # Host injects the setup page readiness reader after successful OCI composition.
        # This changes display/action counts, never command authorization or provider authority.
        self.finalization_review = None

    # Concurrent workers cannot mix an old operation with newer steps or count/page results.
    def snapshot(self):
        return read_snapshot(self.engine)

    # Follow the exact committed intent pointer, including workspace and positive revision.
    def joined(self):
        return operation.join(
            audit_event,
            and_(
                audit_event.c.workspace_id == operation.c.workspace_id,
                audit_event.c.operation_id == operation.c.id,
                audit_event.c.id == operation.c.current_intent_event_id,
                audit_event.c.intent_revision == operation.c.current_intent_revision,
                audit_event.c.kind == "operation_intent",
            ),
        )

    # Select public-source data explicitly; response models never serialize a whole database row.
    def selection(self):
        return select(
            operation,
            audit_event.c.data.label("intent_data"),
            audit_event.c.data_hash.label("intent_hash"),
            tenancy.c.id.label("registered_tenancy_id"),
            tenancy.c.provider_mode.label("registered_provider_mode"),
            tenancy.c.name.label("registered_tenancy_name"),
        ).select_from(
            self.joined().outerjoin(
                tenancy,
                and_(
                    tenancy.c.workspace_id == operation.c.workspace_id,
                    tenancy.c.tenancy_ocid
                    == audit_event.c.data["intent"]["target"]["tenancy_ocid"].astext,
                ),
            )
        )

    # Reject malformed or mismatched immutable data instead of displaying a misleading OCI target.
    def summary(self, row, finalization_operation_ids=()):
        frozen = IntentEventData.model_validate_json(json.dumps(row["intent_data"]))
        if (
            canonical_hash(row["intent_data"]) != row["intent_hash"]
            or frozen.intent.workspace_id != row["workspace_id"]
            or frozen.actor.key != row["initiating_actor_subject"]
        ):
            raise ValueError("INVALID_OPERATION_EVIDENCE")
        return OperationSummary(
            id=row["id"],
            kind=row["kind"],
            state=row["state"],
            stage=(
                "Review finalization and retire temporary access"
                if row["id"] in finalization_operation_ids
                else "Verify child recovery before retiring temporary access"
            )
            if row.get("wait_reason") == "oci_pilot"
            and row["state"] in {"waiting", "needs_attention"}
            and row["stage"]
            in {
                "Review finalization and retire temporary access",
                "Verify child recovery before retiring temporary access",
            }
            else row["stage"],
            accepted_at=utc(row["accepted_at"]),
            scheduled_for=frozen.intent.due_at
            if frozen.intent.kind == "signing_key"
            and frozen.intent.phase == "rotation"
            and row["state"] == "waiting"
            and row.get("wait_reason") == "signing_rotation_due"
            else None,
            updated_at=utc(row["updated_at"]),
            completed_at=utc(row["completed_at"]),
            initiated_by=frozen.actor.display_name,
            result_tenancy_id=row.get("registered_tenancy_id")
            if (row["state"] == "succeeded" or frozen.intent.kind == "signing_key")
            and frozen.intent.kind
            in {
                "organization_action",
                "configuration_update",
                "configuration_check",
                "cost_collection",
                "required_user_check",
                "recovery_network_repair",
                "recovery_password",
                "signing_key",
            }
            else None,
            provider_mode="oci"
            if (
                frozen.intent.kind == "organization_action"
                and (
                    frozen.intent.onboarding_version == 5
                    or frozen.intent.oci_offboarding_children is not None
                    or frozen.intent.oci_termination_source is not None
                    or frozen.intent.oci_owner_transfer == "owner-transfer-1"
                    or frozen.intent.oci_shared_member
                    in {
                        "workload-1",
                        "compartment-admin-2",
                        "consolidated-admin-3",
                        "consolidated-remove-1",
                    }
                )
                or frozen.intent.kind in {"required_user_check", "recovery_network_repair"}
                and frozen.intent.snapshot.provider_mode == "oci"
                or frozen.intent.kind == "configuration_update"
                and frozen.intent.baseline.publication_mode == "oci"
                or frozen.intent.kind == "cost_collection"
                and frozen.intent.targets[0].profile.provider_mode == "oci"
                or frozen.intent.kind in {"signing_key", "recovery_password", "configuration_check"}
                and row.get("registered_provider_mode") == "oci"
            )
            else "simulated",
            guided_onboarding=frozen.intent.kind == "organization_action"
            and frozen.intent.onboarding_version in {1, 2, 3, 4, 5},
            target_tenancy_ocid=frozen.intent.target.tenancy_ocid,
            title=ACTION_LABELS[frozen.intent.action]
            if frozen.intent.kind == "organization_action"
            else (
                "Prepare recovery password"
                if frozen.intent.phase == "setup"
                else "Rotate recovery password"
            )
            if frozen.intent.kind == "recovery_password"
            else "Rotate automation signing key"
            if frozen.intent.kind == "signing_key" and frozen.intent.phase == "rotation"
            else "Replace automation account"
            if frozen.intent.kind == "signing_key" and frozen.intent.phase == "replacement"
            else "Prepare automation signing credential"
            if frozen.intent.kind == "signing_key"
            else (
                "Repair recovery access"
                if frozen.intent.full_replacement
                else "Repair approved recovery networks"
            )
            if frozen.intent.kind == "recovery_network_repair"
            else "Check required users"
            if frozen.intent.kind == "required_user_check"
            else "Refresh current month costs"
            if frozen.intent.kind == "cost_collection"
            else "Check configuration"
            if frozen.intent.kind == "configuration_check"
            else "Update tenancy overrides"
            if frozen.intent.kind == "configuration_update"
            and frozen.intent.change_kind == "override_change"
            else "Repair assigned configuration"
            if frozen.intent.kind == "configuration_update"
            and frozen.intent.change_kind == "repair"
            else f"Update baseline v{frozen.intent.baseline.version_number}"
            if frozen.intent.kind == "configuration_update"
            else None,
            # A create targets a person before the tenancy exists. Use the approved
            # name throughout the operation, including before registration.
            target_label=frozen.intent.name
            if frozen.intent.kind == "organization_action"
            and frozen.intent.action == "create_tenancy"
            else row.get("registered_tenancy_name")
            if frozen.intent.kind == "organization_action"
            and frozen.intent.oci_owner_transfer == "owner-transfer-1"
            else frozen.intent.target.display_name
            if frozen.intent.kind
            in {
                "organization_action",
                "configuration_update",
                "configuration_check",
                "cost_collection",
                "required_user_check",
                "recovery_network_repair",
                "recovery_password",
                "signing_key",
            }
            else None,
        )

    # Count supported human work, not every blocked diagnostic; this never authorizes a command.
    def actionable(self):
        pending = (
            select(1)
            .where(
                org_person.c.workspace_id == operation.c.workspace_id,
                org_person.c.pending_operation_id == operation.c.id,
                cast(org_person.c.id, String)
                == audit_event.c.data["intent"]["target"]["person_id"].astext,
            )
            .correlate(operation, audit_event)
            .exists()
        )
        guided = and_(
            audit_event.c.data["intent"]["onboarding_version"].astext.in_(
                ("1", "2", "3", "4", "5")
            ),
            or_(
                operation.c.state == "needs_attention",
                operation.c.wait_reason.in_(("onboarding_handoff", "onboarding_review")),
            ),
        )
        return and_(
            operation.c.kind == "organization_action",
            # Qualification is owned engineering work, with no supported human setup action.
            operation.c.wait_reason.is_distinct_from("oci_qualification"),
            operation.c.wait_reason.is_distinct_from("oci_pilot"),
            audit_event.c.data["intent"]["kind"].astext == "organization_action",
            operation.c.state.in_(("waiting", "needs_attention")),
            pending,
            or_(guided, operation.c.effect_knowledge == "none"),
        )

    # SQL identifiers come from an allowlist; literal search never interprets %, _ or SQL syntax.
    def directory(self, workspace: str, query: OperationQuery):
        query = OperationQuery.model_validate(query)
        where = [operation.c.workspace_id == workspace]
        if query.state:
            where.append(operation.c.state == query.state)
        if query.kind:
            where.append(operation.c.kind == query.kind)
        if query.query:
            target = audit_event.c.data["intent"]["target"]["tenancy_ocid"].astext
            where.append(
                or_(
                    target.icontains(query.query, autoescape=True),
                    cast(operation.c.id, String).icontains(query.query, autoescape=True),
                )
            )
        column = {
            name: operation.c[name] for name in ("accepted_at", "updated_at", "state", "stage")
        }[query.sort]
        order = column.asc() if query.direction == "asc" else column.desc()
        with self.snapshot() as connection:
            finalization = (
                self.finalization_review(connection, workspace) if self.finalization_review else ()
            )
            # Supported action count remains workspace-wide, independent of list filters.
            attention = connection.scalar(
                select(func.count())
                .select_from(self.joined())
                .where(
                    operation.c.workspace_id == workspace,
                    self.actionable(),
                    operation.c.id.not_in(finalization),
                )
            )
            total = connection.scalar(select(func.count()).select_from(self.joined()).where(*where))
            pages = max(1, (total + query.page_size - 1) // query.page_size)
            page = min(query.page, pages)
            rows = (
                connection.execute(
                    self.selection()
                    .where(*where)
                    .order_by(order, operation.c.id)
                    .offset((page - 1) * query.page_size)
                    .limit(query.page_size)
                )
                .mappings()
                .all()
            )
            return OperationDirectory(
                attention_count=attention + len(finalization),
                items=[self.summary(row, finalization) for row in rows],
                total=total,
                page=page,
                page_size=query.page_size,
                pages=pages,
            )

    # Return the same not-found result for an absent ID and an ID in another workspace.
    def detail(self, workspace: str, identifier: UUID, actor_subject=None, *, before_event=None):
        with self.snapshot() as connection:
            row = (
                connection.execute(
                    self.selection().where(
                        operation.c.workspace_id == workspace, operation.c.id == identifier
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            finalization = (
                self.finalization_review(connection, workspace, identifier)
                if self.finalization_review
                else ()
            )
            summary = self.summary(row, finalization)
            frozen = IntentEventData.model_validate_json(json.dumps(row["intent_data"]))
            if summary.guided_onboarding:
                authority_id, _, authority_actor = execution_authority(connection, row, frozen)
                grant = (
                    connection.execute(
                        select(administrator).where(
                            administrator.c.workspace_id == workspace,
                            administrator.c.id == authority_id,
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                summary = summary.model_copy(
                    update={
                        "responsible_administrator_id": authority_id,
                        "responsible_administrator_name": grant["display_name"]
                        if grant
                        else authority_actor.display_name,
                        "responsibility_revision": row["revision"],
                        "can_take_responsibility": bool(
                            actor_subject
                            and eligible(row, frozen.intent)
                            and row["responsible_actor_subject"] != actor_subject
                        ),
                    }
                )
            # Sort recorded completions by evidence time and keep unresolved work after them.
            step_event = audit_event.alias("step_event")
            step_tenancy = tenancy.alias("step_tenancy")
            steps = (
                connection.execute(
                    select(operation_step, step_tenancy.c.name.label("target_label"))
                    .select_from(operation_step)
                    .outerjoin(
                        step_event,
                        and_(
                            step_event.c.workspace_id == operation_step.c.workspace_id,
                            step_event.c.operation_id == operation_step.c.operation_id,
                            step_event.c.id == operation_step.c.evidence_event_id,
                        ),
                    )
                    .outerjoin(
                        step_tenancy,
                        and_(
                            step_tenancy.c.workspace_id == operation_step.c.workspace_id,
                            operation_step.c.command_kind.in_(
                                ("cost_collection", "configuration_check", "configuration_update")
                            ),
                            cast(step_tenancy.c.id, String)
                            == func.split_part(operation_step.c.step_key, ":", 2),
                        ),
                    )
                    .where(
                        operation_step.c.workspace_id == workspace,
                        operation_step.c.operation_id == identifier,
                        operation_step.c.intent_revision == row["current_intent_revision"],
                    )
                    .order_by(
                        func.coalesce(operation_step.c.verified_at, step_event.c.at)
                        .asc()
                        .nulls_last(),
                        operation_step.c.step_key,
                    )
                )
                .mappings()
                .all()
            )
            event_scope = (
                audit_event.c.workspace_id == workspace,
                audit_event.c.operation_id == identifier,
            )
            event_query = select(
                audit_event.c.id,
                audit_event.c.kind,
                audit_event.c.contract_version,
                audit_event.c.at,
                audit_event.c.data,
                audit_event.c.data_hash,
                audit_event.c.actor_subject,
                audit_event.c.actor_snapshot,
            ).where(*event_scope)
            if before_event is not None:
                # A cursor from another operation or workspace resolves as not found.
                marker = connection.execute(
                    select(audit_event.c.at, audit_event.c.id).where(
                        *event_scope, audit_event.c.id == before_event
                    )
                ).one_or_none()
                if marker is None:
                    return None
                event_query = event_query.where(
                    tuple_(audit_event.c.at, audit_event.c.id) < tuple_(marker.at, marker.id)
                )
            events = (
                connection.execute(
                    event_query.order_by(audit_event.c.at.desc(), audit_event.c.id.desc()).limit(51)
                )
                .mappings()
                .all()
            )
            step_views = [self.step(step) for step in steps]
            if (
                step_views
                and summary.provider_mode == "oci"
                and frozen.intent.kind == "configuration_update"
                and frozen.intent.change_kind in {"override_change", "repair"}
            ):
                # One initial attempt plus explicit resumes. Dispatch and outcome persistence
                # both touch the same step and must not be counted as separate attempts.
                resumes = connection.scalar(
                    select(func.count())
                    .select_from(audit_event)
                    .where(
                        audit_event.c.workspace_id == workspace,
                        audit_event.c.operation_id == identifier,
                        audit_event.c.kind == "configuration_retry",
                    )
                )
                step_views = [
                    step.model_copy(
                        update={
                            "attempt_number": 1 + resumes,
                            "state": "failed"
                            if summary.state == "failed"
                            and step.safe_code
                            in {"CONFIGURATION_REJECTED", "CONFIGURATION_REPAIR_STALE"}
                            else step.state,
                        }
                    )
                    if step.step_key.startswith("configuration:")
                    else step
                    for step in step_views
                ]
            return OperationDetail(
                creation_correction=creation_correction(connection, row, frozen.intent, steps),
                recovery_password=password_progress(connection, row, frozen.intent)
                if row["kind"] == "recovery_password"
                else None,
                notifications=list_for_operation(connection, workspace, identifier),
                operation=summary,
                steps=step_views,
                events=[self.event(event) for event in events[:50]],
                events_limited=len(events) > 50,
                events_before=events[49]["id"] if len(events) > 50 else None,
            )

    # Validate versioned outcomes before choosing a safe code; unknown results remain unknown.
    def step(self, row):
        if row.get("contract_version") == "oci-recovery-replacement-step-1":
            return OperationStepView(
                step_key=row["step_key"],
                state=row["state"],
                attempt_number=row["attempt_number"],
                verified_at=utc(row["verified_at"]),
                safe_code="OCI_RECOVERY_REPLACEMENT_STEP_VERIFIED"
                if row["state"] == "verified"
                else None,
            )
        outcome = (
            (
                SigningKeyEvidence
                if row["command_kind"] == "signing_key"
                else RecoveryPasswordEvidence
                if row["command_kind"] == "recovery_password"
                else RecoveryNetworkEvidence
                if row["command_kind"] == "recovery_network_repair"
                else PresenceCheckEvidence
                if row["command_kind"] == "required_user_check"
                else CostEvidence
                if row["command_kind"] == "cost_collection"
                else ConfigurationCheckEvidence
                if row["command_kind"] == "configuration_check"
                else ConfigurationOutcome
                if row["command_kind"] == "configuration_update"
                else OCI_TERMINATION_STEP_OUTCOMES.get(
                    row["last_outcome"].get("safe_code"), OciTerminationEvidence
                )
                if row["command_kind"] == "oci_onboarding"
                and row["contract_version"] == "oci-termination-1"
                else OciReadEvidence
                if row["command_kind"] == "oci_onboarding"
                and row["contract_version"] == "oci-read-1"
                else OciHandoffEvidence
                if row["command_kind"] == "oci_onboarding"
                and row["contract_version"] == "oci-handoff-1"
                else ChildSetupEvidence
                if row["command_kind"] == "oci_onboarding"
                and row["contract_version"] == "oci-setup-1"
                else BootstrapPreparationEvidence
                if row["command_kind"] == "oci_onboarding"
                and row["contract_version"] == "oci-bootstrap-1"
                else OciCreationEvidence
                if row["command_kind"] == "oci_onboarding"
                else OciFinalizationEvidence
                if row["command_kind"] == "onboarding"
                and row["step_key"] == "retire_temporary"
                and row["contract_version"] == "oci-finalization-1"
                else OnboardingEvidence
                if row["command_kind"] == "onboarding"
                else OrganizationActionOutcome
                if row["command_kind"] == "organization_action"
                else InspectionOutcome
            ).model_validate_json(json.dumps(row["last_outcome"]))
            if row["last_outcome"] is not None
            else None
        )
        return OperationStepView(
            step_key=row["step_key"],
            state="failed" if isinstance(outcome, OciTerminationRefusal) else row["state"],
            target_label=row.get("target_label"),
            attempt_number=row["attempt_number"],
            verified_at=utc(row["verified_at"]),
            safe_code=outcome.safe_code if outcome else None,
        )

    # Expose closed outcome codes only; immutable JSON itself stays private.
    def event(self, row):
        if canonical_hash(row["data"]) != row["data_hash"]:
            raise ValueError("INVALID_OPERATION_EVIDENCE")
        if (
            row["kind"] == "onboarding_outcome"
            and row.get("contract_version") == AUTOMATION_REPLACEMENT_VERSION
        ):
            if (
                row["actor_subject"] != AUTOMATION_REPLACEMENT_ACTOR
                or row["actor_snapshot"] != AUTOMATION_REPLACEMENT_ACTOR_SNAPSHOT
            ):
                raise ValueError("INVALID_OPERATION_EVIDENCE")
            AutomationReplacement.model_validate_json(json.dumps(row["data"]))
            return OperationEventView(
                kind=row["kind"],
                at=utc(row["at"]),
                safe_code=None,
                summary="Automation account replaced",
            )
        if row["kind"] == "onboarding_outcome" and row.get("contract_version") in {
            "oci-recovery-replacement-plan-1",
            "oci-recovery-replacement-step-1",
            "oci-recovery-replacement-1",
        }:
            if row["actor_subject"] != "otm-worker:recovery-replacement" or row[
                "actor_snapshot"
            ] != {
                "kind": "worker",
                "subject": "recovery-replacement",
            }:
                raise ValueError("INVALID_OPERATION_EVIDENCE")
            return OperationEventView(
                kind=row["kind"],
                at=utc(row["at"]),
                safe_code=None,
                summary="Recovery replacement checkpoint",
            )
        if (
            row["kind"] == "onboarding_outcome"
            and row.get("contract_version", "onboarding-1") not in ONBOARDING_OUTCOME_VERSIONS
        ):
            worker = (
                "oci-onboarding"
                if (row.get("contract_version") or "").startswith("oci-")
                else "organization"
            )
            if row.get("actor_subject") != f"otm-worker:{worker}" or row.get("actor_snapshot") != {
                "kind": "worker",
                "subject": worker,
            }:
                raise ValueError("INVALID_OPERATION_EVIDENCE")
            return OperationEventView(
                kind=row["kind"],
                at=utc(row["at"]),
                safe_code=None,
                summary="Historical onboarding record",
            )
        if row["kind"] == "recovery_password_disclosed":
            RecoveryDisclosureEvidence.model_validate_json(json.dumps(row["data"]))
        if row["kind"] == "email_delivery":
            NotificationEvidence.model_validate_json(json.dumps(row["data"]))
        if row["kind"] == "operation_responsibility_changed":
            ResponsibilityEvidence.model_validate_json(json.dumps(row["data"]))
        outcome = (
            (
                SigningKeyEvidence
                if row["kind"] == "signing_key_outcome"
                else SigningKeyRequestEvidence
                if row["kind"] == "signing_key_requested"
                else RecoveryPasswordEvidence
                if row["kind"] == "recovery_password_outcome"
                else RecoveryNetworkEvidence
                if row["kind"] == "recovery_network_outcome"
                else PresenceCheckEvidence
                if row["kind"] == "required_user_check_outcome"
                else CostEvidence
                if row["kind"] == "cost_collection_outcome"
                else ConfigurationCheckEvidence
                if row["kind"] == "configuration_check_outcome"
                else ConfigurationOutcome
                if row["kind"] == "configuration_outcome"
                else ConfigurationRetryEvidence
                if row["kind"] == "configuration_retry"
                else OciSetupApproval
                if row["kind"] == "onboarding_action"
                and row.get("contract_version") == "oci-approval-1"
                else OciPendingRegistryEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-registry-pending-1"
                else OciManagementGenesis
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-management-1"
                else OciFinalizationEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-finalization-1"
                else OciPasswordInstallation
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-password-install-1"
                else OciSignerEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-signer-1"
                else OciTerminationEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-termination-1"
                else OciReadEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-read-1"
                else OciHandoffEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-handoff-1"
                else ChildSetupEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-setup-1"
                else BootstrapPreparationEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-bootstrap-1"
                else OciCreationEvidence
                if row["kind"] == "onboarding_outcome"
                and row.get("contract_version") == "oci-creation-1"
                else OnboardingEvidence
                if row["kind"] in {"onboarding_action", "onboarding_outcome"}
                else OrganizationActionOutcome
                if row["kind"] == "organization_action_outcome"
                else InspectionOutcome
            ).model_validate_json(json.dumps(row["data"]))
            if row["kind"]
            in {
                "inspection_outcome",
                "configuration_outcome",
                "configuration_check_outcome",
                "cost_collection_outcome",
                "required_user_check_outcome",
                "recovery_network_outcome",
                "recovery_password_outcome",
                "signing_key_outcome",
                "signing_key_requested",
                "configuration_retry",
                "organization_action_outcome",
                "onboarding_action",
                "onboarding_outcome",
            }
            else None
        )
        return OperationEventView(
            summary=signing_event_summary(outcome)
            if isinstance(outcome, SigningKeyEvidence)
            else None,
            automation_keys=inventory_view(
                outcome.automation_keys,
                outcome.operation_id,
                outcome.automation_keys.checked_at
                if outcome.automation_keys
                else outcome.checked_at,
            )
            if isinstance(outcome, PresenceCheckEvidence)
            else None,
            kind=row["kind"],
            at=utc(row["at"]),
            safe_code=outcome.safe_code if outcome else None,
            user_checks=user_check_sections(outcome)
            if isinstance(outcome, PresenceCheckEvidence)
            else (),
        )
