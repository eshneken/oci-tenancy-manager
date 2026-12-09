"""Resume exact OCI recovery-password rotation reads without repeating credential writes."""

import json
from datetime import timedelta
from math import ceil

from sqlalchemy import select, update

from otm.operations.contracts import canonical_hash
from otm.providers.password_generation import generate_recovery_password
from otm.providers.read_backoff_oci import (
    OBJECT_PENDING,
    SigningPropagationPending,
    read_failure_details,
    signing_propagation_failure,
    uniform,
)
from otm.providers.recovery_password import PasswordVersion
from otm.storage.tables import operation, operation_step, recovery_version
from otm.tenancies.recovery_password_records import version_of

READBACK_DELAYS = (2, 4, 8, 16, 32, 64)
PREFLIGHT_DELAY_CAP = 300
CLEANUP_PHASES = {"promoted", "cleanup_sent"}


# The original rotation operation and native lock own every continued read and one-send claim.
class OciRecoveryRotation:
    # Use the existing worker's exact identity, custody and durable rotation authority.
    def __init__(self, worker, passwords):
        self.worker, self.passwords = worker, passwords
        self.vault = passwords.vault

    # Step data contains only exact references, machine context, and readback progress.
    def step(self, connection, identifier):
        return (
            connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.workspace_id == self.worker.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.command_kind == "recovery_password",
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )

    # Every checkpoint uses the same operation, child and attempt locks as the password PUT.
    def active(self, connection, identifier, attempt):
        values = self.worker.locked(connection, identifier)
        if values is None or values[0]["state"] != "running":
            raise ValueError("OCI_RECOVERY_ROTATION_CHANGED")
        row, frozen, child, head = values
        if (
            frozen.intent.phase != "rotation"
            or child["operation_id"] != identifier
            or not self.worker.current(connection, row, frozen.intent, child, head)
            or not self.worker.same_context(connection, row, frozen.intent, attempt)
        ):
            raise ValueError("OCI_RECOVERY_ROTATION_CHANGED")
        return values

    # Record a mutation claim only after all conditional provider preflight reads have passed.
    def checkpoint(self, identifier, attempt, previous, phase):
        with self.worker.engine.begin() as connection:
            self.active(connection, identifier, attempt)
            step = self.step(connection, identifier)
            if step["inputs"].get("oci_rotation_phase") != previous:
                raise ValueError("OCI_RECOVERY_ROTATION_CHANGED")
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.operation_id == identifier,
                    operation_step.c.current_attempt_id == attempt,
                )
                .values(
                    inputs={**step["inputs"], "oci_rotation_phase": phase, "oci_readback_count": 0},
                    effect_knowledge="unknown",
                )
            )

    # A pre-send read failure can keep waiting at a slower cadence. After a mutation fence,
    # retain the original bounded reconciliation budget and never retry the write.
    def defer(self, identifier, attempt, error):
        with self.worker.engine.begin() as connection:
            row, _, _, head = self.active(connection, identifier, attempt)
            step = self.step(connection, identifier)
            inputs = step["inputs"]
            count = inputs.get("oci_readback_count", 0)
            unsent = (
                "oci_rotation_phase" not in inputs
                and step["effect_knowledge"] == "none"
                and head["staged_version_id"] is None
            )
            if count >= len(READBACK_DELAYS) and not unsent:
                return False
            cap = READBACK_DELAYS[count] if count < len(READBACK_DELAYS) else PREFLIGHT_DELAY_CAP
            delay = ceil(uniform(cap / 2, cap))
            at = self.worker.clock()
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.operation_id == identifier,
                    operation_step.c.current_attempt_id == attempt,
                )
                .values(
                    inputs={
                        **inputs,
                        "oci_readback_count": min(count + 1, len(READBACK_DELAYS)),
                        "oci_readback_at": (at + timedelta(seconds=delay)).isoformat(),
                        "oci_readback_failure": {"read_failure": OBJECT_PENDING}
                        if isinstance(error, SigningPropagationPending)
                        else read_failure_details(error),
                    }
                )
            )
            connection.execute(
                update(operation)
                .where(operation.c.id == identifier)
                .values(
                    state="waiting",
                    wait_reason="recovery_rotation_readback",
                    effect_knowledge="none" if unsent else "unknown",
                    updated_at=at,
                    revision=row["revision"] + 1,
                )
            )
            self.worker.enqueuer.enqueue(
                connection, identifier, delay_seconds=delay, deduplicate=True
            )
            return True

    # The previously replaced version comes from the exact successful predecessor rotation.
    def retired(self, connection, head, previous):
        if head["generation"] == 1:
            return None
        prior = self.worker.locked(connection, previous.operation_id)
        if prior is None:
            if previous.location.target.binding_generation == 1:
                raise ValueError("OCI_RECOVERY_PREDECESSOR_CHANGED")
            from otm.tenancies.recovery_replacement_records import read_recovery_replacement

            replacement = read_recovery_replacement(connection, previous.location.target)
            if (
                replacement.next != previous
                or replacement.prior_generation + 1 != head["generation"]
            ):
                raise ValueError("OCI_RECOVERY_PREDECESSOR_CHANGED")
            if replacement.prior.version == previous.version:
                return self.retired_before_repair(connection, head, previous)
            # Vault identity is stable; use the active binding only for locator authorization.
            return replacement.prior.model_copy(update={"location": previous.location})
        row, frozen, _, _ = prior
        intent = frozen.intent
        expected_generation = intent.generation + 1
        exact_location = intent.location == previous.location
        if not exact_location and previous.location.target.binding_generation > 1:
            from otm.tenancies.recovery_replacement_records import read_recovery_replacement

            replacement = read_recovery_replacement(connection, previous.location.target)
            exact_location = (
                replacement.plan.previous == replacement.result.current
                and replacement.next.location == previous.location
                and replacement.next.version == intent.expected_current
                and replacement.plan.registration_id == intent.onboarding_operation_id
                and replacement.prior_generation >= intent.generation
            )
            expected_generation = replacement.prior_generation + 2
        if (
            row["state"] != "succeeded"
            or intent.phase != "rotation"
            or not exact_location
            or expected_generation != head["generation"]
        ):
            raise ValueError("OCI_RECOVERY_PREDECESSOR_CHANGED")
        retired_id = connection.execute(
            select(recovery_version.c.id).where(
                recovery_version.c.workspace_id == head["workspace_id"],
                recovery_version.c.credential_id == head["id"],
                recovery_version.c.reference["version"].astext == intent.expected_current,
                recovery_version.c.reference["location"]
                == previous.location.model_dump(mode="json"),
            )
        ).scalar_one()
        return version_of(connection, head, retired_id)

    # Local generations can share a Vault version. Only the nearest earlier distinct version
    # may be deprecated by the next rotation, and Vault still verifies its exact custody/stage.
    def retired_before_repair(self, connection, head, previous):
        row = (
            connection.execute(
                select(recovery_version)
                .where(
                    recovery_version.c.workspace_id == head["workspace_id"],
                    recovery_version.c.credential_id == head["id"],
                    recovery_version.c.version_number < head["generation"],
                    recovery_version.c.reference["version"].astext != previous.version,
                )
                .order_by(recovery_version.c.version_number.desc())
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        retired = PasswordVersion.model_validate_json(json.dumps(row["reference"]))
        if (
            canonical_hash(row["reference"]) != row["reference_hash"]
            or retired.operation_id != row["created_operation_id"]
            or retired.location.credential_id != previous.location.credential_id
            or retired.location.secret_reference != previous.location.secret_reference
        ):
            raise ValueError("OCI_RECOVERY_PREDECESSOR_CHANGED")
        return retired.model_copy(update={"location": previous.location})

    # Advance one operation using scoped metadata and immutable version references only.
    def run(self, intent, attempt, context):
        identifier = context.operation_id
        candidate, phase, cleanup, material, prepared = None, None, None, None, None
        state = "unknown"

        # Each remote retry independently rechecks the governing child and worker claim.
        def guard():
            with self.worker.engine.begin() as connection:
                self.active(connection, identifier, attempt)

        try:
            with self.worker.engine.begin() as connection:
                _, _, _, head = self.active(connection, identifier, attempt)
                progress = self.step(connection, identifier)["inputs"]
                phase = progress.get("oci_rotation_phase")
                previous = version_of(connection, head, head["current_version_id"])
                if (
                    previous.version != intent.expected_current
                    or previous.location != intent.location
                ):
                    raise ValueError("OCI_RECOVERY_CURRENT_CHANGED")
                if head["staged_version_id"] is not None:
                    candidate = version_of(connection, head, head["staged_version_id"])
            previous_ref = self.passwords.reference(previous)
            if candidate is None:
                candidate = self.stage(intent, attempt, identifier, previous_ref, phase, guard)
                phase = None
            current_ref = self.passwords.reference(candidate)
            if phase is None:
                material = self.passwords.candidate(candidate, read_guard=guard)
                prepared = self.passwords.target(material, context, read_guard=guard)
                change = self.passwords.change(
                    material,
                    context,
                    claim=lambda: self.checkpoint(identifier, attempt, None, "password_sent"),
                    read_guard=guard,
                    prepared=prepared,
                )
                if change.effect != "known":
                    raise ValueError("OCI_RECOVERY_INSTALL_UNVERIFIED")
                phase = "password_sent"
            if phase == "password_sent":
                if material is None:
                    material = self.passwords.candidate(candidate, read_guard=guard)
                self.passwords.confirm_installation(material, context, guard, prepared=prepared)
                self.checkpoint(identifier, attempt, phase, "password_confirmed")
                phase = "password_confirmed"
            if phase == "password_confirmed":
                # The install receipt authenticated the exact token and candidate before promotion.
                self.vault.promote(
                    current_ref,
                    previous_ref,
                    identifier,
                    None,
                    read_guard=guard,
                    defer_visibility=True,
                    confirmed_version=True,
                    before_send=lambda: self.claim_promotion(intent, identifier, attempt),
                )
                # The writer returns normally only when this exact version is already CURRENT.
                self.checkpoint(identifier, attempt, phase, "promoted")
                phase = "promoted"
            if phase == "promotion_sent":
                observed = self.vault.reference(
                    current_ref.binding, current_ref.secret_ocid, read_guard=guard
                )
                if observed == previous_ref:
                    raise SigningPropagationPending()
                if observed != current_ref:
                    raise ValueError("OCI_RECOVERY_CURRENT_CHANGED")
                self.checkpoint(identifier, attempt, phase, "promoted")
                phase = "promoted"
            if phase not in CLEANUP_PHASES:
                raise ValueError("OCI_RECOVERY_ROTATION_CHANGED")
            cleanup = self.cleanup(
                identifier, attempt, previous, previous_ref, current_ref, phase, guard
            )
            state = "verified"
        except Exception as error:
            pending = isinstance(error, SigningPropagationPending) or signing_propagation_failure(
                error
            )
            if pending:
                try:
                    if self.defer(identifier, attempt, error):
                        return
                except ValueError:
                    # A replaced authority cannot schedule any more acquisitions.
                    pass
            if candidate is not None and phase in CLEANUP_PHASES:
                # Cleanup cannot invalidate an independently confirmed replacement.
                state, cleanup = "verified", "unverified"
        with self.worker.engine.begin() as connection:
            values = self.worker.locked(connection, identifier)
            if values is None or values[0]["state"] != "running":
                return
            if state == "verified":
                try:
                    self.active(connection, identifier, attempt)
                except ValueError:
                    state = "superseded"
            self.worker.finish(
                connection,
                values,
                state,
                candidate if state in {"verified", "superseded"} else None,
                self.worker.clock(),
                vault_cleanup_result=cleanup,
            )

    # Stage once with a conditional Vault write; continue by exact token after acceptance.
    def stage(self, intent, attempt, identifier, previous, phase, guard):
        if phase is None:
            from pydantic import SecretStr

            self.vault.stage_version(
                previous,
                SecretStr(generate_recovery_password(intent.location.target.user_name)),
                identifier,
                read_guard=guard,
                defer_visibility=True,
                before_send=lambda: self.claim_stage(intent, identifier, attempt),
            )
        elif phase != "stage_sent":
            raise ValueError("OCI_RECOVERY_ROTATION_CHANGED")
        found = self.vault.find_version(
            previous.binding, previous.secret_ocid, identifier, read_guard=guard
        )
        if found is None:
            raise SigningPropagationPending()
        if found.version_number <= previous.version_number:
            raise ValueError("OCI_RECOVERY_CANDIDATE_CHANGED")
        version = PasswordVersion(
            location=intent.location, version=str(found.version_number), operation_id=identifier
        )
        if not self.worker.stage(identifier, intent, attempt, version):
            raise ValueError("OCI_RECOVERY_ROTATION_CHANGED")
        return version

    # Claim the stage before egress and recheck the same worker authority as ordinary custody.
    def claim_stage(self, intent, identifier, attempt):
        self.checkpoint(identifier, attempt, None, "stage_sent")
        self.passwords.custody_egress(intent.location, identifier, "stage")

    # Promotion also revalidates the authenticated installation receipt at the egress boundary.
    def claim_promotion(self, intent, identifier, attempt):
        self.checkpoint(identifier, attempt, "password_confirmed", "promotion_sent")
        self.passwords.custody_egress(intent.location, identifier, "promote")

    # OCI retains PREVIOUS after promotion. Schedule its predecessor only after deprecation.
    def cleanup(self, identifier, attempt, previous, previous_ref, current_ref, phase, guard):
        with self.worker.engine.begin() as connection:
            _, _, _, head = self.active(connection, identifier, attempt)
            retired = self.retired(connection, head, previous)
        if retired is None:
            return None
        self.vault.schedule_retired_version(
            self.passwords.reference(retired),
            previous_ref,
            current_ref,
            read_guard=guard,
            before_send=(
                None
                if phase == "cleanup_sent"
                else lambda: self.checkpoint(identifier, attempt, "promoted", "cleanup_sent")
            ),
        )
        return "scheduled"
