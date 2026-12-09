"""Run the exact admitted recovery replacement on the existing native repair queue."""

import json
import logging
from datetime import datetime, timedelta
from math import ceil
from traceback import walk_tb
from uuid import uuid4

from sqlalchemy import select, update

from otm.operations.contracts import canonical_hash
from otm.providers.oci_write_transport import OciWriteThrottled
from otm.providers.onboarding_identity_oci import ChildUserCreateThrottled, ChildUserRequest
from otm.providers.presence_details_oci import OciPresenceDetails
from otm.providers.read_backoff_oci import READ_DELAYS, read_failure_details, throttle_delay
from otm.providers.recovery_network import RecoveryNetworkOutcome
from otm.providers.recovery_network_oci import console_receipt
from otm.providers.recovery_replacement_oci import OciRecoveryReplacement, RecoveryReplacementPlan
from otm.providers.required_user_contracts import InspectRequiredUser, RequiredUserReadContext
from otm.storage.tables import audit_event, operation, operation_step, tenancy, tenancy_membership
from otm.tenancies.owner_transfer_source_oci import current_owner_access
from otm.tenancies.presence_source import oci_presence_details
from otm.tenancies.recovery_network_worker import RecoveryNetworkWorker
from otm.tenancies.recovery_password import current_head
from otm.tenancies.recovery_password_records import location_of, version_of
from otm.tenancies.recovery_replacement_records import publish_recovery_replacement
from otm.tenancies.recovery_replacement_steps import ACTOR, TYPES, RecoveryReplacementSteps

PLAN_VERSION = "oci-recovery-replacement-plan-1"
LOGGER = logging.getLogger(__name__)
FAILURE_CODES = frozenset(
    {
        "OCI_CHILD_USER_CREATE_THROTTLED",
        "OCI_WRITE_THROTTLED",
        "CHILD_ADMINISTRATOR_SCOPE_CHANGED",
        "CHILD_ADMINISTRATOR_TARGET_CHANGED",
        "CHILD_ADMINISTRATOR_TARGET_NOT_VISIBLE",
        "CHILD_CONSOLE_READ_UNVERIFIED",
        "CHILD_CONSOLE_SCOPE_CHANGED",
        "OCI_OWNER_TRANSFER_ASSIGNMENT_CHANGED",
        "OCI_OWNER_TRANSFER_GRANT_PENDING",
        "OCI_OWNER_TRANSFER_ROOT_POLICY_UNVERIFIED",
        "OCI_OWNER_TRANSFER_SUBJECT_CHANGED",
        "OCI_PRESENCE_SIGNER_CHANGED",
        "OCI_RECOVERY_CUTOVER_BINDING_CHANGED",
        "OCI_RECOVERY_CUTOVER_DELETE_UNVERIFIED",
        "OCI_RECOVERY_CUTOVER_PROOF_EXPIRED",
        "OCI_RECOVERY_CUTOVER_REVISION_CHANGED",
        "OCI_RECOVERY_CUTOVER_SCOPE_CHANGED",
        "OCI_RECOVERY_REPLACEMENT_CONSOLE_CHANGED",
        "OCI_RECOVERY_REPLACEMENT_CONTEXT_CHANGED",
        "OCI_RECOVERY_REPLACEMENT_CREDENTIAL_CHANGED",
        "OCI_RECOVERY_REPLACEMENT_DRIFT_RESOLVED",
        "OCI_REFRESH_READ_UNVERIFIED",
    }
)


# Keep the originating application check and safe OCI classification out of the product UI.
def log_replacement_failure(identifier, error):
    chain, cause = [], error
    while cause is not None and cause not in chain:
        chain.append(cause)
        cause = cause.__cause__ or cause.__context__
    check = next(
        (
            f"{frame.f_globals['__name__']}.{frame.f_code.co_qualname}"
            for item in reversed(chain)
            for frame, _ in reversed(list(walk_tb(item.__traceback__)))
            if frame.f_globals.get("__name__", "").startswith("otm.")
            and frame.f_globals["__name__"] != "otm.providers.read_backoff_oci"
        ),
        "unavailable",
    )
    code = str(error) if str(error) in FAILURE_CODES else "unclassified"
    details = read_failure_details(error)
    status = next(
        (
            status
            for item in chain
            if type(status := getattr(item, "status", None)) is int and 400 <= status <= 599
        ),
        None,
    )
    LOGGER.warning(
        "OCI recovery replacement failed operation=%s check=%s error_type=%s "
        "code=%s classification=%s http_status=%s",
        identifier,
        check,
        type(error).__name__,
        code,
        details["read_failure"],
        status,
    )


