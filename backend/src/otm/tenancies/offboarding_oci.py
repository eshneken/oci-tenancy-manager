"""Group existing OCI tenancy jobs under one employee offboarding decision."""

from uuid import uuid4

from sqlalchemy import func, select, update

from otm.configuration.service import require_published_baseline
from otm.operations.contracts import IntentEventData, canonical_hash
from otm.operations.responsibility import execution_authority
from otm.organization.reviews import add_change
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import administrator, audit_event, operation, org_person, org_workspace
from otm.tenancies.contracts import (
    ActionReceipt,
    LifecycleTarget,
    OrganizationAction,
    OrganizationIntent,
)
from otm.tenancies.directory import association_view, registry_state
from otm.tenancies.onboarding import load_intent


# A fresh feed can stop new destructive writes even after an operator accepted the plan.
def require_departed(state, person_id, reservation):
    person = state.people.get(person_id)
    control = state.controls.get(person_id)
    if (
        person is None
        or control is None
        or control["pending_operation_id"] != reservation
        or control["directory_status"] == "merged"
        or person.email in state.supplied
        or person.email == state.config.policy.root_email
    ):
        raise OrganizationConflict("OCI_OFFBOARDING_CONTEXT_CHANGED")
    return person


# Prove the linked parent before every child guard; the UUID alone does not establish authority.
def require_offboarding_child(connection, state, intent, identifier):
    parent = intent.oci_offboarding_parent
    require_departed(state, intent.target.person_id, parent)
    if (
        connection.scalar(
            select(func.otm_oci_lifecycle_person_reservation(state.workspace, identifier))
        )
        != parent
    ):
        raise OrganizationConflict("OCI_OFFBOARDING_CHILD_CHANGED")


