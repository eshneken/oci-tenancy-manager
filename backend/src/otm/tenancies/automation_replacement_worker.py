"""Verify a queued automation replacement and publish its atomic identity cutover."""

from datetime import timedelta

from sqlalchemy import select, update

from otm.auth.service import SessionFailure
from otm.operations.contracts import ActorIdentity, canonical_hash
from otm.providers.automation_replacement_oci import verify_automation_replacement
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import admin_session, administrator, operation
from otm.tenancies.automation_replacement_records import (
    cancel_delivery,
    publish_replacement,
    scheduled_rotation,
)
from otm.tenancies.signing_key_records import current_key


# Reuse the signing worker's lock order and native job exclusion for the replacement admission.
class AutomationReplacementWorker:
    # OCI access is the same retained Vault runtime used by every ordinary signing operation.
    def __init__(self, signing, runtime):
        self.signing, self.runtime = signing, runtime

    # Validate the initiating session, child revision and original queued rotation at each read.
    def authority(self, connection, values):
        row, frozen, child, head = values
        intent = frozen.intent
        cutover = intent.replacement
        policy = self.runtime.policy()
        if (
            row["state"] != "queued"
            or child["status"] != "active"
            or child["operation_id"] is not None
            or child["revision"] != cutover.tenancy_revision
            or head["state"] != "usable"
            or current_key(head) != intent.old
            or head["rotation_operation_id"] != cutover.rotation_id
            or head["connection_id"] != intent.connection_id
            or not intent.old.version.material_created_at
            <= self.runtime.clock()
            < intent.old.retire_at
            or policy.execution_paused
            or canonical_hash(policy.policy.model_dump(mode="json")) != intent.policy_hash
        ):
            raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
        session = (
            connection.execute(
                select(
                    admin_session.c.issuer,
                    admin_session.c.subject,
                    admin_session.c.entitlement_reference,
                    admin_session.c.entitlement_revision,
                    admin_session.c.expires_at,
                    admin_session.c.revoked_at,
                    admin_session.c.idle_timeout_seconds,
                    admin_session.c.last_seen_at,
                )
                .where(
                    admin_session.c.workspace_id == intent.workspace_id,
                    admin_session.c.id == cutover.session_id,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        at = self.runtime.clock()
        if (
            session is None
            or session["revoked_at"] is not None
            or at >= session["expires_at"]
            or at >= session["last_seen_at"] + timedelta(seconds=session["idle_timeout_seconds"])
        ):
            raise SessionFailure(401, "AUTHENTICATION_REQUIRED")
        if (
            ActorIdentity(issuer=session["issuer"], subject=session["subject"]).key
            != frozen.actor.key
        ):
            raise SessionFailure(403, "ADMINISTRATOR_REQUIRED")
        grant = connection.scalar(
            select(administrator.c.id).where(
                administrator.c.workspace_id == intent.workspace_id,
                administrator.c.issuer == session["issuer"],
                administrator.c.subject == session["subject"],
                administrator.c.status == "active",
                administrator.c.authorization_revision == session["entitlement_revision"],
            )
        )
        if grant is None or str(grant) != session["entitlement_reference"]:
            raise SessionFailure(403, "ADMINISTRATOR_REQUIRED")
        prior = scheduled_rotation(connection, intent.workspace_id, cutover.rotation_id, lock=True)
        if (
            prior.intent.old != intent.old
            or prior.intent.subject != intent.subject
            or prior.intent.connection_revision != intent.connection_revision
            or prior.intent.connection_id != intent.connection_id
            or prior.intent.policy_hash != intent.policy_hash
        ):
            raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
        proof, _ = self.runtime.source(intent.subject, connection=connection)
        return prior.intent, proof

    # Failed verification releases this request without touching the existing identity or schedule.
    def finish(self, connection, row, *, succeeded):
        at = self.runtime.clock()
        connection.execute(
            update(operation)
            .where(
                operation.c.workspace_id == row["workspace_id"],
                operation.c.id == row["id"],
            )
            .values(
                state="succeeded" if succeeded else "failed",
                effect_knowledge="known" if succeeded else "none",
                stage="Automation account replaced"
                if succeeded
                else "Replacement could not be verified",
                completed_at=at,
                updated_at=at,
                revision=operation.c.revision + 1,
            )
        )

    # Return False only for another signing operation, which the ordinary worker still owns.
    def run(self, identifier):
        with self.signing.engine.begin() as connection:
            values = self.signing.locked(connection, identifier)
            if values is None or values[1].intent.phase != "replacement":
                return False
        if values[0]["state"] != "queued":
            return True
        try:
            row, frozen, _, _ = values
            deadline = self.runtime.clock() + timedelta(seconds=30)
            intent = frozen.intent

            # Every provider read checks the frozen context without keeping locks over cloud I/O.
            def guard():
                with self.signing.engine.begin() as connection:
                    current = self.signing.locked(connection, identifier)
                    if current is None or current[1] != frozen:
                        raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
                    result = self.authority(connection, current)
                    if self.runtime.clock() >= deadline:
                        raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
                    return result

            _, genesis = guard()
            proof = verify_automation_replacement(
                self.runtime,
                genesis,
                intent.old,
                intent.replacement.user_ocid,
                guard,
            )
            with self.signing.engine.begin() as connection:
                current = self.signing.locked(connection, identifier)
                if current is None or current[1] != frozen:
                    raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
                prior, _ = self.authority(connection, current)
                cancel_delivery(
                    connection, intent.replacement.rotation_id, self.signing.enqueuer.queue
                )
                if self.runtime.clock() >= deadline:
                    raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
                publish_replacement(
                    connection,
                    identifier,
                    current[3],
                    frozen,
                    prior,
                    proof,
                    self.runtime.clock(),
                    self.signing.enqueuer,
                )
                self.finish(connection, row, succeeded=True)
        except Exception:
            with self.signing.engine.begin() as connection:
                current = self.signing.locked(connection, identifier)
                if (
                    current is not None
                    and current[0]["state"] == "queued"
                    and current[1] == values[1]
                ):
                    self.finish(connection, current[0], succeeded=False)
        return True
