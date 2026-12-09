"""Persist each recovery replacement send and receipt in the existing operation step journal."""

import json
from typing import Literal
from uuid import uuid4

from pydantic import TypeAdapter
from sqlalchemy import select, update

from otm.operations.contracts import canonical_hash
from otm.providers.oci_write_transport import OciWriteThrottled, observe_write_rejection
from otm.providers.onboarding_access_oci import ChildAccessReceipt
from otm.providers.onboarding_console_oci import KEYS, ChildConsoleApplied, ChildConsoleObject, Guid
from otm.providers.onboarding_identity_oci import ChildUserBinding
from otm.providers.onboarding_password_oci import (
    ChildRecoveryPasswordInstalled,
    ChildRecoveryPasswordProof,
)
from otm.providers.read_backoff_oci import DispatchReadGate
from otm.providers.recovery_console_names_oci import NAMED_KEYS
from otm.providers.recovery_perimeter_oci import RETIREMENT_KEYS
from otm.secrets.vault_writer_oci import SecretReference
from otm.storage.tables import audit_event, operation, operation_step

TYPES = {
    "stage": SecretReference,
    "promote": SecretReference,
    "retire": Guid,
    "create": ChildUserBinding,
    "grant_group": ChildAccessReceipt,
    "grant_role": ChildAccessReceipt,
    "install": ChildRecoveryPasswordInstalled,
    "authenticate": ChildRecoveryPasswordProof,
    "console_policy": ChildConsoleApplied,
    **{"console_" + key: ChildConsoleObject for key in (*KEYS, "group_ownership")},
    **{"retired_" + key: Guid for key in (*RETIREMENT_KEYS, "group_member")},
    **{"named_" + key: ChildConsoleObject for key in NAMED_KEYS},
    **{
        prefix + key: receipt
        for prefix, receipt in (
            ("cleanup_ref_", ChildConsoleObject | Literal["not_needed"]),
            ("cleanup_link_", Guid),
            ("retired_temp_", Guid),
        )
        for key in ("allow_conditions", "deny_conditions")
    },
}
ACTOR = "otm-worker:recovery-replacement"
VERSION = "oci-recovery-replacement-step-1"


# An already fenced attempt with no usable acknowledgement requires exact read-only resolution.
class ReplacementReceiptRequired(RuntimeError):
    pass