# Admit and reserve every reviewed action atomically before any OCI worker can see it.
def admit_offboarding(workflow, connection, state, command, person, principal, at):
    settings, profile = workflow.profile()
    require_published_baseline(connection, state.workspace, mode="oci")
    require_departed(state, person.id, None)
    links = {link["id"]: link for link in state.associations(person=person.id)}
    if (
        not command.confirm_destructive
        or not links
        or len(command.plan) != len(links)
        or {item.association_id for item in command.plan} != set(links)
    ):
        raise OrganizationConflict("REVIEW_ALL_ASSOCIATIONS")

    identifier, event_id = uuid4(), uuid4()
    children, retained = [], []
    for choice in command.plan:
        link = links[choice.association_id]
        child = state.tenancies[link["tenancy_id"]]
        if (
            choice.action not in association_view(state, link).actions
            or link["status"] != "active"
            or child["status"] != "active"
            or child["operation_id"] is not None
            or child["provider_mode"] != "oci"
            or child["parent_tenancy_ocid"] != settings.oci.tenancy_ocid
            or child["organization_id"] != profile.organization_id
            or child["tenancy_ocid"] == settings.oci.tenancy_ocid
        ):
            raise OrganizationConflict("ASSOCIATION_PLAN_CHANGED")
        if choice.action == "keep":
            retained.append(link["id"])
            continue
        if child["kind"] == "shared" and not command.confirm_shared:
            raise OrganizationConflict("SHARED_CONFIRMATION_REQUIRED")
        deletion = None
        if choice.action == "delete":
            deletion = workflow._deletion_plan(connection, state, child["id"])
            if any(item.person_was_manager for item in deletion) and not command.confirm_manager:
                raise OrganizationConflict("MANAGER_CONFIRMATION_REQUIRED")
            if workflow.termination.users_enabled and command.confirm_oci_user_purge is not True:
                raise OrganizationConflict("TENANCY_DELETION_CONFIRMATION_REQUIRED")
        if choice.former_owner_disposition == "keep_member":
            retained.append(link["id"])
        child_command = OrganizationAction(
            action={
                "delete": "delete_tenancy",
                "transfer": "transfer_owner",
                "remove": "remove_member",
            }[choice.action],
            client_request_key=uuid4(),
            context=command.context,
            person_id=person.id,
            tenancy_id=child["id"],
            recipient_person_id=choice.recipient_person_id,
            former_owner_disposition=choice.former_owner_disposition,
            confirm_destructive=True,
            confirm_manager=command.confirm_manager,
            confirm_shared=command.confirm_shared,
        )
        children.append((uuid4(), child_command, deletion))

    grant = connection.execute(
        select(administrator.c.id, administrator.c.authorization_revision).where(
            administrator.c.workspace_id == state.workspace,
            administrator.c.issuer == principal.actor.issuer,
            administrator.c.subject == principal.actor.subject,
            administrator.c.status == "active",
        )
    ).one()
    intent = OrganizationIntent(
        workspace_id=state.workspace,
        action="offboard_person",
        oci_offboarding_children=tuple(child_id for child_id, _, _ in children),
        oci_offboarding_retained=tuple(retained),
        policy_revision=profile.policy_revision,
        organization_id=profile.organization_id,
        parent_tenancy_ocid=settings.oci.tenancy_ocid,
        administrator_id=grant.id,
        authorization_revision=grant.authorization_revision,
        target=LifecycleTarget(person_id=person.id, display_name=person.full_name or person.email),
        person_was_absent=True,
        person_was_manager=person.known_manager,
    )
    actor = principal.actor.model_dump(mode="json")
    data = IntentEventData(intent=intent, actor=principal.actor).model_dump(mode="json")
    connection.execute(
        operation.insert().values(
            id=identifier,
            workspace_id=state.workspace,
            kind="organization_action",
            initiating_actor_subject=principal.actor.key,
            initiating_actor_snapshot=actor,
            responsible_actor_subject=principal.actor.key,
            client_request_key=command.client_request_key,
            request_digest=canonical_hash(command.model_dump(mode="json")),
            current_intent_revision=1,
            current_intent_event_id=event_id,
            state="queued",
            stage="Waiting for reviewed tenancy actions",
            effect_knowledge="none",
            revision=1,
            accepted_at=at,
            created_at=at,
            updated_at=at,
        )
    )
    connection.execute(
        audit_event.insert().values(
            id=event_id,
            workspace_id=state.workspace,
            operation_id=identifier,
            intent_revision=1,
            actor=principal.actor.key,
            actor_subject=principal.actor.key,
            actor_snapshot=actor,
            kind="operation_intent",
            at=at,
            contract_version="organization-action-1",
            data=data,
            data_hash=canonical_hash(data),
        )
    )
    connection.execute(
        update(org_person)
        .where(org_person.c.workspace_id == state.workspace, org_person.c.id == person.id)
        .values(pending_operation_id=identifier)
    )
    for child_id, child_command, deletion in children:
        workflow._admit(
            connection,
            state,
            child_command,
            person,
            None,
            principal,
            at,
            deletion_plan=deletion,
            request_digest=canonical_hash(child_command.model_dump(mode="json"))
            if deletion
            else None,
            offboarding_parent=identifier,
            operation_id=child_id,
        )
    advance_registry(connection, state.workspace)
    workflow.enqueuer.enqueue(connection, identifier)
    receipt = ActionReceipt(
        operation_id=identifier, state="queued", provider_mode="oci", accepted_at=at
    )
    workflow._audit_decision(connection, state, command, principal.actor, at, person, receipt)
    return receipt


# Bump the registry revision so a previously opened person preview cannot replace this decision.
def advance_registry(connection, workspace):
    connection.execute(
        update(org_workspace)
        .where(org_workspace.c.id == workspace)
        .values(registry_revision=org_workspace.c.registry_revision + 1)
    )


