"""Native OCI creation deliveries; only explicit operator commands can initiate a child request."""

from datetime import timedelta
from logging import getLogger
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from otm.providers.onboarding_bootstrap_oci import inspect_child_bootstrap
from otm.providers.read_backoff_oci import read_failure_details, retry_read
from otm.storage.tables import operation_step
from otm.tenancies.bootstrap_oci import BootstrapPreparationBlocked
from otm.tenancies.handoff_oci_contracts import OciHandoffEvidence
from otm.tenancies.onboarding import load_intent
from otm.tenancies.read_oci_contracts import OciReadEvidence
from otm.tenancies.setup_oci_policy import approved_context

logger = getLogger(__name__)


# One native delivery executes a durable phase; every SDK call occurs outside SQL transactions.
class OciCreationWorker:
    # The setup runner must retain exact user/baseline receipts and withhold completion on any gap.
    def __init__(
        self,
        authority,
        preparation,
        vault,
        controller,
        enqueuer,
        mail_policy,
        setup_runner,
        *,
        pending_registry=None,
        finalizer=None,
        shared_members=None,
        termination=None,
        offboarding=None,
    ):
        self.authority, self.preparation, self.vault = authority, preparation, vault
        self.controller, self.enqueuer, self.mail_policy = controller, enqueuer, mail_policy
        self.setup_runner = setup_runner
        self.pending_registry = pending_registry
        self.finalizer = finalizer
        self.shared_members = shared_members
        self.termination = termination
        self.offboarding = offboarding

    # A held cleanup preserves its exact uncertain step and cloud receipts, without another send.
    def finalization_failure(self, identifier):
        from otm.tenancies.finalization_oci_contracts import OciFinalizationEvidence

        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            if (
                row["state"] in {"succeeded", "failed", "cancelled"}
                or row["wait_reason"] != "oci_finalize"
            ):
                return
            intent = load_intent(connection, row, onboarding_only=False).intent
            proof = OciFinalizationEvidence(
                safe_code="OCI_FINALIZATION_BLOCKED",
                operation_id=identifier,
                intent_event_id=row["current_intent_event_id"],
                tenancy_id=intent.pending_tenancy_id,
                operation_revision=row["revision"],
                checked_at=self.authority.clock(),
            )
            self.authority._audit(connection, row, proof)
            self.authority.transition(
                connection,
                row,
                self.authority.clock(),
                "needs_attention",
                row["stage"],
                "oci_finalize",
            )

    # Read current authority and phase under the shared anchor/workspace/operation lock order.
    def current(self, identifier):
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            if row["state"] in {"succeeded", "failed", "cancelled"}:
                return row, None, {}
            intent = self.authority._intent(connection, row, writing=False)
            steps = self.controller._steps(connection, row)
            return row, intent, steps

    # Reconciliation jobs carry only the existing operation reference and never repeat a
    # claimed create.
    def again(self, identifier, *, delay=15):
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            bootstrap = (
                row["state"] == "running" and row["stage"] == "Prepare OCI bootstrap credential"
            )
            if bootstrap and self.authority.clock() - row["accepted_at"] >= timedelta(hours=1):
                self.authority.transition(
                    connection,
                    row,
                    self.authority.clock(),
                    "needs_attention",
                    "OCI bootstrap custody reconciliation needs attention",
                    "oci_bootstrap",
                )
                return
            if bootstrap or (row["state"] == "waiting" and row["stage"] == "Observe OCI creation"):
                self.authority._intent(connection, row, writing=False)
                self.enqueuer.enqueue(connection, identifier, delay_seconds=delay, deduplicate=True)

    # Settle exact rejected-bootstrap custody first. Otherwise register only an observed child
    # as pending and require human handoff before setup.
    def run(self, identifier):
        from otm.tenancies.rejected_bootstrap_oci import RejectedBootstrapCleanup

        parent = None
        if self.offboarding is not None:
            intent = self.offboarding.locate(identifier)
            if intent is not None:
                if intent.oci_offboarding_children is not None:
                    self.offboarding.run(identifier)
                    return
                parent = intent.oci_offboarding_parent
        if self.termination is not None and self.termination.handles(identifier):
            self.termination.run(identifier)
            if parent:
                self.offboarding.run(parent)
            return
        if self.shared_members is not None and self.shared_members.handles(identifier):
            self.shared_members.run(identifier)
            if parent:
                self.offboarding.run(parent)
            return
        if RejectedBootstrapCleanup(self.authority, self.vault).run(identifier) is True:
            return
        try:
            row, intent, steps = self.current(identifier)
        except Exception:
            if not self.preflight_failure(identifier):
                raise
            return
        if intent is None:
            return
        if row["wait_reason"] == "oci_finalize":
            if self.finalizer is None:
                return
            try:
                complete = self.finalizer.run(identifier)
            except Exception:
                complete = False
            if not complete:
                self.finalization_failure(identifier)
            return
        if row["wait_reason"] == "oci_preflight":
            # Native redelivery cannot stand in for the responsible operator's creation retry.
            return
        if intent.oci_import_child is not None:
            if (
                "oci:prepare_bootstrap" not in steps
                or row["stage"] == "Prepare OCI bootstrap credential"
            ):
                if not self.prepare_bootstrap(identifier):
                    return
                row, intent, steps = self.current(identifier)
                if intent is None:
                    return
        else:
            if "oci:create_child" not in steps:
                if not self.prepare_bootstrap(identifier):
                    return
                self.authority.run(identifier)
                row, intent, steps = self.current(identifier)
            created = steps.get("oci:create_child")
            if created is None:
                return
            with self.authority.engine.begin() as connection:
                proof = self.authority.step_evidence(connection, created)
            if proof.safe_code == "OCI_CREATE_ACCEPTED":
                if row["state"] != "waiting" or row["stage"] != "Observe OCI creation":
                    return
                try:
                    child = self.authority.observe_and_record(identifier)
                except Exception as failure:
                    self.read_failure(identifier, failure)
                    return
                if child is None:
                    self.observation(identifier, pending=True)
                    return
                self.observation(identifier, verified=True)
                row, intent, steps = self.current(identifier)
            elif proof.safe_code != "OCI_CREATE_VERIFIED":
                return
        if self.pending_registry is not None and (
            row.get("wait_reason") in {"oci_creation", "oci_registry", "onboarding_handoff"}
            or (
                intent.oci_import_child is not None
                and row["stage"] == "OCI credential custody verified"
            )
        ):
            try:
                self.pending_registry.run(identifier)
            except Exception:
                self.registry_failure(identifier, expected=row)
                return
        handoff = steps.get("handoff")
        if handoff is None:
            return
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            if row["state"] in {"succeeded", "failed", "cancelled"}:
                return
            intent = self.authority._intent(connection, row, writing=False)
            steps = self.controller._steps(connection, row)
            handoff = steps.get("handoff")
            if handoff is None:
                return
            inspected = self.controller.handoff_proof(connection, row, steps)
            setup_allowed = (
                inspected is not None
                and self.controller.setup_eligible(row, inspected[1].proof.child)
                and row["state"] in {"queued", "running", "needs_attention"}
                and row["wait_reason"] == "oci_setup"
                and (
                    row["stage"]
                    in {"Establish permanent OCI access", "Prepare OCI permanent credential"}
                    or row["stage"].startswith("oci:")
                )
            )
            if setup_allowed:
                _, approved = approved_context(connection, self.authority.workspace, row, intent)
                if approved != inspected[1].proof:
                    raise ValueError("OCI_SETUP_HANDOFF_CHANGED")
        if inspected is None:
            self.inspect_handoff(identifier, row, handoff)
            return
        if not setup_allowed:
            return
        try:
            result = self.setup_runner(identifier, inspected[1].proof)
        except Exception as failure:
            if (
                isinstance(failure, BootstrapPreparationBlocked)
                and str(failure) == "BOOTSTRAP_ATTEMPT_CHANGED"
            ):
                return
            # Log only sanitized failure classification. The claimed step owns write evidence.
            logger.warning(
                "OCI setup held (operation_id=%s, exception_type=%s, failure=%s)",
                identifier,
                type(failure).__name__,
                read_failure_details(failure),
            )
            result = None
        if result is not None:
            # Setup receipts do not prove interactive Console access or enroll rotation workers.
            # Keep the temporary accounts until the child pilot closes those checks.
            with self.authority.engine.begin() as connection:
                current = self.authority._locked(connection, identifier)
                self.authority._intent(connection, current, writing=False)
                if (
                    current["state"] in {"queued", "running"}
                    and current["wait_reason"] == "oci_setup"
                ):
                    self.authority.transition(
                        connection,
                        current,
                        self.authority.clock(),
                        "waiting" if self.finalizer is not None else "needs_attention",
                        "Review finalization and retire temporary access"
                        if self.finalizer is not None
                        else "Verify child recovery before retiring temporary access",
                        "oci_pilot",
                    )
        else:
            with self.authority.engine.begin() as connection:
                current = self.authority._locked(connection, identifier)
                if (
                    current["state"] in {"queued", "running"}
                    and current["wait_reason"] == "oci_setup"
                ):
                    self.authority.transition(
                        connection,
                        current,
                        self.authority.clock(),
                        "needs_attention",
                        current["stage"],
                        "oci_setup",
                    )

    # Share the exact Vault claim and readback path before either onboarding entry continues.
    def prepare_bootstrap(self, identifier):
        try:
            prepared = self.preparation.run(identifier)
        except BootstrapPreparationBlocked as failure:
            if str(failure) == "BOOTSTRAP_ATTEMPT_CHANGED":
                return False
            raise
        if prepared is None:
            self.again(identifier)
            return False
        return prepared.safe_code == "OCI_BOOTSTRAP_VERIFIED"

    # Before any dispatch claim, a failed validation becomes a durable hold instead of stale Queued.
    # This path never reclassifies a claimed/uncertain effect or queues another external request.
    def preflight_failure(self, identifier):
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            intent = load_intent(connection, row, onboarding_only=False).intent
            if (
                intent.onboarding_version != 5
                or intent.action not in {"create_tenancy", "import_tenancy"}
                or row["state"] != "queued"
                or row["stage"] != "Prepare OCI bootstrap credential"
                or row["effect_knowledge"] != "none"
                or connection.scalar(
                    select(operation_step.c.operation_id)
                    .where(
                        operation_step.c.workspace_id == self.authority.workspace,
                        operation_step.c.operation_id == identifier,
                    )
                    .limit(1)
                )
                is not None
            ):
                return False
            self.authority._audit(
                connection,
                row,
                OciReadEvidence(
                    operation_id=identifier,
                    operation="dispatch_preflight",
                    safe_code="OCI_CREATION_PREFLIGHT_BLOCKED",
                ),
            )
            self.authority.transition(
                connection,
                row,
                self.authority.clock(),
                "needs_attention",
                "OCI creation preflight needs attention",
                "oci_preflight",
            )
            return True

    # A local conflict never erases the observed child or opens manual handoff prematurely.
    def registry_failure(self, identifier, *, expected=None):
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            if (
                row["state"] in {"succeeded", "cancelled", "failed"}
                or row.get("wait_reason")
                not in {"oci_creation", "oci_registry", "onboarding_handoff"}
                and row["stage"] != "OCI credential custody verified"
                or expected is not None
                and row["revision"] != expected["revision"]
            ):
                return
            self.authority._audit(
                connection,
                row,
                OciReadEvidence(
                    operation_id=identifier,
                    operation="registry_publication",
                    safe_code="OCI_REGISTRY_UNAVAILABLE",
                ),
            )
            self.authority.transition(
                connection,
                row,
                self.authority.clock(),
                "needs_attention",
                "Register observed OCI child",
                "oci_registry",
            )

    # Transient reads share the bounded poll budget and never resubmit creation.
    # Confirmed work, authorization and immutable-link failures pause immediately.
    def read_failure(self, identifier, failure):
        detail = read_failure_details(failure)
        status, operation_name, seen = detail.get("http_status"), "child_observation", set()
        while failure is not None and id(failure) not in seen:
            seen.add(id(failure))
            if getattr(failure, "operation_name", None) == "get_work_request":
                operation_name = "get_work_request"
            failure = failure.__cause__ or failure.__context__
        # Async work polling owns the delay; never nest another six-attempt transport loop here.
        self.observation(
            identifier,
            pending=detail["read_failure"] not in {"binding_mismatch", "verification_failed"}
            and status not in {401, 403},
            operation_name=operation_name,
            status=status,
        )

    # A bounded observation burst commits its counter and next native delivery atomically; a timeout
    # leaves the accepted create intact and requires an explicit, revision-fenced human read retry.
    def observation(
        self,
        identifier,
        *,
        pending=False,
        verified=False,
        operation_name="child_observation",
        status=None,
    ):
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            self.authority._intent(connection, row, writing=False)
            if row["state"] != "waiting" or (
                not verified and row["stage"] != "Observe OCI creation"
            ):
                return
            previous = connection.execute(
                select(operation_step.c.attempt_number).where(
                    operation_step.c.workspace_id == self.authority.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "oci:observe_child",
                )
            ).scalar_one_or_none()
            follow_up = pending and (previous or 0) < 59
            code = (
                "OCI_CREATION_OBSERVATION_VERIFIED"
                if verified
                else "OCI_CREATION_OBSERVATION_PENDING"
                if pending
                else "OCI_CREATION_OBSERVATION_UNAVAILABLE"
            )
            result = OciReadEvidence(
                operation_id=identifier,
                operation=operation_name,
                http_status=status,
                safe_code=code,
            )
            event = self.authority._audit(connection, row, result)
            statement = insert(operation_step).values(
                workspace_id=self.authority.workspace,
                operation_id=identifier,
                intent_revision=row["current_intent_revision"],
                step_key="oci:observe_child",
                intent_event_id=row["current_intent_event_id"],
                command_kind="oci_onboarding",
                contract_version=result.contract_version,
                inputs={"request_key": str(identifier)},
                state="verified" if verified else "running" if follow_up else "needs_attention",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=uuid4(),
                effect_knowledge="none",
                last_outcome=result.model_dump(mode="json"),
                evidence_event_id=event,
            )
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[
                        operation_step.c.workspace_id,
                        operation_step.c.operation_id,
                        operation_step.c.intent_revision,
                        operation_step.c.step_key,
                    ],
                    set_={
                        "state": statement.excluded.state,
                        "last_outcome": statement.excluded.last_outcome,
                        "evidence_event_id": event,
                        "attempt_number": operation_step.c.attempt_number + 1,
                    },
                )
            )
            if follow_up:
                self.enqueuer.enqueue(connection, identifier, delay_seconds=30, deduplicate=True)
            elif not verified:
                self.authority.transition(
                    connection,
                    row,
                    self.authority.clock(),
                    "needs_attention",
                    "OCI creation observation needs attention",
                    "oci_creation",
                )

    # Read-only provider failures retain the user's exact submitted IDs, never a fabricated
    # discovery.
    def inspect_handoff(self, identifier, expected, handoff):
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            intent = self.authority._intent(connection, row, writing=False)
            supplied = self.controller.submitted_handoff(connection, row, handoff)
            steps = self.controller._steps(connection, row)
            created = (
                intent.oci_import_child
                or self.authority.step_evidence(connection, steps["oci:create_child"]).child
            )
            prepared = self.preparation._evidence(connection, steps["oci:prepare_bootstrap"])
        observed, inventory, diagnostic = None, None, {}
        account_names = {}

        # Retry only the exact submitted handoff's read-only probe, outside SQL transactions.
        # A changed handoff, authority or revision stops the next read before using its signer.
        def inspect_current():
            with self.authority.engine.begin() as connection:
                current_row = self.authority._locked(connection, identifier)
                self.authority._intent(connection, current_row, writing=False)
                current_handoff = self.controller._steps(connection, current_row).get("handoff")
                if (
                    current_row["revision"] != expected["revision"]
                    or current_row["state"] != expected["state"]
                    or current_row["current_intent_event_id"] != expected["current_intent_event_id"]
                    or current_handoff is None
                    or current_handoff["evidence_event_id"] != handoff["evidence_event_id"]
                ):
                    raise ValueError("OCI_SETUP_HANDOFF_CHANGED")

        try:
            args = (
                created,
                supplied,
                prepared,
                self.vault,
                self.mail_policy,
                self.authority.discovery,
            )
            if intent.oci_import_child is not None:
                observed, users = inspect_child_bootstrap(*args, read_guard=inspect_current)
            else:
                observed, users = retry_read(
                    lambda: inspect_child_bootstrap(*args), guard=inspect_current
                )
            if intent.import_adoption_contract:
                from otm.providers.import_access_oci import observe_import_access

                names = {}
                inventory = observe_import_access(
                    users, observed, inspect_current, account_names=names
                )
                account_names = names
        except Exception as failure:
            observed = None
            diagnostic = read_failure_details(failure)
        with self.authority.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            current = self.controller._steps(connection, row).get("handoff")
            if (
                row["revision"] != expected["revision"]
                or row["state"] != "queued"
                or current is None
                or current["evidence_event_id"] != handoff["evidence_event_id"]
            ):
                return
            self.authority._intent(connection, row, writing=False)
            if self.controller.submitted_handoff(connection, row, current) != supplied:
                return
            result = OciHandoffEvidence(
                operation_id=identifier,
                handoff=supplied,
                proof=observed,
                import_inventory=inventory,
                import_account_names=account_names,
                safe_code="OCI_HANDOFF_VERIFIED" if observed else "OCI_HANDOFF_BLOCKED",
                **diagnostic,
            )
            event = self.authority._audit(connection, row, result)
            statement = insert(operation_step).values(
                workspace_id=self.authority.workspace,
                operation_id=identifier,
                intent_revision=row["current_intent_revision"],
                step_key="oci:verify_handoff",
                intent_event_id=row["current_intent_event_id"],
                command_kind="oci_onboarding",
                contract_version="oci-handoff-1",
                inputs={"handoff_event_id": str(handoff["evidence_event_id"])},
                state="verified" if observed else "needs_attention",
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=uuid4(),
                effect_knowledge="none",
                last_outcome=result.model_dump(mode="json"),
                evidence_event_id=event,
                verified_at=self.authority.clock() if observed else None,
            )
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[
                        operation_step.c.workspace_id,
                        operation_step.c.operation_id,
                        operation_step.c.intent_revision,
                        operation_step.c.step_key,
                    ],
                    set_={
                        "inputs": statement.excluded.inputs,
                        "state": statement.excluded.state,
                        "attempt_number": operation_step.c.attempt_number + 1,
                        "current_attempt_id": statement.excluded.current_attempt_id,
                        "last_outcome": statement.excluded.last_outcome,
                        "evidence_event_id": event,
                        "verified_at": statement.excluded.verified_at,
                    },
                )
            )
            eligible = bool(observed and self.controller.setup_eligible(row, observed.child))
            self.authority.transition(
                connection,
                row,
                self.authority.clock(),
                "waiting" if observed else "needs_attention",
                (
                    "Review verified child setup"
                    if eligible
                    else "Child setup paused for qualification"
                )
                if observed
                else "OCI child handoff needs attention",
                ("onboarding_review" if eligible else "oci_qualification")
                if observed
                else "oci_handoff",
            )
