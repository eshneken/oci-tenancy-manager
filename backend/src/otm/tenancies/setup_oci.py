"""Durable child setup claims and exact receipt reconciliation over existing operation steps."""

import hashlib
import json
from uuid import uuid4

import oci
from sqlalchemy import select, update

from otm.operations.contracts import canonical_hash
from otm.providers.oci_write_transport import write_retry_authority
from otm.providers.onboarding_baseline_oci import BaselineObjectBinding
from otm.providers.onboarding_password_oci import ChildRecoveryPasswordInstalled
from otm.providers.onboarding_retirement_oci import ChildRetirementInput
from otm.providers.read_backoff_oci import DispatchReadGate, retry_read
from otm.storage.tables import audit_event, operation, operation_step
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan
from otm.tenancies.setup_oci_policy import approved_context, require_fixed_plan


# A missing or changed proof is a hard stop, never permission to repeat a mutation.
class ChildSetupBlocked(RuntimeError):
    pass


# Only a valid but expired access proof can request a new preflight before egress.
class RetirementReadinessExpired(ChildSetupBlocked):
    pass


# Only bounded status and a one-way request-ID digest survive SDK exception sanitization.
# Provider bodies, messages, URLs, response headers and credentials are never retained.
def safe_http_failure(error):
    seen = set()
    for _ in range(8):
        if not isinstance(error, BaseException) or id(error) in seen:
            break
        seen.add(id(error))
        if isinstance(error, oci.exceptions.ServiceError):
            status = error.status
            if type(status) is not int or not 400 <= status <= 599:
                return {}
            facts = {"http_status": status}
            identifier = error.request_id
            if (
                type(identifier) is str
                and 0 < len(identifier) <= 4096
                and all(32 < ord(char) < 127 for char in identifier)
            ):
                facts["request_id_digest"] = hashlib.sha256(identifier.encode()).hexdigest()
            return facts
        error = error.__cause__ or error.__context__
    return {}