# Settle an aggregate from authenticated child outcomes. This worker never calls OCI.
class OciOffboardingWorker:
    # Use the existing lifecycle authority lock and the same native queue as the child actions.
    def __init__(self, authority, workflow):
        self.authority = authority
        self.workflow = workflow

    # Load only organization intents from the selected workspace before entering the lifecycle.
    def locate(self, identifier):
        with self.authority.engine.connect() as connection:
            row = (
                connection.execute(
                    select(operation).where(
                        operation.c.workspace_id == self.authority.workspace,
                        operation.c.id == identifier,
                        operation.c.kind == "organization_action",
                    )
                )
                .mappings()
                .one_or_none()
            )
            return load_intent(connection, row, onboarding_only=False).intent if row else None

    # Directory effects still require the accepting administrator's current, exact policy grant.
    def allowed_to_settle(self, connection, row, frozen):
        intent = frozen.intent
        try:
            settings, profile = self.workflow.profile()
            require_published_baseline(connection, row["workspace_id"], mode="oci")
            admin_id, revision, actor = execution_authority(connection, row, frozen)
        except (OrganizationConflict, ValueError):
            return False
        if (
            profile.policy_revision != intent.policy_revision
            or profile.organization_id != intent.organization_id
            or settings.oci.tenancy_ocid != intent.parent_tenancy_ocid
        ):
            return False
        return (
            connection.scalar(
                select(administrator.c.id).where(
                    administrator.c.workspace_id == row["workspace_id"],
                    administrator.c.id == admin_id,
                    administrator.c.authorization_revision == revision,
                    administrator.c.status == "active",
                    administrator.c.issuer == actor.issuer,
                    administrator.c.subject == actor.subject,
                )
            )
            is not None
        )

    # The same parent delivery can be repeated without repeating any completed child effects.
    def run(self, identifier):
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            frozen = load_intent(connection, row, onboarding_only=False)
            intent = frozen.intent
            children = intent.oci_offboarding_children
            if children is None or row["state"] in {"succeeded", "failed", "cancelled"}:
                return
            child_rows = (
                connection.execute(
                    select(operation).where(
                        operation.c.workspace_id == row["workspace_id"],
                        operation.c.id.in_(children),
                    )
                )
                .mappings()
                .all()
            )
            if len(child_rows) != len(children) or any(
                load_intent(connection, child, onboarding_only=False).intent.oci_offboarding_parent
                != identifier
                for child in child_rows
            ):
                raise ValueError("OCI_OFFBOARDING_CHILD_CHANGED")
            successes = sum(
                child["state"] == "succeeded" and child["effect_knowledge"] == "known"
                for child in child_rows
            )
            uncertain = any(child["effect_knowledge"] == "unknown" for child in child_rows)
            at = self.authority.clock()
            if any(child["state"] in {"queued", "running", "waiting"} for child in child_rows):
                self.transition(
                    connection,
                    row,
                    at,
                    "waiting",
                    f"Waiting for tenancy actions ({successes} of {len(children)} completed)",
                    "unknown" if uncertain else "known" if successes else "none",
                )
                self.workflow.enqueuer.enqueue(
                    connection, identifier, delay_seconds=15, deduplicate=True
                )
                return
            if uncertain or any(child["state"] == "needs_attention" for child in child_rows):
                self.transition(
                    connection,
                    row,
                    at,
                    "needs_attention",
                    "Verify the held tenancy action before continuing offboarding",
                    "unknown",
                )
                return
            state = registry_state(connection, row["workspace_id"])
            try:
                person = require_departed(state, intent.target.person_id, identifier)
            except OrganizationConflict:
                person = None
            remaining = {item["id"] for item in state.associations(person=intent.target.person_id)}
            complete = (
                person is not None
                and successes == len(children)
                and remaining == set(intent.oci_offboarding_retained)
                and self.allowed_to_settle(connection, row, frozen)
            )
            if complete:
                connection.execute(
                    update(org_person)
                    .where(
                        org_person.c.workspace_id == state.workspace, org_person.c.id == person.id
                    )
                    .values(
                        directory_status="outside" if remaining else "offboarded",
                        setup_required=False,
                        removed_capture_at=state.head.source_captured_at,
                    )
                )
                self.workflow._close_related(
                    connection, state, (person.id,), intent.action, at, identifier, include_lob=True
                )
                add_change(
                    connection,
                    state.workspace,
                    state.head,
                    person,
                    "LIFECYCLE_COMPLETED",
                    at,
                    {
                        "action": intent.action,
                        "operation_id": str(identifier),
                        "provider_mode": "oci",
                    },
                )
            connection.execute(
                update(org_person)
                .where(
                    org_person.c.workspace_id == state.workspace,
                    org_person.c.pending_operation_id == identifier,
                )
                .values(pending_operation_id=None)
            )
            advance_registry(connection, state.workspace)
            self.transition(
                connection,
                row,
                at,
                "succeeded" if complete else "failed",
                "Employee offboarding completed"
                if complete
                else "Review remaining associations to continue offboarding",
                "known" if complete or successes else "none",
                completed_at=at,
            )

    # Publish the result in the existing operation directory without inventing a provider step.
    def transition(self, connection, row, at, state, stage, effect, *, completed_at=None):
        if (row["state"], row["stage"], row["effect_knowledge"]) == (state, stage, effect):
            return
        connection.execute(
            update(operation)
            .where(operation.c.workspace_id == row["workspace_id"], operation.c.id == row["id"])
            .values(
                state=state,
                stage=stage,
                effect_knowledge=effect,
                revision=row["revision"] + 1,
                updated_at=at,
                completed_at=completed_at,
            )
        )
        notifications = getattr(self.authority, "notifications", None)
        if notifications is not None:
            notifications.stage_operation(connection, row, at)
