"""Retire both parent Vault secrets after the verified child termination retention window."""

import json
from dataclasses import dataclass
from datetime import timedelta
from math import ceil
from typing import Literal

from pydantic import model_validator
from sqlalchemy import select

from otm.contracts import Contract, UtcInstant
from otm.operations.contracts import canonical_hash
from otm.providers.oci_write_transport import write_retry_authority
from otm.providers.read_backoff_oci import SigningPropagationPending, signing_propagation_failure
from otm.secrets.vault_writer_oci import SecretReference, VaultMutationUncertain
from otm.storage.tables import audit_event, recovery_credential, signing_credential, tenancy
from otm.tenancies.contracts import OrganizationIntent
from otm.tenancies.management_oci import read_management_genesis
from otm.tenancies.onboarding import load_intent

WORKER = "otm-worker:oci-onboarding"
VERSION = "oci-termination-cleanup-1"
TENANCY_RETENTION = timedelta(days=30)
SCHEDULE_POLL = timedelta(minutes=2)
SCHEDULE_LIMIT = timedelta(hours=1)
# OCI's one-day minimum includes time in flight to the Vault control plane.
RETENTION = timedelta(days=1, minutes=1)


# Persist each independent confirmation/fence so a later delivery can skip completed steps.
class CleanupEvidence(Contract):
    contract_version: Literal["oci-termination-cleanup-1"] = VERSION
    safe_code: Literal[
        "OCI_TERMINATION_CLEANUP_QUEUED",
        "OCI_TERMINATION_SECRET_SCHEDULE_SENT",
        "OCI_TERMINATION_SECRET_DELETION_SCHEDULED",
        "OCI_TERMINATION_SECRET_DELETED",
        "OCI_TERMINATION_CLEANUP_NEEDS_REVIEW",
        "OCI_TERMINATION_CLEANUP_RECHECK",
    ]
    due: UtcInstant | None = None
    secret: SecretReference | None = None

    # A durable checkpoint carries exactly the fields required by its effect.
    @model_validator(mode="after")
    def complete_evidence(self):
        if (self.due is not None) != (self.safe_code in {QUEUED, SENT, SCHEDULED, RECHECK}) or (
            self.secret is not None
        ) != (self.safe_code in {SENT, SCHEDULED, DELETED}):
            raise ValueError("OCI_TERMINATION_CLEANUP_EVIDENCE_INVALID")
        return self


QUEUED = "OCI_TERMINATION_CLEANUP_QUEUED"
SENT = "OCI_TERMINATION_SECRET_SCHEDULE_SENT"  # nosec B105: event code
SCHEDULED = "OCI_TERMINATION_SECRET_DELETION_SCHEDULED"  # nosec B105: event code
DELETED = "OCI_TERMINATION_SECRET_DELETED"  # nosec B105: event code
REVIEW = "OCI_TERMINATION_CLEANUP_NEEDS_REVIEW"
RECHECK = "OCI_TERMINATION_CLEANUP_RECHECK"


# A delivery works against one immutable termination and the two original custody bindings.
@dataclass(frozen=True)
class CleanupContext:
    row: dict
    intent: OrganizationIntent
    journal: dict
    references: tuple[SecretReference, SecretReference]