# Existing simulator and network-only intents keep their original execution behavior.
class OciRecoveryReplacementWorker(RecoveryNetworkWorker):
    # The composed runtime owns credential selection, Vault access, and exact child routing.
    def __init__(self, *args, runtime, retry_enqueuer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.runtime = runtime
        self.retry_enqueuer = retry_enqueuer

    # Read the exact creation phase under the currently locked repair intent.
    def create_step(self, connection, row):
        return self.write_step(connection, row, "create")

    # Retry records are always scoped to the current immutable intent and exact phase key.
    def write_step(self, connection, row, phase):
        return (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.intent_event_id == row["current_intent_event_id"],
                    operation_step.c.step_key == "oci:recovery_replace:" + phase,
                )
            )
            .mappings()
            .one_or_none()
        )

    # Preserve the existing typed rejection path for adapters that do not expose wire evidence.
    def defer_throttled_create(self, connection, row, frozen, child, error):
        return self.defer_throttled_write(connection, row, frozen, child, error, "create")

    # A received write 429 closes just that send. Commit its successor and queue together.
    def defer_throttled_write(self, connection, row, frozen, child, error, phase):
        if self.retry_enqueuer is None or self.current(connection, row, frozen, child) is None:
            return False
        if phase not in TYPES:
            return False
        step = (
            self.create_step(connection, row)
            if phase == "create"
            else self.write_step(connection, row, phase)
        )
        if (
            step is None
            or step["state"] != "running"
            or step["effect_knowledge"] != "unknown"
            or step["evidence_event_id"] is not None
        ):
            return False
        journal_key = "create_throttles" if phase == "create" else "write_throttles"
        rejections = step["inputs"].get(journal_key, [])
        if len(rejections) >= len(READ_DELAYS):
            return False
        delay = throttle_delay(len(rejections), error)
        at = self.clock()
        due = at + timedelta(seconds=delay)
        if due >= frozen.intent.expires_at:
            return False
        retired = (
            connection.scalar(
                select(operation_step.c.state).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.intent_event_id == row["current_intent_event_id"],
                    operation_step.c.step_key == "oci:recovery_replace:retire",
                )
            )
            == "verified"
        )
        rejection = {"attempt_id": str(step["current_attempt_id"]), "status": 429}
        inputs = {
            **step["inputs"],
            journal_key: [*rejections, rejection],
            "create_retry_at" if phase == "create" else "write_retry_at": due.isoformat(),
        }
        if isinstance(error, OciWriteThrottled):
            inputs["write_retry_fingerprint"] = error.fingerprint
        connection.execute(
            update(operation_step)
            .where(
                operation_step.c.workspace_id == self.workspace,
                operation_step.c.operation_id == row["id"],
                operation_step.c.intent_event_id == row["current_intent_event_id"],
                operation_step.c.step_key == step["step_key"],
                operation_step.c.current_attempt_id == step["current_attempt_id"],
            )
            .values(
                effect_knowledge="none",
                current_attempt_id=uuid4(),
                attempt_number=step["attempt_number"] + 1,
                inputs=inputs,
            )
        )
        connection.execute(
            update(operation)
            .where(operation.c.id == row["id"])
            .values(
                state="queued",
                effect_knowledge="known"
                if retired or phase not in {"create", "retire"}
                else "none",
                updated_at=at,
                revision=row["revision"] + 1,
            )
        )
        self.retry_enqueuer.enqueue(connection, row["id"], delay_seconds=delay, deduplicate=True)
        return True

    # An early native delivery cannot bypass a delayed phase or restart previous provider reads.
    def pending_write_retry(self, connection, row):
        return (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.intent_event_id == row["current_intent_event_id"],
                    operation_step.c.state == "running",
                    operation_step.c.effect_knowledge == "none",
                    operation_step.c.inputs["write_retry_at"].as_string().is_not(None),
                )
            )
            .mappings()
            .one_or_none()
        )

    # Maintain the original actor, policy, tenancy and signer fence on every phase and retry.
    def replacement_current(self, connection, identifier):
        locked = self.locked(connection, identifier)
        if locked is None:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_CONTEXT_CHANGED")
        row, frozen, child = locked
        selected = self.current(connection, row, frozen, child)
        if (
            row["state"] not in {"queued", "running"}
            or not frozen.intent.full_replacement
            or selected is None
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_CONTEXT_CHANGED")
        source, desired = selected
        head = current_head(connection, self.workspace, child["id"], lock=True)
        if (
            head is None
            or head["state"] != "usable"
            or head["staged_version_id"] is not None
            or location_of(head).target != frozen.intent.snapshot.subjects[1]
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_CREDENTIAL_CHANGED")
        return row, frozen, child, source, desired, head

    # Retain the preflight decision once, before staging, and authenticate it on redelivery.
    def plan(self, connection, identifier, *, prepared=None):
        row, _, _, _, _, _ = self.replacement_current(connection, identifier)
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == identifier,
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == PLAN_VERSION,
                )
            )
            .mappings()
            .one_or_none()
        )
        if event is None:
            if prepared is None:
                return None
            data = {
                "intent_event_id": str(row["current_intent_event_id"]),
                "plan": prepared.model_dump(mode="json"),
            }
            connection.execute(
                audit_event.insert().values(
                    id=uuid4(),
                    workspace_id=self.workspace,
                    operation_id=identifier,
                    actor=ACTOR,
                    actor_subject=ACTOR,
                    kind="onboarding_outcome",
                    at=self.clock(),
                    actor_snapshot={"kind": "worker", "subject": "recovery-replacement"},
                    contract_version=PLAN_VERSION,
                    data=data,
                    data_hash=canonical_hash(data),
                )
            )
            return prepared
        data = event["data"]
        if (
            event["actor_subject"] != ACTOR
            or event["actor_snapshot"] != {"kind": "worker", "subject": "recovery-replacement"}
            or data["intent_event_id"] != str(row["current_intent_event_id"])
            or canonical_hash(data) != event["data_hash"]
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_PLAN_CHANGED")
        existing = RecoveryReplacementPlan.model_validate_json(json.dumps(data["plan"]))
        if prepared is not None and prepared != existing:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_PLAN_CHANGED")
        return existing

    # The repair condition must still exist when the worker starts; reverted drift is left alone.
    def confirm_drift(self, identifier, intent, provider, source, plan, assignments):
        condition = intent.replacement_condition
        if plan.cutover.revision is None:
            return
        if condition != "user_absent":
            target = intent.snapshot.subjects[1]
            context = RequiredUserReadContext(
                workspace_id=self.workspace,
                operation_id=identifier,
                step_key="recovery_network:" + str(intent.snapshot.tenancy_id),
                attempt_id=uuid4(),
                intent_revision=1,
                execution_generation=1,
                connection_id=intent.snapshot.connection_id,
                connection_revision=intent.snapshot.connection_revision,
            )
            reader = OciPresenceDetails(
                provider.users,
                self.clock,
                provider.guard,
                None,
                provider.environment,
                provider.desired,
            )
            if condition == "grants" and any(
                reader.assignment(target, assignments.get(("recovery", kind)), kind) == "missing"
                for kind in ("group", "role")
            ):
                return
            if (
                condition == "console"
                and reader.recovery(
                    InspectRequiredUser(context=context, target=target),
                    source.recovery_console,
                    provider.targets,
                ).result.state
                == "drift"
            ):
                return
        raise ValueError("OCI_RECOVERY_REPLACEMENT_DRIFT_RESOLVED")

    # Resolve one exact active human owner as the independent path and one current machine signer.
    def run(self, identifier):
        with self.engine.begin() as connection:
            locked = self.locked(connection, identifier)
            if locked is None:
                return
            row, frozen, child = locked
            replacement = frozen.intent.full_replacement
            if row["state"] not in {"queued", "running"}:
                return
            if replacement and row["state"] == "queued" and self.retry_enqueuer is not None:
                create = self.create_step(connection, row)
                retry_at = (
                    create["inputs"].get("create_retry_at")
                    if create
                    and create["state"] == "running"
                    and create["effect_knowledge"] == "none"
                    else None
                )
                if retry_at is None:
                    pending = self.pending_write_retry(connection, row)
                    retry_at = pending["inputs"]["write_retry_at"] if pending else None
                if retry_at:
                    remaining = (datetime.fromisoformat(retry_at) - self.clock()).total_seconds()
                    if remaining > 0:
                        self.retry_enqueuer.enqueue(
                            connection, identifier, delay_seconds=ceil(remaining), deduplicate=True
                        )
                        return
        if not replacement:
            return super().run(identifier)
        try:
            self.replace(identifier)
        except Exception as error:
            log_replacement_failure(identifier, error)
            with self.engine.begin() as connection:
                row, frozen, child = self.locked(connection, identifier)
                if row["state"] not in {"queued", "running"}:
                    return
                if isinstance(error, ChildUserCreateThrottled) and self.defer_throttled_create(
                    connection, row, frozen, child, error
                ):
                    return
                if isinstance(error, OciWriteThrottled) and self.defer_throttled_write(
                    connection, row, frozen, child, error, error.phase
                ):
                    return
                if row["effect_knowledge"] == "none":
                    self.complete(
                        connection, row, frozen, child, RecoveryNetworkOutcome(effect="none")
                    )
                else:
                    connection.execute(
                        update(operation)
                        .where(operation.c.id == identifier)
                        .values(
                            state="needs_attention",
                            stage="Recovery replacement needs verification",
                            revision=row["revision"] + 1,
                            updated_at=self.clock(),
                        )
                    )

    # Keep clients and secret material outside the database transaction throughout the cutover.
    def replace(self, identifier):
        with self.engine.begin() as connection:
            row, frozen, child, source, desired, head = self.replacement_current(
                connection, identifier
            )
            intent = frozen.intent
            prepared = self.plan(connection, identifier)
            create = self.create_step(connection, row)
            create_throttled = bool(create and create["inputs"].get("create_throttles"))
            pending = (
                self.pending_write_retry(connection, row)
                if self.retry_enqueuer is not None
                else None
            )
            snapshot = intent.snapshot
            automation = snapshot.subjects[0]
            genesis, _ = self.runtime.source(automation, connection=connection)
            previous = version_of(connection, head, head["current_version_id"])
            owner = (
                connection.execute(
                    select(tenancy_membership).where(
                        tenancy_membership.c.workspace_id == self.workspace,
                        tenancy_membership.c.tenancy_id == child["id"],
                        tenancy_membership.c.status == "active",
                        tenancy_membership.c.role == "owner",
                    )
                )
                .mappings()
                .one()
            )
            owner_access = current_owner_access(connection, genesis, owner)
            assignments, initial_console = oci_presence_details(
                connection, self.runtime.steps, genesis
            )
            inputs, _, _, _ = console_receipt(source.recovery_console)
            if snapshot.subjects[1].binding_generation > 1:
                assignments["recovery", "group"] = source.recovery_console.result.group
                assignments["recovery", "role"] = source.recovery_console.result.role
            if row["state"] == "queued":
                connection.execute(
                    update(operation)
                    .where(operation.c.id == identifier)
                    .values(
                        state="running",
                        stage="Verifying recovery replacement",
                        revision=row["revision"] + 1,
                        updated_at=self.clock(),
                    )
                )

        # Source and signing version remain exact even though the operation stage advances.
        def guard():
            with self.engine.begin() as connection:
                self.replacement_current(connection, identifier)

        context = RequiredUserReadContext(
            workspace_id=self.workspace,
            operation_id=identifier,
            step_key="recovery_network:" + str(snapshot.tenancy_id),
            attempt_id=uuid4(),
            intent_revision=1,
            execution_generation=1,
            connection_id=snapshot.connection_id,
            connection_revision=snapshot.connection_revision,
        )
        users, _, current_guard = self.runtime.verified_identity(
            automation, context, guard, source=genesis
        )
        environment = self.runtime.settings_loader().oci_creation.resource_environment
        provider = OciRecoveryReplacement(
            users,
            self.runtime.vault,
            desired,
            environment,
            genesis.signer.subject,
            owner_access,
            self.clock,
            current_guard,
        )
        if prepared is None:
            request = ChildUserRequest.model_validate(
                {**genesis.recovery_input.request.model_dump(), "operation_id": identifier}
            )
            prepared = provider.prepare(
                genesis.operation_id,
                request,
                inputs.recovery,
                self.runtime.passwords.reference(previous),
                source.recovery_console,
                initial_console=initial_console,
            )
            self.confirm_drift(identifier, intent, provider, source, prepared, assignments)
            with self.engine.begin() as connection:
                prepared = self.plan(connection, identifier, prepared=prepared)

        # Step fences and acknowledgements hold this lock only for short SQL transactions.
        def lock(connection):
            return self.replacement_current(connection, identifier)[0]

        steps = RecoveryReplacementSteps(self.engine, self.workspace, identifier, lock, self.clock)
        options = {"create_throttled": create_throttled}
        if pending is not None:
            options["retry_phase"] = pending["step_key"].removeprefix("oci:recovery_replace:")
        result = provider.run(prepared, steps.run, **options)
        with self.engine.begin() as connection:
            row, _, child, _, _, head = self.replacement_current(connection, identifier)
            at = self.clock()
            # Older held repairs can retain an inconclusive sign-in probe. Publication relies
            # on today's verified installation and required provider steps in this transaction.
            if row["effect_knowledge"] != "known":
                connection.execute(
                    update(operation)
                    .where(operation.c.id == identifier)
                    .values(effect_knowledge="known")
                )
            publish_recovery_replacement(connection, head, prepared, result, at)
            connection.execute(
                update(operation)
                .where(operation.c.id == identifier)
                .values(
                    state="succeeded",
                    effect_knowledge="known",
                    stage="Recovery access replaced",
                    completed_at=at,
                    updated_at=at,
                    revision=row["revision"] + 1,
                )
            )
            connection.execute(
                update(tenancy)
                .where(
                    tenancy.c.id == child["id"],
                    tenancy.c.operation_id == identifier,
                )
                .values(operation_id=None)
            )
