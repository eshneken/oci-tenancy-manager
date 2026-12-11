"""Whole-child OCI termination using the existing registry, journal and native queue."""

import json
import re
from datetime import datetime, timedelta
from functools import cache
from math import ceil
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, model_validator
from sqlalchemy import select, update

from otm.configuration.service import require_published_baseline
from otm.contracts import Contract, Text
from otm.operations.contracts import IntentEventData, canonical_hash
from otm.operations.responsibility import execution_authority
from otm.providers.lifecycle import LifecycleCompletion
from otm.providers.read_backoff_oci import (
    SigningPropagationPending,
    signing_propagation_failure,
    uniform,
)
from otm.providers.termination_oci import (
    TerminationReceipt,
    TerminationRejected,
    TerminationTarget,
    TerminationUncertain,
    TerminationWorkRequest,
)
from otm.providers.termination_users_oci import TerminationUser, TerminationUserDeleteUnverified
from otm.storage.enqueue import RECOVERY_PASSWORD_TASK, InspectionEnqueuer
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import (
    administrator,
    audit_event,
    operation,
    operation_step,
    org_person,
    org_workspace,
    tenancy,
    tenancy_membership,
)
from otm.tenancies.contracts import ActionReceipt, LifecycleTarget, OrganizationIntent
from otm.tenancies.deletion import deletion_plan, publish_deletion, validate_deletion
from otm.tenancies.directory import registry_state
from otm.tenancies.onboarding import load_intent
from otm.tenancies.recovery_password_lifecycle import (
    cancel_queued_oci_recovery,
    require_termination_ready,
    retire_terminated_credentials,
)
from otm.tenancies.signing_keys import require_signing_admission
from otm.tenancies.termination_source_oci import require_registered_child

STEP = "oci:terminate_tenancy"
WAIT = "oci_termination_readback"
READBACK_DELAYS = (2, 4, 8, 16, 32, 64)
SLOW_READBACK_CAP = 300
USER_PURGE_READBACK_LIMIT = timedelta(minutes=20)


# A worker-authored positive readback is distinct from an accepted provider response.
class OciTerminationEvidence(Contract):
    contract_version: Literal["oci-termination-1"] = "oci-termination-1"
    safe_code: Literal["OCI_TERMINATION_ACKNOWLEDGED", "OCI_TERMINATION_INITIATED"]
    receipt: TerminationReceipt
    work_request: TerminationWorkRequest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # Readback evidence must match the original acknowledged request and frozen child exactly.
    @model_validator(mode="after")
    def exact_work_request(self):
        proof = self.work_request
        if proof is not None and (
            self.safe_code != "OCI_TERMINATION_INITIATED"
            or proof.work_request_id != self.receipt.work_request_id
            or proof.child_tenancy_ocid != self.receipt.target.child_tenancy_ocid
        ):
            raise ValueError("OCI_TERMINATION_WORK_REQUEST_UNVERIFIED")
        return self


# A refused request retains its safe correlation without claiming a successful initiation.
class OciTerminationRefusal(Contract):
    safe_code: Literal["OCI_TERMINATION_REJECTED"] = "OCI_TERMINATION_REJECTED"
    status: Literal[400, 401, 403, 404, 412]
    request_id: Text
    operator_reconciled: Literal[True] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # A 404 can be closed only after an operator explicitly accepts the reconciliation evidence.
    @model_validator(mode="after")
    def reviewed_ambiguity(self):
        if (self.status == 404) != (self.operator_reconciled is True):
            raise ValueError("OCI_TERMINATION_REFUSAL_REVIEW_REQUIRED")
        return self