# Follow-up uses the original native operation lock and existing protected append-only audit store.
class OciTerminationCleanup:
    # Use only configured parent Vault custody for the retired child.
    def __init__(self, termination, vault):
        self.termination, self.vault = termination, vault
        self.authority, self.enqueuer = termination.authority, termination.enqueuer
        self.engine, self.workspace, self.clock = (
            termination.engine,
            termination.workspace,
            termination.clock,
        )

    # Commit the first deadline with successful termination so restarts cannot lose the follow-up.
    def enqueue(self, connection, row, at, started_at):
        due = (started_at or at) + TENANCY_RETENTION
        self.authority._audit(connection, row, CleanupEvidence(safe_code=QUEUED, due=due))
        self.defer(connection, row["id"], due)

    # Persistent ETAs do not occupy a worker or extend the original termination wait.
    def defer(self, connection, identifier, due):
        self.enqueuer.enqueue(
            connection,
            identifier,
            delay_seconds=max(1, ceil((due - self.clock()).total_seconds())),
            deduplicate=True,
        )

    # Read only worker-authored append-only evidence from this exact operation.
    def events(self, connection, identifier):
        records = connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == self.workspace,
                audit_event.c.operation_id == identifier,
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == VERSION,
            )
        ).mappings()
        result = {}
        for record in records:
            if (
                canonical_hash(record["data"]) != record["data_hash"]
                or record["actor_subject"] != WORKER
                or record["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
            ):
                raise ValueError("OCI_TERMINATION_CLEANUP_EVIDENCE_INVALID")
            event = CleanupEvidence.model_validate_json(json.dumps(record["data"]))
            key = event.safe_code, event.secret
            if key in result:
                if event.safe_code != RECHECK:
                    raise ValueError("OCI_TERMINATION_CLEANUP_EVIDENCE_INVALID")
                if event.due <= result[key].due:
                    continue
            result[key] = event
        return result

    # Recheck retired registry, original provider proof, parent scope and both immutable bindings.
    def current(self, connection, identifier):
        from otm.tenancies.termination_oci import OciTerminationEvidence

        row = self.authority._locked(connection, identifier)
        if row["kind"] != "organization_action" or row["state"] != "succeeded":
            raise ValueError("OCI_TERMINATION_CLEANUP_OPERATION_CHANGED")
        journal = self.events(connection, identifier)
        if (QUEUED, None) not in journal or (REVIEW, None) in journal:
            return None
        intent = load_intent(connection, row, onboarding_only=False).intent
        policy = self.termination.current_policy()
        if (
            policy.workspace_id != self.workspace
            or policy.policy_revision != intent.policy_revision
            or policy.organization_id != intent.organization_id
            or policy.parent_tenancy_ocid != intent.parent_tenancy_ocid
            or intent.oci_termination_source is None
            or not intent.whole_tenancy_deletion
            or not intent.oci_termination_user_purge
        ):
            raise ValueError("OCI_TERMINATION_CLEANUP_SCOPE_CHANGED")
        child = (
            connection.execute(
                select(tenancy)
                .where(
                    tenancy.c.workspace_id == self.workspace,
                    tenancy.c.id == intent.pending_tenancy_id,
                    tenancy.c.provider_mode == "oci",
                    tenancy.c.origin == "create",
                    tenancy.c.status == "terminated",
                    tenancy.c.operation_id.is_(None),
                    tenancy.c.last_operation_id == identifier,
                    tenancy.c.tenancy_ocid == intent.target.tenancy_ocid,
                    tenancy.c.parent_tenancy_ocid == intent.parent_tenancy_ocid,
                    tenancy.c.organization_id == intent.organization_id,
                    tenancy.c.home_region == intent.home_region,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        step = self.termination.step(connection, row)
        source = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == identifier,
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-termination-1",
                    audit_event.c.actor_subject == WORKER,
                )
            )
            .mappings()
            .one()
        )
        evidence = OciTerminationEvidence.model_validate_json(json.dumps(source["data"]))
        if (
            step["state"] != "verified"
            or step["effect_knowledge"] != "known"
            or step["inputs"].get("user_purge_verified") is not True
            or evidence.safe_code != "OCI_TERMINATION_INITIATED"
            or canonical_hash(source["data"]) != source["data_hash"]
            or evidence.receipt.target != self.termination.target(identifier, intent)
            or journal[QUEUED, None].due
            != (
                (evidence.work_request.started_at if evidence.work_request else None)
                or row["completed_at"]
            )
            + TENANCY_RETENTION
        ):
            raise ValueError("OCI_TERMINATION_CLEANUP_EVIDENCE_INVALID")

        # Credential retirement preserves the original genesis; require both retired heads.
        def retired(table):
            return (
                connection.execute(
                    select(table).where(
                        table.c.workspace_id == self.workspace,
                        table.c.tenancy_id == child["id"],
                        table.c.state == "retired",
                        table.c.source_operation_id == intent.oci_termination_source,
                    )
                )
                .mappings()
                .one()
            )

        signing = retired(signing_credential)
        recovery = retired(recovery_credential)
        genesis = read_management_genesis(
            connection,
            self.workspace,
            intent.oci_termination_source,
            signing["source_evidence_event_id"],
        )
        automation, password = genesis.signer.credential, genesis.recovery.reference
        if (
            genesis.tenancy_id != child["id"]
            or genesis.signer.child.tenancy_ocid != child["tenancy_ocid"]
            or genesis.signer.child.parent_tenancy_ocid != child["parent_tenancy_ocid"]
            or genesis.signer.child.organization_id != child["organization_id"]
            or automation.binding.purpose != "automation-key"
            or password.binding.purpose != "recovery-password"
            or automation.binding.workspace_id != self.workspace
            or password.binding.workspace_id != self.workspace
            or automation.binding.credential_id != signing["id"]
            or password.binding.credential_id != recovery["id"]
            or password.secret_ocid != recovery["location"]["secret_reference"]
            or automation.secret_ocid == password.secret_ocid
        ):
            raise ValueError("OCI_TERMINATION_CLEANUP_BINDING_CHANGED")
        return CleanupContext(dict(row), intent, journal, (automation, password))

    # Compare fresh authority, custody and audit facts before every read or mutation fence.
    def record(self, identifier, context, event, *, next_at=None):
        with self.engine.begin() as connection:
            fresh = self.current(connection, identifier)
            if fresh != context:
                raise ValueError("OCI_TERMINATION_CLEANUP_AUTHORITY_CHANGED")
            if event is not None:
                self.authority._audit(connection, context.row, event)
            if next_at is not None:
                if next_at > self.clock():
                    self.authority._audit(
                        connection, context.row, CleanupEvidence(safe_code=RECHECK, due=next_at)
                    )
                self.defer(connection, identifier, next_at)

    # Pending provider work and scheduled retention get their own durable eligibility time.
    def run(self, identifier):
        with self.engine.begin() as connection:
            context = self.current(connection, identifier)
        if context is None:
            return
        now = self.clock()
        due = context.journal[QUEUED, None].due
        recheck = context.journal.get((RECHECK, None))
        if now < max(due, recheck.due if recheck is not None else due):
            return

        # Reads get a fresh, short database authority check and no transaction spans OCI I/O.
        def guard():
            self.record(identifier, context, None)

        next_at = []
        for reference in context.references:
            if (DELETED, reference) in context.journal:
                continue
            try:
                event, revisit = self.secret(identifier, context, reference, now, guard)
            except Exception as error:
                if isinstance(error, SigningPropagationPending) or signing_propagation_failure(
                    error
                ):
                    sent = context.journal.get((SENT, reference))
                    scheduled = context.journal.get((SCHEDULED, reference))
                    limit = (
                        scheduled.due
                        if scheduled is not None
                        else sent.due - RETENTION
                        if sent is not None
                        else due + timedelta(days=2)
                    )
                    self.wait(identifier, context, now + SCHEDULE_POLL, limit + SCHEDULE_LIMIT)
                    return
                self.record(identifier, context, CleanupEvidence(safe_code=REVIEW))
                return
            if event is not None:
                self.record(identifier, context, event, next_at=revisit)
                return
            if revisit is False:
                return
            if revisit is not None:
                next_at.append(revisit)
        if next_at:
            self.record(identifier, context, None, next_at=min(next_at))

    # Unverifiable or unexpectedly long waits preserve custody and leave a durable review outcome.
    def wait(self, identifier, context, next_at, limit):
        if self.clock() >= limit:
            self.record(identifier, context, CleanupEvidence(safe_code=REVIEW))
        else:
            self.record(identifier, context, None, next_at=min(next_at, limit))

    # Handle one exact secret. Each checkpoint is committed before the next native delivery.
    def secret(self, identifier, context, reference, now, guard):
        sent = context.journal.get((SENT, reference))
        scheduled = context.journal.get((SCHEDULED, reference))
        if scheduled is not None and now < scheduled.due:
            return None, scheduled.due
        observed = self.vault.terminated_secret(
            reference,
            after_due=scheduled is not None,
            read_guard=guard,
        )
        if scheduled is not None:
            if observed is None or observed.data.lifecycle_state == "DELETED":
                return CleanupEvidence(safe_code=DELETED, secret=reference), now
            raise SigningPropagationPending()
        state, deletion = observed.data.lifecycle_state, observed.data.time_of_deletion
        if state == "PENDING_DELETION" and deletion is not None:
            if sent is not None and deletion not in {
                sent.due,
                sent.due.replace(microsecond=sent.due.microsecond // 1000 * 1000),
            }:
                raise ValueError("VAULT_TERMINATION_DELETION_DATE_CHANGED")
            return CleanupEvidence(safe_code=SCHEDULED, secret=reference, due=deletion), now
        if sent is not None or state in {"UPDATING", "SCHEDULING_DELETION"}:
            raise SigningPropagationPending()
        planned = now + RETENTION
        expected = CleanupEvidence(safe_code=SENT, secret=reference, due=planned)
        next_at = now + SCHEDULE_POLL

        # Commit the exact schedule claim and its readback before sending to the provider.
        def fence():
            self.record(identifier, context, expected, next_at=next_at)

        # Compare just the predicted post-fence facts with current authority, without a new claim.
        def retry_guard():
            with self.engine.begin() as connection:
                current = self.current(connection, identifier)
                if current is None:
                    return False
                journal = {**context.journal, (SENT, reference): expected}
                recheck = CleanupEvidence(safe_code=RECHECK, due=next_at)
                if current.journal.get((RECHECK, None)) == recheck:
                    journal[RECHECK, None] = recheck
                return current == CleanupContext(
                    context.row, context.intent, journal, context.references
                )

        try:
            with write_retry_authority(retry_guard):
                self.vault.schedule_terminated_secret(
                    reference, observed, planned, before_send=fence
                )
        except VaultMutationUncertain:
            pass
        # The committed fence already queued readback. Do not use this stale context again.
        return None, False