# The same authority kernel serializes bootstrap, child creation and each subsequent child effect.
class OciChildSetupSteps:
    # The authority owns current grant/baseline/profile guards and the common lock order.
    def __init__(
        self,
        authority,
        *,
        recovery_policy=None,
        bootstrap_preparation=None,
        retirement_authorizer=None,
    ):
        self.authority = authority
        self.recovery_policy = recovery_policy
        self.bootstrap_preparation = bootstrap_preparation
        self.retirement_authorizer = retirement_authorizer
        self.engine, self.workspace = authority.engine, authority.workspace

    # Key custody follows its verified role; recovery custody follows the accepted key receipt.
    # Bootstrap performs all setup; permanent authentication belongs to finalization readiness.
    def credential_authorize(self, connection, row, *, purpose="automation-key", writing=True):
        key = (
            "oci:access:automation:role"
            if purpose == "automation-key"
            else "oci:access:automation:key"
        )
        step = self._step(connection, row["id"], key)
        if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
            raise ChildSetupBlocked("OCI_AUTOMATION_ROLE_NOT_VERIFIED")
        proof = self.evidence(connection, step)
        if proof.safe_code != "OCI_SETUP_VERIFIED":
            raise ChildSetupBlocked("OCI_AUTOMATION_ROLE_NOT_VERIFIED")
        intent = self.authorize(connection, row, proof.plan, writing=writing)
        return intent

    # Authenticate purpose-specific immutable custody without ever loading its private bytes.
    def credential_preparation(self, connection, identifier, *, purpose):
        from otm.tenancies.bootstrap_oci_contracts import BootstrapPreparationEvidence

        names = {"automation-key": "automation", "recovery-password": "recovery"}
        if purpose not in names:
            raise ChildSetupBlocked("OCI_CREDENTIAL_PURPOSE_REQUIRED")
        step = self._step(connection, identifier, "oci:prepare_" + names[purpose])
        if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
            raise ChildSetupBlocked("OCI_AUTOMATION_CREDENTIAL_NOT_VERIFIED")
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == identifier,
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-bootstrap-1",
                )
            )
            .mappings()
            .one()
        )
        proof = BootstrapPreparationEvidence.model_validate_json(json.dumps(event["data"]))
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["data"] != step["last_outcome"]
            or event["actor_subject"] != "otm-worker:oci-onboarding"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
            or proof.preparation.binding.purpose != purpose
            or proof.preparation.binding.workspace_id != self.workspace
            or proof.preparation.operation_id != identifier
            or proof.safe_code != "OCI_BOOTSTRAP_VERIFIED"
            or proof.attempt_id != step["current_attempt_id"]
            or proof.preparation.model_dump(mode="json") != step["inputs"]
            or step["contract_version"] != "oci-bootstrap-1"
            or step["command_kind"] != "oci_onboarding"
        ):
            raise ChildSetupBlocked("OCI_AUTOMATION_CREDENTIAL_NOT_VERIFIED")
        return proof

    # Preserve the named automation-only selection used by the independent signer gate.
    def automation_preparation(self, connection, identifier):
        return self.credential_preparation(connection, identifier, purpose="automation-key")

    # Expose only verified public material; this wrapper never reads the private Vault version.
    def automation_public(self, connection, identifier):
        return self.automation_preparation(connection, identifier).preparation.public_key.public_pem

    # Search every intent revision so takeover or replay cannot allocate another logical resource.
    def _step(self, connection, identifier, key):
        return (
            connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == key,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )

    # Every mutable receipt projection must equal its exact immutable worker audit event.
    def evidence(self, connection, step):
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == step["operation_id"],
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-setup-1",
                )
            )
            .mappings()
            .one()
        )
        proof = ChildSetupEvidence.model_validate_json(json.dumps(event["data"]))
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["data"] != step["last_outcome"]
            or event["actor_subject"] != "otm-worker:oci-onboarding"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
            or step["contract_version"] != "oci-setup-1"
            or step["command_kind"] != "oci_onboarding"
            or proof.plan.model_dump(mode="json") != step["inputs"]
            or proof.plan.step_key != step["step_key"]
            or proof.operation_id != step["operation_id"]
            or proof.attempt_id != step["current_attempt_id"]
        ):
            raise ChildSetupBlocked("OCI_SETUP_EVIDENCE_CHANGED")
        return proof

    # Exact work-request linkage precedes all child mutations; every prerequisite is authenticated.
    def authorize(self, connection, row, plan, *, writing=True):
        intent = self.authority._intent(connection, row, writing=writing)
        if plan.baseline_id is not None and plan.baseline_id != intent.baseline.id:
            raise ChildSetupBlocked("OCI_SETUP_PLAN_CHANGED")
        approval, handoff = approved_context(connection, self.workspace, row, intent)
        from otm.providers.onboarding_retirement_oci import ChildRetirementInput

        if writing and not isinstance(plan.inputs, ChildRetirementInput):
            if row["wait_reason"] != "oci_setup":
                raise ChildSetupBlocked("OCI_BOOTSTRAP_SETUP_PHASE_REQUIRED")
        if writing and isinstance(plan.inputs, ChildRetirementInput):
            if (
                self.retirement_authorizer is None
                or row["wait_reason"] != "oci_finalize"
                or self.retirement_authorizer(connection, row, intent, plan) is not True
            ):
                raise ChildSetupBlocked("OCI_MANAGEMENT_NOT_VERIFIED")
        if approval.recovery_policy_fingerprint != intent.recovery_console_fingerprint:
            raise ChildSetupBlocked("OCI_SETUP_APPROVAL_CHANGED")

        # Only individually authenticated prior receipts can be substituted into dependent inputs.
        def receipt_for(key):
            step = self._step(connection, row["id"], key)
            if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
                raise ChildSetupBlocked("OCI_SETUP_PREREQUISITE_NOT_VERIFIED")
            previous = self.evidence(connection, step)
            if previous.safe_code != "OCI_SETUP_VERIFIED":
                raise ChildSetupBlocked("OCI_SETUP_PREREQUISITE_NOT_VERIFIED")
            return previous.receipt

        # Every later Console object must keep the original authenticated pre-patch snapshot.
        def console_snapshot():
            step = self._step(connection, row["id"], "oci:console:group")
            if step is None or step["state"] != "verified":
                raise ChildSetupBlocked("OCI_CONSOLE_SNAPSHOT_REQUIRED")
            return self.evidence(connection, step).plan.inputs.snapshot

        # Later steps inherit the original group's frozen recipe. Only brand-new groups use
        # the owner-clearing recipe; a caller cannot downgrade dependencies to the legacy graph.
        def console_recipe():
            group = self._step(connection, row["id"], "oci:console:group")
            return self.evidence(connection, group).plan.inputs.ownerless if group else True

        require_fixed_plan(
            plan,
            intent,
            row["id"],
            handoff,
            receipt_for,
            automation_public=lambda: self.automation_public(connection, row["id"]),
            console_desired=self.recovery_policy() if self.recovery_policy else None,
            initial_console_snapshot=console_snapshot,
            console_recipe=console_recipe,
            recovery_preparation=lambda: self.credential_preparation(
                connection, row["id"], purpose="recovery-password"
            ),
            bootstrap_reference=lambda: self.bootstrap_reference(connection, row["id"]),
            cleanup_approved=getattr(approval, "cleanup_confirmed", False),
        )
        child = intent.oci_import_child
        if child is None:
            created = self._step(connection, row["id"], "oci:create_child")
            if created is None:
                raise ChildSetupBlocked("OCI_CHILD_NOT_VERIFIED")
            proof = self.authority.step_evidence(connection, created)
            if proof.safe_code != "OCI_CREATE_VERIFIED":
                raise ChildSetupBlocked("OCI_CHILD_NOT_VERIFIED")
            child = proof.child
        if (
            child is None
            or plan.scope.parent_tenancy_ocid != intent.parent_tenancy_ocid
            or child.parent_tenancy_ocid != intent.parent_tenancy_ocid
            or child.organization_id != intent.organization_id
            or child.tenancy_ocid != plan.scope.tenancy_ocid
            or child.tenancy_ocid == intent.parent_tenancy_ocid
            or handoff.child != child
        ):
            raise ChildSetupBlocked("OCI_CHILD_NOT_VERIFIED")
        for key in plan.prerequisites:
            step = self._step(connection, row["id"], key)
            if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
                raise ChildSetupBlocked("OCI_SETUP_PREREQUISITE_NOT_VERIFIED")
            prior = self.evidence(connection, step)
            if prior.safe_code != "OCI_SETUP_VERIFIED" or prior.plan.scope != plan.scope:
                raise ChildSetupBlocked("OCI_SETUP_PREREQUISITE_NOT_VERIFIED")
        return intent

    # Authenticate original bootstrap custody through its existing worker evidence, never a name.
    def bootstrap_reference(self, connection, identifier):
        preparation = self.bootstrap_preparation
        if preparation is None or preparation.purpose != "bootstrap-key":
            raise ChildSetupBlocked("OCI_BOOTSTRAP_CUSTODY_REQUIRED")
        step = preparation._step(connection, identifier)
        if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
            raise ChildSetupBlocked("OCI_BOOTSTRAP_CUSTODY_REQUIRED")
        proof = preparation._evidence(connection, step)
        if proof.safe_code != "OCI_BOOTSTRAP_VERIFIED" or proof.reference is None:
            raise ChildSetupBlocked("OCI_BOOTSTRAP_CUSTODY_REQUIRED")
        return proof.reference

    # Commit unknown effect and a unique dispatch before calling an SDK outside the transaction.
    def claim(self, identifier, plan):
        plan = ChildSetupPlan.model_validate(plan)
        # Adoption is a fenced observation, never a dispatchable user or assignment request.
        from otm.tenancies.setup_oci_inputs import ChildAccessInput, ChildUserInput

        if (
            isinstance(plan.inputs, ChildUserInput)
            and plan.inputs.activation is not None
            or isinstance(plan.inputs, ChildAccessInput)
            and plan.inputs.subject.adopted
        ):
            raise ChildSetupBlocked("OCI_SETUP_NOT_DISPATCHABLE")
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            previous = self._step(connection, identifier, plan.step_key)
            if previous is not None:
                self.authorize(connection, row, plan, writing=False)
                proof = self.evidence(connection, previous)
                if proof.plan != plan:
                    raise ChildSetupBlocked("OCI_SETUP_PLAN_CHANGED")
                # Only a retirement proven not to have reached egress may receive a fresh claim.
                # Current finalization/readiness authorizes it again; receipts and unknown sends
                # keep their original attempt forever. The old immutable outcome remains in audit.
                if not (
                    isinstance(plan.inputs, ChildRetirementInput)
                    and proof.safe_code == "OCI_SETUP_NOT_SENT"
                    and row["state"] == "queued"
                    and row["wait_reason"] == "oci_finalize"
                    and row["effect_knowledge"] == "none"
                    and previous["state"] == "needs_attention"
                    and previous["effect_knowledge"] == "none"
                    and proof.receipt is None
                    and previous["intent_event_id"] == row["current_intent_event_id"]
                    and previous["intent_revision"] == row["current_intent_revision"]
                ):
                    return proof, False
                self.authorize(connection, row, plan)
                fresh = ChildSetupEvidence(
                    safe_code="OCI_SETUP_DISPATCHED",
                    operation_id=identifier,
                    attempt_id=uuid4(),
                    operation_revision=row["revision"] + 1,
                    plan=plan,
                )
                event = self.authority._audit(connection, row, fresh)
                changed = connection.execute(
                    update(operation_step)
                    .where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == identifier,
                        operation_step.c.step_key == plan.step_key,
                        operation_step.c.current_attempt_id == proof.attempt_id,
                        operation_step.c.intent_event_id == previous["intent_event_id"],
                        operation_step.c.intent_revision == previous["intent_revision"],
                        operation_step.c.evidence_event_id == previous["evidence_event_id"],
                        operation_step.c.state == "needs_attention",
                        operation_step.c.effect_knowledge == "none",
                    )
                    .values(
                        state="running",
                        effect_knowledge="unknown",
                        current_attempt_id=fresh.attempt_id,
                        attempt_number=previous["attempt_number"] + 1,
                        execution_generation=previous["execution_generation"] + 1,
                        last_outcome=fresh.model_dump(mode="json"),
                        evidence_event_id=event,
                    )
                )
                if changed.rowcount != 1:
                    raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")
                self._project(connection, row, fresh, "running", "unknown")
                return fresh, True
            self.authorize(connection, row, plan)
            if row["state"] != "queued" or row["effect_knowledge"] == "unknown":
                raise ChildSetupBlocked("OCI_SETUP_NOT_DISPATCHABLE")
            proof = ChildSetupEvidence(
                safe_code="OCI_SETUP_DISPATCHED",
                operation_id=identifier,
                attempt_id=uuid4(),
                operation_revision=row["revision"] + 1,
                plan=plan,
            )
            event = self.authority._audit(connection, row, proof)
            connection.execute(
                operation_step.insert().values(
                    workspace_id=self.workspace,
                    operation_id=identifier,
                    intent_revision=row["current_intent_revision"],
                    intent_event_id=row["current_intent_event_id"],
                    step_key=plan.step_key,
                    command_kind="oci_onboarding",
                    contract_version="oci-setup-1",
                    inputs=plan.model_dump(mode="json"),
                    state="running",
                    execution_generation=1,
                    attempt_number=1,
                    current_attempt_id=proof.attempt_id,
                    effect_knowledge="unknown",
                    last_outcome=proof.model_dump(mode="json"),
                    evidence_event_id=event,
                )
            )
            self._project(connection, row, proof, "running", "unknown")
            return proof, True

    # Projection updates are allowed only for the exact in-flight operation revision and phase.
    def _project(self, connection, row, proof, state, effect):
        connection.execute(
            update(operation)
            .where(operation.c.workspace_id == self.workspace, operation.c.id == row["id"])
            .values(
                state=state,
                stage=proof.plan.step_key,
                effect_knowledge=effect,
                revision=row["revision"] + 1,
                updated_at=self.authority.clock(),
            )
        )

    # Recheck authority after provider preflight, immediately before the one external request.
    def before_send(self, expected):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, expected.operation_id)
            self.authorize(connection, row, expected.plan)
            step = self._step(connection, expected.operation_id, expected.plan.step_key)
            if (
                row["state"] != "running"
                or row["revision"] != expected.operation_revision
                or row["stage"] != expected.plan.step_key
                or step is None
                or step["state"] != "running"
                or step["effect_knowledge"] != "unknown"
                or self.evidence(connection, step) != expected
                or step["intent_event_id"] != row["current_intent_event_id"]
                or step["intent_revision"] != row["current_intent_revision"]
            ):
                raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")

    # Retain accepted IDs before readback; late results cannot reopen advanced or cancelled work.
    def publish(self, expected, receipt, *, verified=False, projection_revision=None):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, expected.operation_id)
            step = self._step(connection, expected.operation_id, expected.plan.step_key)
            if step is None:
                raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")
            previous = self.evidence(connection, step)
            enriched = {"revision"}
            if (
                isinstance(previous.receipt, ChildRecoveryPasswordInstalled)
                and previous.receipt.password_set_at is None
            ):
                enriched.add("password_set_at")
            if (
                previous.attempt_id != expected.attempt_id
                or previous.plan != expected.plan
                or previous.operation_revision != expected.operation_revision
                or previous.receipt is not None
                and previous.receipt.model_dump(exclude=enriched)
                != receipt.model_dump(exclude=enriched)
            ):
                raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")
            if previous.safe_code == "OCI_SETUP_VERIFIED":
                return previous
            if previous.safe_code in {
                "OCI_SETUP_NOT_SENT",
                "OCI_SETUP_UNCERTAIN",
                "OCI_SETUP_NOT_REQUIRED",
            }:
                raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")
            if verified and previous.safe_code != "OCI_SETUP_RECEIPTED":
                raise ChildSetupBlocked("OCI_SETUP_RECEIPT_REQUIRED")
            if isinstance(receipt, BaselineObjectBinding):
                if receipt.baseline_id != expected.plan.baseline_id:
                    raise ChildSetupBlocked("OCI_SETUP_PLAN_CHANGED")
            result = ChildSetupEvidence(
                safe_code="OCI_SETUP_VERIFIED" if verified else "OCI_SETUP_RECEIPTED",
                operation_id=expected.operation_id,
                attempt_id=expected.attempt_id,
                operation_revision=expected.operation_revision,
                plan=expected.plan,
                receipt=receipt,
            )
            event = self.authority._audit(connection, row, result)
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == expected.operation_id,
                    operation_step.c.intent_revision == step["intent_revision"],
                    operation_step.c.step_key == expected.plan.step_key,
                )
                .values(
                    state="verified" if verified else "running",
                    effect_knowledge="known" if verified else "unknown",
                    last_outcome=result.model_dump(mode="json"),
                    evidence_event_id=event,
                    verified_at=self.authority.clock() if verified else None,
                )
            )
            # A resumed retirement ACK may still have the generic finalization stage. Its exact
            # current revision/intent and queued state permit only readback publication here.
            if (
                verified
                and row["state"] in {"queued", "running", "needs_attention"}
                and row["revision"]
                == (
                    projection_revision
                    if projection_revision is not None
                    else expected.operation_revision
                )
                and (
                    row["stage"] == expected.plan.step_key
                    or isinstance(expected.plan.inputs, ChildRetirementInput)
                    and row["state"] == "queued"
                    and row["wait_reason"] == "oci_finalize"
                    and previous.safe_code == "OCI_SETUP_RECEIPTED"
                )
                and row["current_intent_event_id"] == step["intent_event_id"]
            ):
                self._project(connection, row, expected, "queued", "known")
            return result

    # Only proven pre-egress expiry can queue another preflight. Lost responses stay held.
    def failed(self, expected, *, not_sent, failure=None, renew=False):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, expected.operation_id)
            step = self._step(connection, expected.operation_id, expected.plan.step_key)
            if step is None:
                raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")
            previous = self.evidence(connection, step)
            if (
                previous.attempt_id != expected.attempt_id
                or previous.plan != expected.plan
                or previous.operation_revision != expected.operation_revision
            ):
                raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")
            if previous.safe_code != "OCI_SETUP_DISPATCHED":
                return previous
            result = previous.model_copy(
                update={
                    "safe_code": "OCI_SETUP_NOT_SENT" if not_sent else "OCI_SETUP_UNCERTAIN",
                    **safe_http_failure(failure),
                }
            )
            event = self.authority._audit(connection, row, result)
            effect = "none" if not_sent else "unknown"
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == expected.operation_id,
                    operation_step.c.step_key == expected.plan.step_key,
                    operation_step.c.intent_revision == step["intent_revision"],
                )
                .values(
                    state="needs_attention",
                    effect_knowledge=effect,
                    last_outcome=result.model_dump(mode="json"),
                    evidence_event_id=event,
                )
            )
            if (
                row["state"] == "running"
                and row["revision"] == expected.operation_revision
                and row["stage"] == expected.plan.step_key
                and row["current_intent_event_id"] == step["intent_event_id"]
            ):
                # Keep an expired unsent retirement eligible for the same delivery's
                # bounded renewal. The original attempt remains closed in the journal.
                state = "queued" if renew and not_sent else "needs_attention"
                self._project(connection, row, expected, state, effect)
            return result

    # Checkpoint reads have no write claim; pin their current revision and exact setup approval.
    def observe_read(self, identifier, check):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            if row["wait_reason"] != "oci_setup" or row["state"] not in {
                "queued",
                "running",
                "needs_attention",
            }:
                raise ChildSetupBlocked("OCI_BOOTSTRAP_SETUP_PHASE_REQUIRED")
            intent = self.authority._intent(connection, row, writing=False)
            approved, handoff = approved_context(connection, self.workspace, row, intent)
            revision, event_id = row["revision"], row["current_intent_event_id"]

        # Credentials are read only while this exact approval and phase remain current.
        def current():
            with self.engine.begin() as connection:
                row = self.authority._locked(connection, identifier)
                intent = self.authority._intent(connection, row, writing=False)
                actual = approved_context(connection, self.workspace, row, intent)
                if (
                    row["revision"] != revision
                    or row["wait_reason"] != "oci_setup"
                    or row["current_intent_event_id"] != event_id
                    or row["state"] in {"cancelled", "failed", "succeeded"}
                    or actual != (approved, handoff)
                ):
                    raise ValueError("OCI_SETUP_HANDOFF_CHANGED")

        return retry_read(check, guard=current)

    # Redelivery with a receipt performs reads only; missing responses require manual recovery.
    def run(self, identifier, plan, *, mutate, verify):
        expected, fresh = self.claim(identifier, plan)
        if expected.safe_code == "OCI_SETUP_VERIFIED":
            return expected.receipt
        if not fresh and expected.receipt is None:
            return None
        if fresh:
            egress_ready = False
            expired = False

            # The provider sanitizes preflight errors. Remember only an expiry raised by
            # our own gate, never a provider refusal, transport error or unknown write.
            def check_authority():
                nonlocal expired
                try:
                    self.before_send(expected)
                except RetirementReadinessExpired:
                    expired = not egress_ready and isinstance(plan.inputs, ChildRetirementInput)
                    raise

            # Only a successfully completed final authority check can make an SDK failure uncertain.
            def before_send():
                nonlocal egress_ready
                check_authority()
                egress_ready = True

            try:
                with write_retry_authority(lambda: self.before_send(expected)):
                    mutate(
                        expected.plan.inputs,
                        before_send=DispatchReadGate(before_send, check_authority),
                        capture_receipt=lambda receipt: self.publish(expected, receipt),
                    )
            except Exception as failure:
                if expired and not egress_ready:
                    refused = self.failed(expected, not_sent=True, failure=failure, renew=True)
                    if refused.safe_code == "OCI_SETUP_NOT_SENT" and refused.receipt is None:
                        raise RetirementReadinessExpired(
                            "OCI_RETIREMENT_READINESS_EXPIRED"
                        ) from None
                else:
                    self.failed(expected, not_sent=not egress_ready, failure=failure)
            with self.engine.begin() as connection:
                row = self.authority._locked(connection, identifier)
                self.authorize(connection, row, expected.plan, writing=False)
                expected = self.evidence(
                    connection, self._step(connection, identifier, plan.step_key)
                )
        if expected.receipt is None:
            if fresh:
                self.failed(expected, not_sent=not egress_ready)
            return None
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            self.authorize(connection, row, expected.plan, writing=False)
            projection_revision = row["revision"]

        # Each retry rechecks current authority and the exact phase before another read.
        # The mutation callback is outside this closure and cannot be invoked by readback retry.
        def read_current():
            with self.engine.begin() as connection:
                row = self.authority._locked(connection, identifier)
                self.authorize(connection, row, expected.plan, writing=False)
                phase = (
                    "oci_finalize"
                    if isinstance(expected.plan.inputs, ChildRetirementInput)
                    else "oci_setup"
                )
                if (
                    row["revision"] != projection_revision
                    or row["wait_reason"] != phase
                    or row["state"] not in {"queued", "running", "needs_attention"}
                ):
                    raise ChildSetupBlocked("OCI_SETUP_ATTEMPT_CHANGED")

        try:
            verified_receipt = retry_read(lambda: verify(expected.receipt), guard=read_current)
        except Exception:
            return None
        return self.publish(
            expected, verified_receipt, verified=True, projection_revision=projection_revision
        ).receipt
