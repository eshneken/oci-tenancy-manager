"""Retire a rejected create's exact unused bootstrap custody through its existing evidence."""

from sqlalchemy import select, update

from otm.providers.oci_write_transport import write_retry_authority
from otm.providers.read_backoff_oci import DispatchReadGate, read_failure_details, retry_read
from otm.storage.tables import operation_step, tenancy
from otm.tenancies.onboarding import load_intent


# No new operation or journal: the protected creation proof owns this single cleanup obligation.
class RejectedBootstrapCleanup:
    # Both dependencies are the native operation authority and its configured, scoped Vault writer.
    def __init__(self, authority, vault):
        self.authority, self.vault = authority, vault

    # Authenticate rejection, prospective consent and unused custody before each cleanup phase.
    def load(self, connection, identifier, *, writing=False, authorize=True):
        a = self.authority
        row = a._locked(connection, identifier)
        if authorize and row["state"] != "failed":
            return None
        step = (
            connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.workspace_id == a.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "oci:create_child",
                    operation_step.c.intent_revision == row["current_intent_revision"],
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if step is None:
            return None
        proof = a.step_evidence(connection, step)
        if proof.safe_code != "OCI_CREATE_NAME_TAKEN" or proof.retirement is None:
            return None
        intent = load_intent(connection, row, onboarding_only=False).intent
        if (
            intent.oci_cleanup_rejected_bootstrap is not True
            or step["intent_event_id"] != row["current_intent_event_id"]
            or step["intent_revision"] != row["current_intent_revision"]
            or connection.scalar(
                select(tenancy.c.id).where(
                    tenancy.c.workspace_id == a.workspace, tenancy.c.operation_id == identifier
                )
            )
            is not None
            or connection.scalar(
                select(operation_step.c.step_key)
                .where(
                    operation_step.c.workspace_id == a.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key.notin_(("oci:prepare_bootstrap", "oci:create_child")),
                )
                .limit(1)
            )
            is not None
        ):
            raise ValueError("REJECTED_BOOTSTRAP_SCOPE_CHANGED")
        prepared = a._bootstrap_ready(connection, identifier)
        if (
            prepared.reference != proof.retirement.reference
            or authorize
            and prepared.preparation.scope != self.vault.scope
        ):
            raise ValueError("REJECTED_BOOTSTRAP_SCOPE_CHANGED")
        if authorize:
            a._intent(connection, row, writing=writing)
        return row, step, proof

    # Each cleanup projection appends an immutable event while retaining the original rejection.
    def record(self, connection, row, step, proof, phase):
        changed = proof.model_copy(
            update={"retirement": proof.retirement.model_copy(update={"phase": phase})}
        )
        event = self.authority._audit(connection, row, changed)
        changed_row = connection.execute(
            update(operation_step)
            .where(
                operation_step.c.workspace_id == self.authority.workspace,
                operation_step.c.operation_id == row["id"],
                operation_step.c.step_key == "oci:create_child",
                operation_step.c.current_attempt_id == proof.attempt_id,
                operation_step.c.intent_revision == step["intent_revision"],
                operation_step.c.intent_event_id == step["intent_event_id"],
                operation_step.c.evidence_event_id == step["evidence_event_id"],
            )
            .values(last_outcome=changed.model_dump(mode="json"), evidence_event_id=event)
        )
        if changed_row.rowcount != 1:
            raise ValueError("REJECTED_BOOTSTRAP_ATTEMPT_CHANGED")
        return changed

    # A phase CAS fences the single send and prevents stale readers from replacing its receipt.
    def advance(self, identifier, expected, phase, *, writing=False, receipt=False):
        with self.authority.engine.begin() as connection:
            current = self.load(connection, identifier, writing=writing, authorize=not receipt)
            if writing and self.authority.clock() >= expected.retirement.deadline:
                raise ValueError("REJECTED_BOOTSTRAP_DEADLINE")
            if receipt and current is not None and current[2].retirement.phase == "needs_review":
                comparable = current[2].model_copy(
                    update={
                        "retirement": current[2].retirement.model_copy(
                            update={"phase": expected.retirement.phase}
                        )
                    }
                )
                if comparable == expected:
                    return self.record(connection, *current, phase)
            if current is None or current[2] != expected:
                raise ValueError("REJECTED_BOOTSTRAP_ATTEMPT_CHANGED")
            return self.record(connection, *current, phase)

    # Only pending sends and acknowledged readbacks run; interrupted dispatch is never resent.
    def run(self, identifier):
        with self.authority.engine.begin() as connection:
            # Lost authority forbids provider access, but must not prevent an exact local hold.
            current = self.load(connection, identifier, authorize=False)
            if current is not None and current[2].retirement.phase not in {
                "verified",
                "needs_review",
            }:
                try:
                    self.load(connection, identifier)
                except Exception:
                    self.record(connection, *current, "needs_review")
                    return True
        if current is None:
            return False
        row, step, proof = current
        phase = proof.retirement.phase
        if phase in {"verified", "needs_review"}:
            return True
        # Redelivery cannot know whether a send is in flight. Hold without resending; an exact
        # late acknowledgement can still replace this hold through receipt-only publication.
        if phase == "dispatched" or self.authority.clock() >= proof.retirement.deadline:
            self.advance(identifier, proof, "needs_review", receipt=True)
            return True
        if phase == "pending":
            expected = proof

            # Metadata retries may only read a still-current pending plan, never claim the send.
            def check_read():
                with self.authority.engine.begin() as connection:
                    fresh = self.load(connection, identifier, writing=True)
                    if (
                        fresh is None
                        or fresh[2] != expected
                        or self.authority.clock() >= expected.retirement.deadline
                    ):
                        raise ValueError("REJECTED_BOOTSTRAP_ATTEMPT_CHANGED")

            # Fence the one schedule request after fresh metadata and ETag checks.
            def send():
                nonlocal proof
                proof = self.advance(identifier, expected, "dispatched", writing=True)

            # Capture a successful response before independent eventually-consistent metadata reads.
            def acknowledge():
                nonlocal proof
                proof = self.advance(identifier, proof, "acknowledged", receipt=True)

            # Reauthorize the exact post-fence proof without advancing another cleanup phase.
            def retry_guard():
                with self.authority.engine.begin() as connection:
                    fresh = self.load(connection, identifier, writing=True)
                    return (
                        fresh is not None
                        and fresh[2] == proof
                        and proof.retirement.phase == "dispatched"
                        and self.authority.clock() < proof.retirement.deadline
                    )

            try:
                with write_retry_authority(retry_guard):
                    self.vault.retire_bootstrap(
                        proof.retirement.reference,
                        proof.retirement.deletion_at,
                        self.authority.clock,
                        confirmed=True,
                        before_send=DispatchReadGate(send, check_read),
                        capture_receipt=acknowledge,
                    )
            except Exception:
                # Failure after dispatch can be unknown. Preserve its send fence and do not retry.
                self.advance(identifier, proof, "needs_review", receipt=True)
                return True
        if proof.retirement.phase != "acknowledged":
            self.advance(identifier, proof, "needs_review", receipt=True)
            return True
        try:
            # Every delayed GET reauthenticates the same acknowledgement and exact custody plan.
            def readback():
                return self.vault.retired_bootstrap(
                    proof.retirement.reference, proof.retirement.deletion_at
                )

            # Supersession or revoked authority cannot be bypassed by a delayed successful read.
            def guard():
                with self.authority.engine.begin() as connection:
                    fresh = self.load(connection, identifier)
                    if (
                        fresh is None
                        or fresh[2] != proof
                        or self.authority.clock() >= proof.retirement.deadline
                    ):
                        raise ValueError("REJECTED_BOOTSTRAP_ATTEMPT_CHANGED")

            retry_read(readback, guard=guard)
        except Exception as failure:
            transient = read_failure_details(failure)["read_failure"] not in {
                "binding_mismatch",
                "verification_failed",
            }
            if transient and self.authority.clock() < proof.retirement.deadline:
                try:
                    with self.authority.engine.begin() as connection:
                        fresh = self.load(connection, identifier)
                        if (
                            fresh is None
                            or fresh[2] != proof
                            or self.authority.verified_follow_up is None
                        ):
                            raise ValueError("REJECTED_BOOTSTRAP_ATTEMPT_CHANGED")
                        self.authority.verified_follow_up(connection, identifier)
                except Exception:
                    self.advance(identifier, proof, "needs_review", receipt=True)
            else:
                self.advance(identifier, proof, "needs_review", receipt=True)
            return True
        # Retain a successful exact read even when authority is revoked during that request.
        self.advance(identifier, proof, "verified", receipt=True)
        return True
