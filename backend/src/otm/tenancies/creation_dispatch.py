"""Claim-once OCI creation over existing operation steps, with no network inside transactions."""

import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select, update

from otm.operations.contracts import IntentEventData, canonical_hash
from otm.operations.responsibility import execution_authority
from otm.providers.creation_contracts import ChildCreationSubmission
from otm.providers.creation_oci import (
    ChildCreationBlocked,
    ChildCreationNameTaken,
    observe_created_child,
)
from otm.storage.tables import (
    administrator,
    audit_event,
    operation,
    operation_step,
    org_person,
    org_recommendation,
    org_workspace,
    tenancy,
)
from otm.storage.transaction import require_transaction
from otm.tenancies.bootstrap_oci_contracts import BootstrapPreparationEvidence
from otm.tenancies.contracts import OrganizationIntent
from otm.tenancies.creation_contracts import (
    CreationClaim,
    OciCreationEvidence,
    RejectedBootstrapRetirement,
)
from otm.tenancies.directory import registry_state
from otm.tenancies.onboarding import load_intent, transition


# The host supplies a current policy check and separately configured platform facade.
class OciCreationDispatch:
    # The policy callback must check trusted workspace/parent/revision and the write kill switch.
    def __init__(
        self,
        engine,
        workspace,
        clock,
        policy_check,
        facade,
        discovery,
        work_requests,
        *,
        verified_follow_up=None,
        notifications=None,
    ):
        self.engine, self.workspace, self.clock = engine, workspace, clock
        self.policy_check, self.facade = policy_check, facade
        self.discovery, self.work_requests = discovery, work_requests
        self.verified_follow_up = verified_follow_up
        self.notifications = notifications

    # Keep OCI onboarding state changes and their lifecycle notices in the same transaction.
    def transition(self, connection, row, at, state, stage, wait_reason=None):
        transition(connection, row, at, state, stage, wait_reason)
        if self.notifications is not None:
            self.notifications.stage_operation(connection, row, at)

    # Match the administrator, workspace and operation lock order used by command admission.
    def _locked(self, connection, identifier):
        require_transaction(connection)
        anchor = connection.scalar(
            select(administrator.c.id)
            .where(
                administrator.c.workspace_id == self.workspace,
                administrator.c.identity_kind == "local_recovery",
                administrator.c.status == "active",
            )
            .with_for_update()
        )
        if anchor is None:
            raise ChildCreationBlocked("OCI_CREATION_AUTHORITY_UNAVAILABLE")
        connection.execute(
            select(org_workspace.c.id)
            .where(
                org_workspace.c.id == self.workspace,
            )
            .with_for_update()
        ).one()
        row = (
            connection.execute(
                select(operation)
                .where(
                    operation.c.workspace_id == self.workspace,
                    operation.c.id == identifier,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        return row

    # Verify exact frozen bytes and current responsible grant before a claim can authorize egress.
    def _intent(self, connection, row, *, writing=True):
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == row["id"],
                    audit_event.c.id == row["current_intent_event_id"],
                    audit_event.c.intent_revision == row["current_intent_revision"],
                    audit_event.c.kind == "operation_intent",
                )
            )
            .mappings()
            .one()
        )
        if canonical_hash(event["data"]) != event["data_hash"]:
            raise ChildCreationBlocked("OCI_CREATION_INTENT_CHANGED")
        frozen = IntentEventData.model_validate_json(json.dumps(event["data"]))
        intent = frozen.intent
        request = (
            (intent.oci_creation_request or intent.oci_import_child)
            if isinstance(intent, OrganizationIntent)
            else None
        )
        if (
            not isinstance(intent, OrganizationIntent)
            or intent.onboarding_version != 5
            or intent.workspace_id != self.workspace
            or frozen.actor.key != row["initiating_actor_subject"]
            or request is None
            or request.request_key != row["id"]
        ):
            raise ChildCreationBlocked("OCI_CREATION_INTENT_CHANGED")
        identifier, revision, actor = execution_authority(connection, row, frozen)
        grant = (
            connection.execute(
                select(administrator).where(
                    administrator.c.workspace_id == self.workspace,
                    administrator.c.id == identifier,
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            grant is None
            or grant["status"] != "active"
            or grant["authorization_revision"] != revision
            or (grant["issuer"], grant["subject"]) != (actor.issuer, actor.subject)
        ):
            raise ChildCreationBlocked("OCI_CREATION_AUTHORITY_UNAVAILABLE")
        from otm.configuration.service import published_baseline

        if published_baseline(connection, self.workspace, intent.baseline.id) != intent.baseline:
            raise ChildCreationBlocked("OCI_CREATION_INTENT_CHANGED")
        from otm.providers.baseline_oci import OciBaselineQualifier

        OciBaselineQualifier().qualify(intent.baseline.content)
        self.policy_check(connection, intent, writing=writing)
        return intent

    # Every dispatch/result event is immutable and linked to the original exact attempt.
    def _audit(self, connection, row, evidence):
        identifier = uuid4()
        payload = evidence.model_dump(mode="json")
        connection.execute(
            audit_event.insert().values(
                id=identifier,
                workspace_id=self.workspace,
                operation_id=row["id"],
                intent_revision=None,
                administrator_id=None,
                actor="otm-worker:oci-onboarding",
                actor_subject="otm-worker:oci-onboarding",
                actor_snapshot={"kind": "worker", "subject": "oci-onboarding"},
                kind="onboarding_outcome",
                at=self.clock(),
                contract_version=evidence.contract_version,
                data=payload,
                data_hash=canonical_hash(payload),
            )
        )
        return identifier

    # Child creation follows authenticated Vault custody; a mutable step flag alone grants nothing.
    def _bootstrap_ready(self, connection, identifier):
        step = (
            connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "oci:prepare_bootstrap",
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
            raise ChildCreationBlocked("OCI_BOOTSTRAP_NOT_VERIFIED")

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
            or proof.safe_code != "OCI_BOOTSTRAP_VERIFIED"
            or proof.attempt_id != step["current_attempt_id"]
            or proof.preparation.operation_id != identifier
            or proof.preparation.binding.workspace_id != self.workspace
            or proof.preparation.binding.purpose != "bootstrap-key"
            or proof.preparation.model_dump(mode="json") != step["inputs"]
            or step["command_kind"] != "oci_onboarding"
            or step["contract_version"] != "oci-bootstrap-1"
        ):
            raise ChildCreationBlocked("OCI_BOOTSTRAP_NOT_VERIFIED")
        return proof

    # Persist conservative unknown effect before egress; any prior claim permanently fences re-send.
    def claim(self, identifier):
        with self.engine.begin() as connection:
            row = self._locked(connection, identifier)
            intent = self._intent(connection, row)
            if intent.oci_creation_request is None:
                raise ChildCreationBlocked("OCI_CREATION_INTENT_CHANGED")
            if row["state"] not in {"queued", "running", "waiting", "needs_attention"}:
                return None
            existing = (
                connection.execute(
                    select(operation_step)
                    .where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == identifier,
                        operation_step.c.step_key == "oci:create_child",
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                return None
            self._bootstrap_ready(connection, identifier)
            attempt = uuid4()
            evidence = OciCreationEvidence(
                safe_code="OCI_CREATE_DISPATCHED", request_key=identifier, attempt_id=attempt
            )
            event = self._audit(connection, row, evidence)
            connection.execute(
                operation_step.insert().values(
                    workspace_id=self.workspace,
                    operation_id=identifier,
                    intent_revision=row["current_intent_revision"],
                    step_key="oci:create_child",
                    intent_event_id=row["current_intent_event_id"],
                    command_kind="oci_onboarding",
                    contract_version="oci-creation-1",
                    inputs={"request_key": str(identifier)},
                    state="running",
                    execution_generation=1,
                    attempt_number=1,
                    current_attempt_id=attempt,
                    effect_knowledge="unknown",
                    last_outcome=evidence.model_dump(mode="json"),
                    evidence_event_id=event,
                )
            )
            connection.execute(
                update(operation)
                .where(operation.c.id == identifier, operation.c.workspace_id == self.workspace)
                .values(
                    state="running",
                    stage="Create OCI tenancy",
                    effect_knowledge="unknown",
                    revision=operation.c.revision + 1,
                    updated_at=self.clock(),
                )
            )
            return CreationClaim(
                identifier,
                row["current_intent_revision"],
                row["current_intent_event_id"],
                attempt,
                intent.oci_creation_request,
                row["revision"] + 1,
            )

    # A mutable projection is usable only when its exact immutable worker evidence agrees.
    def step_evidence(self, connection, step):
        recorded = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == step["operation_id"],
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.kind == "onboarding_outcome",
                )
            )
            .mappings()
            .one()
        )
        if (
            canonical_hash(recorded["data"]) != recorded["data_hash"]
            or recorded["data"] != step["last_outcome"]
            or recorded["actor_subject"] != "otm-worker:oci-onboarding"
            or recorded["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
            or step["command_kind"] != "oci_onboarding"
            or step["contract_version"] != "oci-creation-1"
            or step["inputs"] != {"request_key": str(step["operation_id"])}
        ):
            raise ChildCreationBlocked("OCI_CREATION_ATTEMPT_CHANGED")
        evidence = OciCreationEvidence.model_validate_json(json.dumps(recorded["data"]))
        if (
            evidence.attempt_id != step["current_attempt_id"]
            or evidence.request_key != step["operation_id"]
        ):
            raise ChildCreationBlocked("OCI_CREATION_ATTEMPT_CHANGED")
        return evidence

    # A response is retained even if authority changed during egress; it grants no further writes.
    def publish(self, claim, submission, *, not_sent=False, name_taken=False):
        if (not_sent or name_taken) and submission is not None:
            raise ChildCreationBlocked("OCI_CREATION_RESULT_CHANGED")
        if submission is not None:
            submission = ChildCreationSubmission.model_validate(submission)
            if submission.request_key != claim.operation_id:
                raise ChildCreationBlocked("OCI_CREATION_RESULT_CHANGED")
        with self.engine.begin() as connection:
            row = self._locked(connection, claim.operation_id)
            step = (
                connection.execute(
                    select(operation_step)
                    .where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == claim.operation_id,
                        operation_step.c.intent_revision == claim.intent_revision,
                        operation_step.c.step_key == "oci:create_child",
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if (
                step is None
                or step["current_attempt_id"] != claim.attempt_id
                or step["intent_event_id"] != claim.intent_event_id
            ):
                raise ChildCreationBlocked("OCI_CREATION_ATTEMPT_CHANGED")
            previous = self.step_evidence(connection, step)
            if previous.safe_code != "OCI_CREATE_DISPATCHED":
                return
            if step["state"] != "running" or step["effect_knowledge"] != "unknown":
                raise ChildCreationBlocked("OCI_CREATION_ATTEMPT_CHANGED")
            retirement = None
            if name_taken and row["revision"] == claim.operation_revision:
                original = load_intent(connection, row, onboarding_only=False).intent
                if original.oci_cleanup_rejected_bootstrap is True:
                    prepared = self._bootstrap_ready(connection, claim.operation_id)
                    now = self.clock()
                    retirement = RejectedBootstrapRetirement(
                        reference=prepared.reference,
                        deletion_at=(now + timedelta(days=8)).replace(microsecond=0),
                        deadline=now + timedelta(minutes=10),
                        phase="pending",
                    )
            evidence = OciCreationEvidence(
                safe_code="OCI_CREATE_ACCEPTED"
                if submission
                else "OCI_CREATE_NOT_SENT"
                if not_sent and not name_taken
                else "OCI_CREATE_NAME_TAKEN"
                if name_taken
                else "OCI_CREATE_UNCERTAIN",
                request_key=claim.operation_id,
                attempt_id=claim.attempt_id,
                submission=submission,
                rejection_not_sent=not_sent if name_taken else None,
                retirement=retirement,
            )
            event = self._audit(connection, row, evidence)
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == claim.operation_id,
                    operation_step.c.intent_revision == claim.intent_revision,
                    operation_step.c.step_key == "oci:create_child",
                    operation_step.c.current_attempt_id == claim.attempt_id,
                )
                .values(
                    state="verified" if submission else "needs_attention",
                    effect_knowledge="none" if not_sent or name_taken else "unknown",
                    last_outcome=evidence.model_dump(mode="json"),
                    evidence_event_id=event,
                    verified_at=self.clock() if submission else None,
                )
            )
            if (
                row["revision"] == claim.operation_revision
                and row["state"] == "running"
                and row["stage"] == "Create OCI tenancy"
                and row["current_intent_event_id"] == claim.intent_event_id
                and row["current_intent_revision"] == claim.intent_revision
            ):
                if name_taken:
                    self.release_rejected_name(connection, row)
                connection.execute(
                    update(operation)
                    .where(
                        operation.c.id == claim.operation_id,
                        operation.c.workspace_id == self.workspace,
                    )
                    .values(
                        state="waiting"
                        if submission
                        else "failed"
                        if name_taken
                        else "needs_attention",
                        effect_knowledge="known"
                        if name_taken
                        else "none"
                        if not_sent
                        else "unknown",
                        stage="Observe OCI creation"
                        if submission
                        else "Tenancy name is taken"
                        if name_taken
                        else "Creation preflight blocked"
                        if not_sent
                        else "Reconcile uncertain OCI creation",
                        wait_reason=None if name_taken else "oci_creation",
                        completed_at=self.clock() if name_taken else None,
                        revision=operation.c.revision + 1,
                        updated_at=self.clock(),
                    )
                )
                if not submission and self.notifications is not None:
                    self.notifications.stage_operation(connection, row, self.clock())
                if retirement is not None and self.verified_follow_up is not None:
                    self.verified_follow_up(connection, claim.operation_id)

    # Confirmed no-child rejection releases only this request's reservation and related reviews.
    # The Vault credential and original immutable attempts remain retained for owned cleanup.
    def release_rejected_name(self, connection, row):
        intent = load_intent(connection, row, onboarding_only=False).intent
        if (
            connection.scalar(
                select(tenancy.c.id).where(
                    tenancy.c.workspace_id == self.workspace, tenancy.c.operation_id == row["id"]
                )
            )
            is not None
        ):
            raise ChildCreationBlocked("OCI_CREATION_RESULT_CHANGED")
        state = registry_state(connection, self.workspace)
        handed = tuple(
            r
            for r in state.reviews
            if r["operation_id"] == row["id"] and r["category"] == "actionable"
        )
        released = connection.execute(
            update(org_person)
            .where(
                org_person.c.workspace_id == self.workspace,
                org_person.c.id == intent.target.person_id,
                org_person.c.pending_operation_id == row["id"],
            )
            .values(
                pending_operation_id=None,
                setup_required=any(r["kind"] == "TENANCY_SETUP_REVIEW" for r in handed),
            )
        )
        if released.rowcount != 1:
            raise ChildCreationBlocked("OCI_CREATION_RESERVATION_CHANGED")
        for case in handed:
            candidate = state.people.get(case["person_id"])
            if candidate and candidate.email in state.supplied:
                connection.execute(
                    update(org_recommendation)
                    .where(
                        org_recommendation.c.workspace_id == self.workspace,
                        org_recommendation.c.id == case["id"],
                        org_recommendation.c.operation_id == row["id"],
                    )
                    .values(
                        status="open",
                        resolved_at=None,
                        resolution=None,
                        operation_id=None,
                    )
                )
        connection.execute(
            update(org_workspace)
            .where(
                org_workspace.c.id == self.workspace,
            )
            .values(registry_revision=org_workspace.c.registry_revision + 1)
        )

    # Recheck the exact claimed attempt after provider preflight, immediately before create egress.
    def before_send(self, claim, snapshot):
        with self.engine.begin() as connection:
            row = self._locked(connection, claim.operation_id)
            intent = self._intent(connection, row)
            step = (
                connection.execute(
                    select(operation_step)
                    .where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == claim.operation_id,
                        operation_step.c.intent_revision == claim.intent_revision,
                        operation_step.c.step_key == "oci:create_child",
                    )
                    .with_for_update()
                )
                .mappings()
                .one()
            )
            proof = self.step_evidence(connection, step)
            if (
                proof.safe_code != "OCI_CREATE_DISPATCHED"
                or row["revision"] != claim.operation_revision
                or row["state"] != "running"
                or row["current_intent_event_id"] != claim.intent_event_id
                or row["current_intent_revision"] != claim.intent_revision
                or step["current_attempt_id"] != claim.attempt_id
                or step["state"] != "running"
                or step["effect_knowledge"] != "unknown"
                or snapshot.parent_tenancy_ocid != intent.parent_tenancy_ocid
                or snapshot.organization_id != intent.organization_id
            ):
                raise ChildCreationBlocked("OCI_CREATION_ATTEMPT_CHANGED")

    # The SDK runs only after the claim commits; duplicate delivery cannot call create again.
    def run(self, identifier):
        claim = self.claim(identifier)
        if claim is None:
            return
        try:
            submission = self.facade.submit(
                claim.request, before_send=lambda snapshot: self.before_send(claim, snapshot)
            )
        except ChildCreationNameTaken as failure:
            self.publish(claim, None, not_sent=failure.not_sent, name_taken=True)
            return
        except ChildCreationBlocked as failure:
            self.publish(claim, None, not_sent=str(failure) == "CHILD_CREATION_PREFLIGHT_FAILED")
            return
        except Exception:
            self.publish(claim, None)
            return
        self.publish(claim, submission)

    # Reconciliation cannot dispatch creation, even when the original response is missing.
    def observe(self, identifier):
        with self.engine.begin() as connection:
            row = self._locked(connection, identifier)
            intent = self._intent(connection, row, writing=False)
            step = (
                connection.execute(
                    select(operation_step).where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == identifier,
                        operation_step.c.intent_revision == row["current_intent_revision"],
                        operation_step.c.step_key == "oci:create_child",
                    )
                )
                .mappings()
                .one()
            )
            evidence = self.step_evidence(connection, step)
            if evidence.submission is None:
                raise ChildCreationBlocked("CHILD_CREATION_RECONCILIATION_REQUIRED")
            request = intent.oci_creation_request
        return observe_created_child(
            self.discovery,
            self.work_requests,
            request,
            evidence.submission,
            expected_parent=intent.parent_tenancy_ocid,
            expected_organization=intent.organization_id,
        )

    # Store exact child evidence after observation; stale results cannot reopen or retarget an
    # operation.
    def observe_and_record(self, identifier):
        with self.engine.begin() as connection:
            before = self._locked(connection, identifier)
            self._intent(connection, before, writing=False)
            expected_revision = before["revision"]
        child = self.observe(identifier)
        if child is None:
            return None
        with self.engine.begin() as connection:
            row = self._locked(connection, identifier)
            intent = self._intent(connection, row, writing=False)
            step = (
                connection.execute(
                    select(operation_step)
                    .where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == identifier,
                        operation_step.c.step_key == "oci:create_child",
                    )
                    .with_for_update()
                )
                .mappings()
                .one()
            )
            previous = self.step_evidence(connection, step)
            if previous.safe_code == "OCI_CREATE_VERIFIED":
                if previous.child != child:
                    raise ChildCreationBlocked("OCI_CREATION_RESULT_CHANGED")
                return child
            if (
                previous.safe_code != "OCI_CREATE_ACCEPTED"
                or child.parent_tenancy_ocid != intent.parent_tenancy_ocid
                or child.organization_id != intent.organization_id
                or child.observed_name != intent.name
                or child.requested_home_region != intent.home_region
            ):
                raise ChildCreationBlocked("OCI_CREATION_RESULT_CHANGED")
            result = OciCreationEvidence(
                safe_code="OCI_CREATE_VERIFIED",
                request_key=identifier,
                attempt_id=previous.attempt_id,
                submission=previous.submission,
                child=child,
            )
            event = self._audit(connection, row, result)
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "oci:create_child",
                    operation_step.c.intent_revision == step["intent_revision"],
                )
                .values(
                    last_outcome=result.model_dump(mode="json"),
                    evidence_event_id=event,
                    effect_knowledge="known",
                    verified_at=self.clock(),
                )
            )
            # Native continuation commits with the cloud fact, closing the registration crash gap.
            if (
                self.verified_follow_up is not None
                and row["state"] not in {"succeeded", "failed", "cancelled"}
                and row["current_intent_event_id"] == step["intent_event_id"]
            ):
                self.verified_follow_up(connection, identifier)
            if (
                row["state"] == "waiting"
                and row["revision"] == expected_revision
                and row["stage"] == "Observe OCI creation"
                and row["current_intent_event_id"] == step["intent_event_id"]
                and row["current_intent_revision"] == step["intent_revision"]
            ):
                connection.execute(
                    update(operation)
                    .where(operation.c.workspace_id == self.workspace, operation.c.id == identifier)
                    .values(
                        state="waiting",
                        effect_knowledge="known",
                        stage="Activate tenancy and set up bootstrap access",
                        wait_reason="onboarding_handoff",
                        revision=operation.c.revision + 1,
                        updated_at=self.clock(),
                    )
                )
            return child