# Only reference claims and typed nonsecret receipts cross the transaction boundary.
class RecoveryReplacementSteps:
    # The caller supplies the exact operation/child/administrator lock and authorization check.
    def __init__(self, engine, workspace, identifier, lock, clock):
        self.engine, self.workspace, self.identifier = engine, workspace, identifier
        self.lock, self.clock = lock, clock

    # Select only a step under the current frozen operation intent, while its authority is locked.
    def _current(self, connection, name):
        active = self.lock(connection)
        if active["id"] != self.identifier or active["workspace_id"] != self.workspace:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_OPERATION_CHANGED")
        key = "oci:recovery_replace:" + name
        conditions = (
            operation_step.c.workspace_id == self.workspace,
            operation_step.c.operation_id == self.identifier,
            operation_step.c.intent_revision == active["current_intent_revision"],
            operation_step.c.step_key == key,
        )
        row = connection.execute(select(operation_step).where(*conditions)).mappings().one_or_none()
        if row is not None and (
            row["intent_event_id"] != active["current_intent_event_id"]
            or row["command_kind"] != "oci_onboarding"
            or row["contract_version"] != VERSION
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_STEP_CHANGED")
        return active, key, conditions, row

    # Allocate a durable claim without marking it as sent. Concurrent deliveries share the claim.
    def _claim(self, name):
        with self.engine.begin() as connection:
            active, key, _, row = self._current(connection, name)
            if row is not None:
                return (
                    row["current_attempt_id"],
                    row["effect_knowledge"],
                    row["state"],
                    self._receipt(connection, row, name),
                )
            attempt = uuid4()
            connection.execute(
                operation_step.insert().values(
                    workspace_id=self.workspace,
                    operation_id=self.identifier,
                    intent_revision=active["current_intent_revision"],
                    step_key=key,
                    intent_event_id=active["current_intent_event_id"],
                    command_kind="oci_onboarding",
                    contract_version=VERSION,
                    inputs={},
                    state="running",
                    execution_generation=1,
                    attempt_number=1,
                    current_attempt_id=attempt,
                    effect_knowledge="none",
                )
            )
            return attempt, "none", "running", None

    # No provider mutation can escape without making the single irreversible send transition.
    def _send(self, name, attempt, *, transport=None):
        with self.engine.begin() as connection:
            active, _, conditions, row = self._current(connection, name)
            if (
                row is None
                or row["current_attempt_id"] != attempt
                or row["state"] != "running"
                or row["effect_knowledge"] != "none"
            ):
                raise ValueError("OCI_RECOVERY_REPLACEMENT_SEND_ALREADY_CLAIMED")
            if transport is not None:
                transport.expected = row["inputs"].get("write_retry_fingerprint")
            connection.execute(
                update(operation_step).where(*conditions).values(effect_knowledge="unknown")
            )
            connection.execute(
                update(operation)
                .where(operation.c.id == self.identifier)
                .values(
                    effect_knowledge="unknown",
                    revision=active["revision"] + 1,
                    updated_at=self.clock(),
                )
            )
        return True

    # Provider preflight reads retain authority without marking the attempt as sent.
    def _read_guard(self):
        with self.engine.begin() as connection:
            self.lock(connection)

    # An ACK can only belong to the currently fenced attempt and exact contract for its phase.
    def _publish(self, name, attempt, value, *, verified, observed=False):
        adapter = TypeAdapter(TYPES[name])
        receipt = adapter.dump_python(adapter.validate_python(value, strict=True), mode="json")
        with self.engine.begin() as connection:
            active, _, conditions, row = self._current(connection, name)
            if (
                row is None
                or row["current_attempt_id"] != attempt
                or row["effect_knowledge"] not in ({"none"} if observed else {"unknown", "known"})
                or (observed and not verified)
            ):
                raise ValueError("OCI_RECOVERY_REPLACEMENT_STEP_CHANGED")
            retained = self._receipt(connection, row, name)
            if row["state"] == "verified" or (not verified and retained is not None):
                if adapter.dump_python(retained, mode="json") != receipt:
                    raise ValueError("OCI_RECOVERY_REPLACEMENT_RECEIPT_CHANGED")
                return retained
            at, event_id = self.clock(), uuid4()
            data = {
                "name": name,
                "attempt_id": str(attempt),
                "receipt": receipt,
                "verified": verified,
            }
            connection.execute(
                audit_event.insert().values(
                    id=event_id,
                    workspace_id=self.workspace,
                    operation_id=self.identifier,
                    actor=ACTOR,
                    actor_subject=ACTOR,
                    actor_snapshot={"kind": "worker", "subject": "recovery-replacement"},
                    kind="onboarding_outcome",
                    at=at,
                    contract_version=VERSION,
                    data=data,
                    data_hash=canonical_hash(data),
                )
            )
            connection.execute(
                update(operation_step)
                .where(*conditions)
                .values(
                    state="verified" if verified else "running",
                    effect_knowledge="known" if verified else "unknown",
                    last_outcome=data,
                    verified_at=at if verified else None,
                    evidence_event_id=event_id,
                )
            )
            if verified:
                connection.execute(
                    update(operation)
                    .where(operation.c.id == self.identifier)
                    .values(
                        effect_knowledge="known", revision=active["revision"] + 1, updated_at=at
                    )
                )
        return value

    # Authenticate each retained receipt independently from the mutable operation projection.
    def _receipt(self, connection, row, name):
        if row["evidence_event_id"] is None:
            return None
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == self.identifier,
                    audit_event.c.id == row["evidence_event_id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == VERSION,
                    audit_event.c.actor_subject == ACTOR,
                )
            )
            .mappings()
            .one()
        )
        data = event["data"]
        if (
            canonical_hash(data) != event["data_hash"]
            or data != row["last_outcome"]
            or data["attempt_id"] != str(row["current_attempt_id"])
            or data["name"] != name
            or data["verified"] is not (row["state"] == "verified")
            or event["actor_snapshot"] != {"kind": "worker", "subject": "recovery-replacement"}
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_RECEIPT_CHANGED")
        return TypeAdapter(TYPES[name]).validate_json(json.dumps(data["receipt"]))

    # Redelivery resumes readback only after possible egress; successful checks remain cached.
    def run(self, name, mutate, verify, *, reconcile=False, observe=None):
        if name not in TYPES:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_STEP_CHANGED")
        attempt, effect, state, receipt = self._claim(name)
        if state == "verified":
            return receipt
        if effect == "none":
            # A complete independent observation can finish a phase without claiming a write.
            if observe is not None:
                present = observe()
                if present is not None:
                    return self._publish(name, attempt, present, verified=True, observed=True)
            try:
                with observe_write_rejection(name) as transport:
                    # Arm classification only after the current durable send boundary commits.
                    def send():
                        transport.armed = self._send(name, attempt, transport=transport)
                        return transport.armed

                    mutate(
                        DispatchReadGate(send, self._read_guard),
                        lambda value: self._publish(name, attempt, value, verified=False),
                    )
            except OciWriteThrottled:
                raise
            except Exception:
                recovered_attempt, recovered_effect, _, recovered = self._claim(name)
                if (
                    recovered_attempt != attempt
                    or recovered_effect == "none"
                    or (recovered is None and not reconcile)
                ):
                    raise
            check_attempt, effect, _, receipt = self._claim(name)
            if check_attempt != attempt or effect == "none":
                raise ReplacementReceiptRequired("OCI_RECOVERY_REPLACEMENT_SEND_UNVERIFIED")
        if receipt is None and not reconcile:
            raise ReplacementReceiptRequired("OCI_RECOVERY_REPLACEMENT_RECEIPT_REQUIRED")
        return self._publish(name, attempt, verify(receipt), verified=True)