# Unknown effects retain diagnostic metadata without making the request eligible for replay.
class OciTerminationUnverified(Contract):
    safe_code: Literal["OCI_TERMINATION_OUTCOME_UNVERIFIED"] = "OCI_TERMINATION_OUTCOME_UNVERIFIED"
    status: int | None
    provider_code: Text | None
    request_id: Text | None

    # OCI codes and IDs are opaque bounded tokens. Never retain arbitrary provider error content.
    @classmethod
    def from_error(cls, error):
        return cls(
            status=error.status
            if type(error.status) is int and 400 <= error.status <= 599
            else None,
            provider_code=error.code
            if isinstance(error.code, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", error.code)
            else None,
            request_id=error.request_id
            if isinstance(error.request_id, str)
            and re.fullmatch(r"[A-Za-z0-9_./:=+-]{1,256}", error.request_id)
            else None,
        )


# Route only an exact native whole-tenancy intent through the existing organization task.
class OciTenancyTermination:
    # Use the existing SQL authority lock order and an installation-bound parent adapter.
    def __init__(self, authority, runtime, provider, enqueuer, *, users_enabled=False):
        self.authority, self.runtime, self.provider = authority, runtime, provider
        self.engine, self.workspace, self.clock = (
            authority.engine,
            authority.workspace,
            authority.clock,
        )
        self.enqueuer = enqueuer
        self.users_enabled = users_enabled
        self.cleanup = None

    # Preparation never calls OCI from a web request or trusts names to infer ownership.
    def plan(self, connection, state, identifier):
        policy = self.current_policy()
        plan = deletion_plan(state, identifier, policy, provider_mode="oci")
        require_registered_child(connection, state.workspace, state.tenancies[identifier], policy)
        return plan

    # Reserve every current member and the child in the same commit as consent and the job.
    def admit(
        self,
        connection,
        state,
        command,
        person,
        principal,
        at,
        *,
        plan,
        request_digest,
        offboarding_parent=None,
        operation_id=None,
    ):
        workspace, child_id = state.workspace, command.tenancy_id
        policy = self.current_policy()
        child = state.tenancies[child_id]
        source = require_registered_child(connection, workspace, child, policy)
        require_published_baseline(connection, workspace, mode="oci")
        require_termination_ready(connection, workspace, (child_id,), cancel_queued_oci=True)
        require_signing_admission(connection, workspace, child_id, at)
        grant = (
            connection.execute(
                select(administrator).where(
                    administrator.c.workspace_id == workspace,
                    administrator.c.issuer == principal.actor.issuer,
                    administrator.c.subject == principal.actor.subject,
                )
            )
            .mappings()
            .one()
        )
        identifier, event_id = operation_id or uuid4(), uuid4()
        intent = OrganizationIntent(
            oci_offboarding_parent=offboarding_parent,
            workspace_id=workspace,
            policy_revision=policy.policy_revision,
            organization_id=policy.organization_id,
            parent_tenancy_ocid=policy.parent_tenancy_ocid,
            administrator_id=grant["id"],
            authorization_revision=grant["authorization_revision"],
            action="delete_tenancy",
            whole_tenancy_deletion=True,
            oci_termination_source=source,
            oci_termination_user_purge=True if self.users_enabled else None,
            target=LifecycleTarget(
                tenancy_ocid=child["tenancy_ocid"], person_id=person.id, display_name=child["name"]
            ),
            person_was_absent=bool(offboarding_parent) or person.absence_review,
            person_was_manager=person.known_manager,
            pending_tenancy_id=child_id,
            tenancy_kind=child["kind"],
            home_region=child["home_region"],
            associations=plan,
        )
        actor = principal.actor.model_dump(mode="json")
        data = IntentEventData(intent=intent, actor=principal.actor).model_dump(mode="json")
        connection.execute(
            operation.insert().values(
                id=identifier,
                workspace_id=workspace,
                kind="organization_action",
                initiating_actor_subject=principal.actor.key,
                initiating_actor_snapshot=actor,
                responsible_actor_subject=principal.actor.key,
                client_request_key=command.client_request_key,
                request_digest=request_digest,
                current_intent_revision=1,
                current_intent_event_id=event_id,
                state="queued",
                stage="Waiting to initiate tenancy termination",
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
                workspace_id=workspace,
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
            update(tenancy)
            .where(
                tenancy.c.workspace_id == workspace,
                tenancy.c.id == child_id,
            )
            .values(
                status="terminating",
                operation_id=identifier,
                last_operation_id=identifier,
                updated_at=at,
            )
        )
        connection.execute(
            update(tenancy_membership)
            .where(
                tenancy_membership.c.workspace_id == workspace,
                tenancy_membership.c.id.in_(tuple(item.id for item in plan)),
            )
            .values(status="removing", operation_id=identifier, updated_at=at)
        )
        connection.execute(
            update(org_person)
            .where(
                org_person.c.workspace_id == workspace,
                org_person.c.id.in_({item.person_id for item in plan}),
            )
            .values(pending_operation_id=offboarding_parent or identifier)
        )
        self.advance_registry(connection)
        self.enqueuer.enqueue(connection, identifier)
        return ActionReceipt(
            operation_id=identifier, state="queued", provider_mode="oci", accepted_at=at
        )

    # Classification authenticates stored intent before the creation worker can handle the job.
    def handles(self, identifier):
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(operation).where(
                        operation.c.workspace_id == self.workspace,
                        operation.c.id == identifier,
                        operation.c.kind == "organization_action",
                    )
                )
                .mappings()
                .one_or_none()
            )
            return (
                row is not None
                and load_intent(
                    connection, row, onboarding_only=False
                ).intent.oci_termination_source
                is not None
            )

    # A pending step is always bound to the original operation and intent event.
    def step(self, connection, row):
        return (
            connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.intent_revision == row["current_intent_revision"],
                    operation_step.c.intent_event_id == row["current_intent_event_id"],
                    operation_step.c.step_key == STEP,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )

    # Provider and journal target IDs come only from the accepted immutable intent.
    def target(self, identifier, intent):
        return TerminationTarget(
            operation_id=identifier,
            organization_id=intent.organization_id,
            parent_tenancy_ocid=intent.parent_tenancy_ocid,
            child_tenancy_ocid=intent.target.tenancy_ocid,
        )

    # Scope and active entitlement are checked before each OCI read and immediately before DELETE.
    def guard(self, connection, row, frozen):
        intent = frozen.intent
        policy = self.current_policy()
        actor_id, revision, actor = execution_authority(connection, row, frozen)
        grant = connection.execute(
            select(administrator.c.id).where(
                administrator.c.workspace_id == self.workspace,
                administrator.c.id == actor_id,
                administrator.c.status == "active",
                administrator.c.authorization_revision == revision,
                administrator.c.issuer == actor.issuer,
                administrator.c.subject == actor.subject,
            )
        ).scalar_one_or_none()
        if (
            grant is None
            or policy.policy_revision != intent.policy_revision
            or intent.oci_termination_source is None
        ):
            raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")
        state = registry_state(connection, self.workspace)
        if getattr(intent, "oci_offboarding_parent", None):
            from otm.tenancies.offboarding_oci import require_offboarding_child

            require_offboarding_child(connection, state, intent, row["id"])
        validate_deletion(state, intent, row["id"], provider_mode="oci")
        child_id = intent.pending_tenancy_id
        child = state.tenancies[child_id]
        if (
            child["home_region"] != intent.home_region
            or require_registered_child(connection, self.workspace, child, policy)
            != intent.oci_termination_source
        ):
            raise OrganizationConflict("REGISTERED_CHILD_REQUIRED")
        queued_recovery = require_termination_ready(
            connection, self.workspace, (child_id,), cancel_queued_oci=True
        )
        require_signing_admission(connection, self.workspace, child_id, self.clock())
        require_published_baseline(connection, self.workspace, mode="oci")
        return state, queued_recovery

    # Pausing provider execution invalidates a pending termination before it can dispatch.
    def current_policy(self):
        scope = self.runtime.policy()
        if scope.execution_paused:
            raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")
        return scope.policy

    # A stored acknowledgment permits only readback and must match the original target.
    def retained_receipt(self, connection, row, step, target):
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == row["id"],
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-termination-1",
                    audit_event.c.actor_subject == "otm-worker:oci-onboarding",
                )
            )
            .mappings()
            .one()
        )
        evidence = OciTerminationEvidence.model_validate_json(json.dumps(event["data"]))
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or evidence.safe_code != "OCI_TERMINATION_ACKNOWLEDGED"
            or evidence.receipt.target != target
        ):
            raise ValueError("OCI_TERMINATION_RECEIPT_INVALID")
        return evidence.receipt

    # Only a fresh unclaimed operation owns DELETE. A replay can only consume a retained receipt.
    def run(self, identifier):
        if self.cleanup is not None and self.completed(identifier):
            self.cleanup.run(identifier)
            return
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            if row["state"] not in {"queued", "running", "waiting"}:
                return
            frozen = load_intent(connection, row, onboarding_only=False)
            intent = frozen.intent
            target = self.target(identifier, intent)
            step = self.step(connection, row)
            receipt = None
            if step is None:
                attempt = uuid4()
                connection.execute(
                    operation_step.insert().values(
                        workspace_id=self.workspace,
                        operation_id=identifier,
                        step_key=STEP,
                        intent_revision=row["current_intent_revision"],
                        intent_event_id=row["current_intent_event_id"],
                        command_kind="oci_onboarding",
                        contract_version="oci-termination-1",
                        inputs={},
                        state="running",
                        execution_generation=1,
                        attempt_number=1,
                        current_attempt_id=attempt,
                        effect_knowledge="none",
                    )
                )
            elif step["evidence_event_id"] is not None:
                if row["state"] == "waiting" and self.clock() < datetime.fromisoformat(
                    step["inputs"]["readback_at"]
                ):
                    return
                attempt = step["current_attempt_id"]
                receipt = self.retained_receipt(connection, row, step, target)
            else:
                self.finish_failure(connection, row, intent, step)
                return
            self.transition(
                connection,
                row,
                state="running",
                stage="Initiate tenancy termination",
                wait_reason=None,
            )

        # The native lock prevents overlap; the attempt is independently checked on every callback.
        def guard():
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                self.guard(connection, row, frozen)

        preflight = None

        # Check the purge can proceed before the irreversible tenancy request. This is read-only.
        def before_send():
            nonlocal preflight
            if intent.oci_termination_user_purge:
                preflight = prepare_users().inventory()
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                _, queued_recovery = self.guard(connection, row, frozen)
                if step["effect_knowledge"] != "none":
                    raise ValueError("OCI_TERMINATION_ALREADY_DISPATCHED")
                inputs = step["inputs"]
                if queued_recovery is not None:
                    rotation, due = queued_recovery
                    cancel_queued_oci_recovery(connection, rotation, self.enqueuer.queue)
                    inputs = {
                        **inputs,
                        "cancelled_rotation": str(rotation),
                        "rotation_due_at": due.isoformat(),
                    }
                self.update_step(connection, row, step, effect_knowledge="unknown", inputs=inputs)
                self.transition(connection, row, effect_knowledge="unknown")

        assignment = SimpleNamespace(
            tenancy_id=intent.pending_tenancy_id,
            tenancy_ocid=target.child_tenancy_ocid,
            parent_tenancy_ocid=target.parent_tenancy_ocid,
            organization_id=target.organization_id,
            home_region=intent.home_region,
        )

        # Share one bound child signer across termination, accepted work and user removal.
        @cache
        def prepare_writer():
            return self.runtime.termination_client(assignment, guard)

        # Preflight and same-delivery purge reuse the same signed child domain clients.
        @cache
        def prepare_users():
            return self.runtime.termination_users(assignment, prepare_writer)

        purge_scope = None
        try:
            if intent.oci_termination_user_purge and not self.users_enabled:
                raise ValueError("OCI_TERMINATION_USER_PURGE_UNAVAILABLE")
            if receipt is None:
                receipt = self.provider.initiate(
                    target,
                    read_guard=guard,
                    before_send=before_send,
                    prepare_writer=prepare_writer,
                )
                with self.engine.begin() as connection:
                    row, step = self.current_attempt(connection, identifier, attempt)
                    event = self.authority._audit(
                        connection,
                        row,
                        OciTerminationEvidence(
                            safe_code="OCI_TERMINATION_ACKNOWLEDGED",
                            receipt=receipt,
                        ),
                    )
                    self.update_step(connection, row, step, evidence_event_id=event)
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                purge_scope = step["inputs"].get("user_purge_initiation")
            if purge_scope is None:
                confirmed = self.provider.initiated(receipt, guard, prepare_writer=prepare_writer)
            else:
                saved = purge_scope["work_request"]
                confirmed = (
                    TerminationWorkRequest.model_validate_json(json.dumps(saved))
                    if saved is not None
                    else True
                )
            work_request = confirmed if isinstance(confirmed, TerminationWorkRequest) else None
            if confirmed and intent.oci_termination_user_purge:
                if purge_scope is None:
                    purge_scope = {
                        "at": self.clock().isoformat(),
                        "work_request": work_request.model_dump(mode="json")
                        if work_request is not None
                        else None,
                    }
                    with self.engine.begin() as connection:
                        row, step = self.current_attempt(connection, identifier, attempt)
                        self.guard(connection, row, frozen)
                        self.update_step(
                            connection,
                            row,
                            step,
                            inputs={**step["inputs"], "user_purge_initiation": purge_scope},
                        )
                self.verify_user_purge(
                    identifier,
                    attempt,
                    frozen,
                    prepare_users,
                    preflight,
                )
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                state, _ = self.guard(connection, row, frozen)
                if confirmed:
                    self.finish_success(
                        connection,
                        row,
                        step,
                        intent,
                        state,
                        receipt,
                        work_request=work_request,
                    )
                else:
                    self.defer(connection, row, step)
        except TerminationRejected as rejection:
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                self.finish_failure(
                    connection,
                    row,
                    intent,
                    step,
                    rejection=OciTerminationRefusal(
                        status=rejection.status, request_id=rejection.request_id
                    ),
                )
        except TerminationUncertain as error:
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                self.finish_failure(
                    connection,
                    row,
                    intent,
                    step,
                    uncertainty=OciTerminationUnverified.from_error(error),
                )
        except Exception as error:
            # A failed publish rolls back its whole transaction and retains any original receipt.
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                if (
                    purge_scope is not None
                    and self.clock()
                    < datetime.fromisoformat(purge_scope["at"]) + USER_PURGE_READBACK_LIMIT
                    and (
                        isinstance(error, SigningPropagationPending)
                        or signing_propagation_failure(error)
                    )
                ):
                    self.guard(connection, row, frozen)
                    self.defer(connection, row, step)
                else:
                    self.finish_failure(
                        connection,
                        row,
                        intent,
                        step,
                        user_purge=purge_scope is not None,
                        user_delete_status=(
                            error.status
                            if isinstance(error, TerminationUserDeleteUnverified)
                            else None
                        ),
                    )

    # Seal the scoped provider roster and fence each deletion before sending it.
    def verify_user_purge(self, identifier, attempt, frozen, prepare_users, preflight):
        with self.engine.begin() as connection:
            row, step = self.current_attempt(connection, identifier, attempt)
            inputs = step["inputs"]
            if inputs.get("user_purge_verified") is True:
                return
        users = prepare_users()
        observed = users.inventory() if preflight is None else preflight
        recorded = inputs.get("user_purge_plan")
        if recorded is None:
            recorded = {key: value.model_dump(mode="json") for key, value in observed.items()}
            with self.engine.begin() as connection:
                row, step = self.current_attempt(connection, identifier, attempt)
                self.guard(connection, row, frozen)
                if step["inputs"] != inputs:
                    raise ValueError("OCI_TERMINATION_USER_PURGE_CHANGED")
                self.update_step(
                    connection,
                    row,
                    step,
                    inputs={**inputs, "user_purge_plan": recorded},
                )
        planned = {
            key: TerminationUser.model_validate_json(json.dumps(data))
            for key, data in recorded.items()
        }
        sent = set(inputs.get("user_purge_sent", ()))
        if (
            not sent.issubset(planned)
            or any(key != item.key for key, item in planned.items())
            or any(
                key not in planned
                or planned[key].user_ocid != item.user_ocid
                or key not in sent
                and planned[key] != item
                for key, item in observed.items()
            )
        ):
            raise ValueError("OCI_TERMINATION_USER_PURGE_CHANGED")
        if sent & observed.keys():
            raise SigningPropagationPending()
        for item in observed.values():
            users.delete(
                item,
                lambda item=item: self.claim_user_delete(
                    identifier,
                    attempt,
                    frozen,
                    item,
                    recorded,
                ),
            )
        if observed or preflight is not None:
            remaining = users.inventory()
            if any(
                key not in planned or planned[key].user_ocid != item.user_ocid
                for key, item in remaining.items()
            ):
                raise ValueError("OCI_TERMINATION_USER_PURGE_CHANGED")
            if remaining:
                raise SigningPropagationPending()
        with self.engine.begin() as connection:
            row, step = self.current_attempt(connection, identifier, attempt)
            self.guard(connection, row, frozen)
            self.update_step(
                connection,
                row,
                step,
                inputs={**step["inputs"], "user_purge_verified": True},
            )

    # A replay after possible egress may only verify the deletion, even if no response survived.
    def claim_user_delete(self, identifier, attempt, frozen, item, recorded):
        with self.engine.begin() as connection:
            row, step = self.current_attempt(connection, identifier, attempt)
            self.guard(connection, row, frozen)
            inputs = step["inputs"]
            sent = inputs.get("user_purge_sent", [])
            if (
                inputs.get("user_purge_plan") != recorded
                or recorded.get(item.key) != item.model_dump(mode="json")
                or item.key in sent
                or "user_purge_initiation" not in inputs
                or step["evidence_event_id"] is None
                or step["effect_knowledge"] != "unknown"
            ):
                raise ValueError("OCI_TERMINATION_USER_PURGE_CHANGED")
            self.update_step(
                connection,
                row,
                step,
                inputs={**inputs, "user_purge_sent": [*sent, item.key]},
            )

    # Dispatch terminal operation deliveries to their separate cleanup capability.
    def completed(self, identifier):
        with self.engine.connect() as connection:
            return (
                connection.scalar(
                    select(operation.c.state).where(
                        operation.c.workspace_id == self.workspace,
                        operation.c.id == identifier,
                    )
                )
                == "succeeded"
            )

    # Bind writes to the original running attempt, including receipt publication after egress.
    def current_attempt(self, connection, identifier, attempt):
        row = self.authority._locked(connection, identifier)
        step = self.step(connection, row)
        if (
            row["state"] != "running"
            or step is None
            or step["state"] != "running"
            or step["current_attempt_id"] != attempt
        ):
            raise ValueError("OCI_TERMINATION_ATTEMPT_CHANGED")
        return row, step

    # An acknowledged but pending termination stays Waiting. After the short checks, poll the
    # exact receipt at a slower cadence without spending a worker slot or repeating DELETE.
    def defer(self, connection, row, step):
        count = step["inputs"].get("readback_count", 0)
        cap = READBACK_DELAYS[count] if count < len(READBACK_DELAYS) else SLOW_READBACK_CAP
        delay = ceil(uniform(cap / 2, cap))
        self.update_step(
            connection,
            row,
            step,
            inputs={
                **step["inputs"],
                "readback_count": min(count + 1, len(READBACK_DELAYS)),
                "readback_at": (self.clock() + timedelta(seconds=delay)).isoformat(),
            },
        )
        self.transition(
            connection,
            row,
            state="waiting",
            stage="Verify tenancy termination initiation",
            wait_reason=WAIT,
        )
        self.enqueuer.enqueue(connection, row["id"], delay_seconds=delay, deduplicate=True)

    # Verified worker evidence precedes membership, binding and credential retirement atomically.
    def finish_success(self, connection, row, step, intent, state, receipt, *, work_request=None):
        at = self.clock()
        proof = OciTerminationEvidence(
            safe_code="OCI_TERMINATION_INITIATED", receipt=receipt, work_request=work_request
        )
        event = self.authority._audit(connection, row, proof)
        self.update_step(
            connection,
            row,
            step,
            state="verified",
            effect_knowledge="known",
            verified_at=at,
            evidence_event_id=event,
            last_outcome=proof.model_dump(mode="json"),
        )
        publish_deletion(
            connection, state, intent, LifecycleCompletion(), row["id"], at, provider_mode="oci"
        )
        rotation = step["inputs"].get("cancelled_rotation")
        retire_terminated_credentials(
            connection,
            self.workspace,
            (intent.pending_tenancy_id,),
            at,
            cancelled_oci_rotation=UUID(rotation) if rotation else None,
        )
        self.advance_registry(connection)
        self.transition(
            connection,
            row,
            state="succeeded",
            stage="Termination initiated",
            effect_knowledge="known",
            wait_reason=None,
            completed_at=at,
        )
        if self.cleanup is not None and intent.oci_termination_user_purge:
            if step["inputs"].get("user_purge_verified") is not True:
                raise ValueError("OCI_TERMINATION_USER_PURGE_UNVERIFIED")
            self.cleanup.enqueue(
                connection,
                row,
                at,
                work_request.started_at if work_request else None,
            )

    # Unknown egress keeps the cancelled delivery fenced; a correlated refusal restores the
    # original rotation and releases reservations without sending DELETE again.
    def finish_failure(
        self,
        connection,
        row,
        intent,
        step,
        *,
        rejection=None,
        uncertainty=None,
        user_purge=False,
        user_delete_status=None,
    ):
        rejected = (
            rejection is not None
            and step["effect_knowledge"] == "unknown"
            and step["evidence_event_id"] is None
        )
        unknown = step["effect_knowledge"] == "unknown" and not rejected
        effect = "unknown" if unknown else "none"
        outcome = (
            rejection.model_dump(mode="json")
            if rejected
            else uncertainty.model_dump(mode="json")
            if uncertainty is not None and unknown
            else {"safe_code": "OCI_TERMINATION_USER_PURGE_UNVERIFIED"}
            if user_purge and unknown
            else step.get("last_outcome")
        )
        if user_purge and unknown and user_delete_status is not None:
            outcome = {**outcome, "provider_status": user_delete_status}
        self.update_step(
            connection,
            row,
            step,
            state="needs_attention",
            effect_knowledge=effect,
            last_outcome=outcome,
        )
        if rejected:
            # The registry trigger requires the running operation and step to both prove no effect.
            self.transition(connection, row, effect_knowledge="none")
            row = {**row, "revision": row["revision"] + 1}
        if not unknown:
            identifier = row["id"]
            connection.execute(
                update(tenancy)
                .where(
                    tenancy.c.workspace_id == self.workspace,
                    tenancy.c.id == intent.pending_tenancy_id,
                    tenancy.c.operation_id == identifier,
                )
                .values(status="active", operation_id=None)
            )
            connection.execute(
                update(tenancy_membership)
                .where(
                    tenancy_membership.c.workspace_id == self.workspace,
                    tenancy_membership.c.tenancy_id == intent.pending_tenancy_id,
                    tenancy_membership.c.operation_id == identifier,
                )
                .values(status="active", operation_id=None)
            )
            connection.execute(
                update(org_person)
                .where(
                    org_person.c.workspace_id == self.workspace,
                    org_person.c.pending_operation_id == identifier,
                    org_person.c.id.in_({item.person_id for item in intent.associations}),
                )
                .values(pending_operation_id=None)
            )
            self.advance_registry(connection)
            rotation = step["inputs"].get("cancelled_rotation")
            if rejected and rotation is not None:
                due = datetime.fromisoformat(step["inputs"]["rotation_due_at"])
                recovery = InspectionEnqueuer(self.enqueuer.queue, task=RECOVERY_PASSWORD_TASK)
                recovery.enqueue(
                    connection,
                    UUID(rotation),
                    delay_seconds=max(0, ceil((due - self.clock()).total_seconds())),
                )
        self.transition(
            connection,
            row,
            state="needs_attention" if unknown else "failed",
            stage=(
                "Verify tenancy termination before retrying"
                if unknown
                else "OCI rejected tenancy termination"
                if rejected
                else "Tenancy termination was blocked before dispatch"
            ),
            effect_knowledge=effect,
            wait_reason=None,
            completed_at=None if unknown else self.clock(),
        )

    # State changes remain isolated to the exact operation revision and scoped session workspace.
    def transition(self, connection, row, **values):
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == self.workspace,
                operation.c.id == row["id"],
                operation.c.revision == row["revision"],
            )
            .values(**values, revision=row["revision"] + 1, updated_at=self.clock())
        )

        notifications = getattr(self.authority, "notifications", None)
        if notifications is not None and "state" in values:
            notifications.stage_operation(connection, row, self.clock())

    # A worker cannot use a finished or alternate intent step as its writable receipt.
    def update_step(self, connection, row, step, **values):
        connection.execute(
            update(operation_step)
            .where(
                operation_step.c.workspace_id == self.workspace,
                operation_step.c.operation_id == row["id"],
                operation_step.c.intent_revision == row["current_intent_revision"],
                operation_step.c.step_key == STEP,
                operation_step.c.current_attempt_id == step["current_attempt_id"],
            )
            .values(**values)
        )

    # Registry revisions invalidate stale membership confirmation while preserving source inputs.
    def advance_registry(self, connection):
        connection.execute(
            update(org_workspace)
            .where(
                org_workspace.c.id == self.workspace,
            )
            .values(registry_revision=org_workspace.c.registry_revision + 1)
        )
