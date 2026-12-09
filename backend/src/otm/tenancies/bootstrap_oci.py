"""Durable Vault bootstrap preparation; a successful write never needs a second mutation."""

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from uuid import uuid4, uuid5

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import select, update

from otm.operations.contracts import canonical_hash
from otm.providers.bootstrap_keys_local import PublicBootstrapKey
from otm.providers.oci_write_transport import write_retry_authority
from otm.providers.read_backoff_oci import read_failure_details, retry_read
from otm.secrets.vault_writer_oci import SecretBinding
from otm.storage.tables import audit_event, operation, operation_step
from otm.tenancies.bootstrap_oci_contracts import BootstrapPreparation, BootstrapPreparationEvidence

STEP = "oci:prepare_bootstrap"
# Custody reconciliation may outlast a one-minute throttle window: at most eight read attempts
# with equal-jitter waits capped at 127 seconds total. Uncertain writes are never repeated.
VAULT_READ_DELAYS = (1, 2, 4, 8, 16, 32, 64)


# Private material stays outside persisted contracts and is redacted from its representation.
@dataclass(frozen=True, repr=False)
class BootstrapMaterial:
    private_pem: SecretStr
    public_pem: str | None


# Generate only local cryptographic bytes; external custody always follows a committed dispatch.
def generate_bootstrap_material():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return BootstrapMaterial(
        SecretStr(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode("ascii")
        ),
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii"),
    )


# Generate 36 characters of recovery material, within the qualified 40-character policy limit.
# No public counterpart, API key or local password file is created.
def generate_recovery_material():
    return BootstrapMaterial(SecretStr(secrets.token_urlsafe(24) + "Aa9!"), None)


# A failed read or stale authority is never evidence that another secret should be created.
class BootstrapPreparationBlocked(RuntimeError):
    pass


# Reuse the OCI operation authority kernel and existing step table; do not add another journal.
class OciBootstrapPreparation:
    # The host injects the same operation scope, exact configured writer and local key generator.
    def __init__(self, authority, writer, *, key_factory=None, purpose="bootstrap-key"):
        if purpose not in {"bootstrap-key", "automation-key", "recovery-password"}:
            raise ValueError("OCI_CREDENTIAL_PURPOSE_REQUIRED")
        self.purpose = purpose
        self.prefix = {
            "bootstrap-key": "bootstrap",
            "automation-key": "automation",
            "recovery-password": "recovery",
        }[purpose]
        self.step_key = "oci:prepare_" + (
            "bootstrap" if purpose == "bootstrap-key" else self.prefix
        )
        key_factory = key_factory or (
            generate_recovery_material
            if purpose == "recovery-password"
            else generate_bootstrap_material
        )
        self.stage = (
            "Prepare OCI bootstrap credential"
            if purpose == "bootstrap-key"
            else "Prepare OCI permanent credential"
        )
        self.authority, self.writer, self.key_factory = authority, writer, key_factory
        self.engine, self.workspace = authority.engine, authority.workspace

    # Setup custody requires its verified automation role/key predecessor and current approval.
    # Bootstrap completes setup before permanent authentication is required by finalization.
    def _authorize(self, connection, row, *, writing=True):
        if self.purpose in {"automation-key", "recovery-password"}:
            from otm.tenancies.setup_oci import OciChildSetupSteps

            return OciChildSetupSteps(self.authority).credential_authorize(
                connection, row, purpose=self.purpose, writing=writing
            )
        return self.authority._intent(connection, row, writing=writing)

    # Search all revisions so responsibility changes cannot claim or write replacement custody.
    def _step(self, connection, identifier, *, lock=True):
        statement = select(operation_step).where(
            operation_step.c.workspace_id == self.workspace,
            operation_step.c.operation_id == identifier,
            operation_step.c.step_key == self.step_key,
        )
        if lock:
            statement = statement.with_for_update()
        return connection.execute(statement).mappings().one_or_none()

    # Authenticate both the retained inputs and the immutable linked evidence before any SDK read.
    def _evidence(self, connection, step):
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == step["operation_id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-bootstrap-1",
                )
            )
            .mappings()
            .one()
        )
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["data"] != step["last_outcome"]
            or event["actor_subject"] != "otm-worker:oci-onboarding"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
        ):
            raise BootstrapPreparationBlocked("BOOTSTRAP_EVIDENCE_CHANGED")
        result = BootstrapPreparationEvidence.model_validate_json(json.dumps(event["data"]))
        if (
            result.attempt_id != step["current_attempt_id"]
            or result.preparation.operation_id != step["operation_id"]
            or result.preparation.binding.workspace_id != self.workspace
            or result.preparation.scope != self.writer.scope
            or result.preparation.binding.purpose != self.purpose
            or result.preparation.model_dump(mode="json") != step["inputs"]
            or step["command_kind"] != "oci_onboarding"
            or step["contract_version"] != "oci-bootstrap-1"
        ):
            raise BootstrapPreparationBlocked("BOOTSTRAP_EVIDENCE_CHANGED")
        return result

    # Verify key derivation or a bounded 32–256-character password with no public counterpart before
    # freezing nonsecret metadata and committing dispatch.
    def _preparation(self, identifier, material, *, material_created_at=None):
        public = None
        if self.purpose == "recovery-password":
            value = material.private_pem.get_secret_value()
            if (
                material.public_pem is not None
                or not 32 <= len(value) <= 256
                or any(c in value for c in "\0\r\n")
            ):
                raise BootstrapPreparationBlocked("RECOVERY_PASSWORD_REQUIRED")
        else:
            key = serialization.load_pem_private_key(
                material.private_pem.get_secret_value().encode(), password=None
            )
            if not isinstance(key, rsa.RSAPrivateKey) or not 2048 <= key.key_size <= 4096:
                raise BootstrapPreparationBlocked("BOOTSTRAP_RSA_KEY_REQUIRED")
            public = (
                key.public_key()
                .public_bytes(
                    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
                )
                .decode("ascii")
            )
            if not hmac.compare_digest(public, material.public_pem):
                raise BootstrapPreparationBlocked("BOOTSTRAP_KEY_PAIR_CHANGED")
        return BootstrapPreparation(
            operation_id=identifier,
            material_created_at=material_created_at,
            scope=self.writer.scope,
            binding=SecretBinding(
                workspace_id=self.workspace,
                credential_id=uuid5(identifier, self.prefix + "-credential"),
                purpose=self.purpose,
            ),
            request_key=uuid5(identifier, self.prefix + "-secret"),
            public_key=PublicBootstrapKey(
                workspace=self.workspace, operation_id=identifier, public_pem=public
            )
            if public is not None
            else None,
            material_digest=hashlib.sha256(
                material.private_pem.get_secret_value().encode()
            ).hexdigest(),
        )

    # The one write claim commits before SDK egress and cannot be replaced by a concurrent caller.
    def claim(self, identifier, material, *, material_created_at=None):
        prepared = self._preparation(identifier, material, material_created_at=material_created_at)
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            intent = self._authorize(connection, row)
            if row["state"] not in {"queued", "running", "waiting", "needs_attention"}:
                raise BootstrapPreparationBlocked("BOOTSTRAP_OPERATION_NOT_ACTIVE")
            if self._step(connection, identifier) is not None:
                return None
            if row["state"] != "queued" or row["effect_knowledge"] == "unknown":
                raise BootstrapPreparationBlocked("OCI_CREDENTIAL_PHASE_NOT_READY")
            child = (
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
            if self.purpose == "bootstrap-key" and child is not None:
                raise BootstrapPreparationBlocked("BOOTSTRAP_PHASE_ALREADY_PASSED")
            # Derive the display name only from the authorized original SDK request. Existing
            # steps return above and retain their original binding/name, even after a code update.
            binding = SecretBinding(
                **prepared.binding.model_dump(),
                tenancy_name=intent.oci_creation_request.name,
                name_version=2 if self.purpose == "bootstrap-key" else None,
            )
            prepared = prepared.model_copy(update={"binding": binding})
            event = BootstrapPreparationEvidence(
                safe_code="OCI_BOOTSTRAP_DISPATCHED",
                attempt_id=uuid4(),
                preparation=prepared,
                operation_revision=row["revision"] + 1,
            )
            event_id = self.authority._audit(connection, row, event)
            connection.execute(
                operation_step.insert().values(
                    workspace_id=self.workspace,
                    operation_id=identifier,
                    intent_revision=row["current_intent_revision"],
                    step_key=self.step_key,
                    intent_event_id=row["current_intent_event_id"],
                    command_kind="oci_onboarding",
                    contract_version="oci-bootstrap-1",
                    inputs=prepared.model_dump(mode="json"),
                    state="running",
                    execution_generation=1,
                    attempt_number=1,
                    current_attempt_id=event.attempt_id,
                    effect_knowledge="unknown",
                    last_outcome=event.model_dump(mode="json"),
                    evidence_event_id=event_id,
                )
            )
            connection.execute(
                update(operation)
                .where(operation.c.workspace_id == self.workspace, operation.c.id == identifier)
                .values(
                    state="running",
                    stage=self.stage,
                    effect_knowledge="unknown",
                    revision=event.operation_revision,
                    updated_at=self.authority.clock(),
                )
            )
            return event

    # Repeat authority immediately before the only mutation; old requests never bypass revocation.
    def before_send(self, expected):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, expected.preparation.operation_id)
            self._authorize(connection, row)
            step = self._step(connection, expected.preparation.operation_id)
            if (
                row["state"] not in {"queued", "running", "waiting", "needs_attention"}
                or row["revision"] != expected.operation_revision
                or step is None
                or self._evidence(connection, step) != expected
                or step["state"] != "running"
                or step["intent_event_id"] != row["current_intent_event_id"]
                or step["intent_revision"] != row["current_intent_revision"]
            ):
                raise BootstrapPreparationBlocked("BOOTSTRAP_ATTEMPT_CHANGED")

    # Shared display stages cannot let an older purpose clear a newer or unrelated unknown effect.
    def _projection_clear(self, connection, identifier):
        steps = (
            connection.execute(
                select(operation_step.c.step_key, operation_step.c.effect_knowledge).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                )
            )
            .mappings()
            .all()
        )
        return not any(
            item["step_key"] != self.step_key
            and item["effect_knowledge"] == "unknown"
            or self.purpose == "automation-key"
            and item["step_key"] == "oci:prepare_recovery"
            for item in steps
        )

    # Retain late outcomes on their original step; only the exact live revision can advance.
    def publish(
        self, expected, reference, *, not_sent=False, projection_revision=None, diagnostic=None
    ):
        if not_sent and reference is not None:
            raise BootstrapPreparationBlocked("BOOTSTRAP_REFERENCE_CHANGED")
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, expected.preparation.operation_id)
            step = self._step(connection, expected.preparation.operation_id)
            if step is None:
                raise BootstrapPreparationBlocked("BOOTSTRAP_ATTEMPT_CHANGED")
            previous = self._evidence(connection, step)
            # A diagnostic from a superseded reader cannot downgrade another worker's receipt.
            if diagnostic is not None and (
                previous != expected or row["revision"] != projection_revision
            ):
                raise BootstrapPreparationBlocked("BOOTSTRAP_ATTEMPT_CHANGED")
            if (
                previous.attempt_id != expected.attempt_id
                or previous.preparation != expected.preparation
                or previous.operation_revision != expected.operation_revision
            ):
                raise BootstrapPreparationBlocked("BOOTSTRAP_ATTEMPT_CHANGED")
            if previous.safe_code == "OCI_BOOTSTRAP_VERIFIED":
                if reference != previous.reference:
                    raise BootstrapPreparationBlocked("BOOTSTRAP_REFERENCE_CHANGED")
                if projection_revision is None:
                    return previous
            if previous.safe_code == "OCI_BOOTSTRAP_NOT_SENT":
                return previous
            if not_sent and previous.safe_code != "OCI_BOOTSTRAP_DISPATCHED":
                raise BootstrapPreparationBlocked("BOOTSTRAP_ATTEMPT_CHANGED")
            outcome = BootstrapPreparationEvidence(
                safe_code="OCI_BOOTSTRAP_VERIFIED"
                if reference
                else "OCI_BOOTSTRAP_NOT_SENT"
                if not_sent
                else "OCI_BOOTSTRAP_READBACK_PENDING",
                attempt_id=expected.attempt_id,
                operation_revision=expected.operation_revision,
                preparation=expected.preparation,
                reference=reference,
                **(diagnostic or {}),
            )
            event_id = self.authority._audit(connection, row, outcome)
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == expected.preparation.operation_id,
                    operation_step.c.step_key == self.step_key,
                    operation_step.c.intent_revision == step["intent_revision"],
                    operation_step.c.current_attempt_id == expected.attempt_id,
                )
                .values(
                    state="verified" if reference else "needs_attention" if not_sent else "running",
                    effect_knowledge="known" if reference else "none" if not_sent else "unknown",
                    last_outcome=outcome.model_dump(mode="json"),
                    evidence_event_id=event_id,
                    verified_at=self.authority.clock() if reference else None,
                )
            )
            # Non-propagating custody failures cannot heal by polling. Retain the unknown
            # write and exact credential claim, but stop native requeueing at this revision.
            if (
                self.purpose == "bootstrap-key"
                and diagnostic is not None
                and diagnostic.get("read_failure") in {"binding_mismatch", "verification_failed"}
                and row["revision"] == projection_revision
                and row["state"] == "running"
                and row["stage"] == self.stage
                and row["current_intent_event_id"] == step["intent_event_id"]
                and row["current_intent_revision"] == step["intent_revision"]
            ):
                connection.execute(
                    update(operation)
                    .where(operation.c.id == row["id"], operation.c.workspace_id == self.workspace)
                    .values(
                        state="needs_attention",
                        stage="OCI bootstrap custody reconciliation needs attention",
                        wait_reason="oci_bootstrap",
                        revision=row["revision"] + 1,
                        updated_at=self.authority.clock(),
                    )
                )
                return outcome
            if (
                (reference is not None or not_sent)
                and row["revision"]
                == (
                    expected.operation_revision
                    if projection_revision is None
                    else projection_revision
                )
                and row["state"] in {"running", "needs_attention"}
                and row["stage"] == self.stage
                and row["current_intent_event_id"] == step["intent_event_id"]
                and row["current_intent_revision"] == step["intent_revision"]
                and self._projection_clear(connection, expected.preparation.operation_id)
            ):
                connection.execute(
                    update(operation)
                    .where(
                        operation.c.workspace_id == self.workspace,
                        operation.c.id == expected.preparation.operation_id,
                    )
                    .values(
                        state="queued" if reference else "needs_attention",
                        stage=(
                            self.stage
                            if self.purpose != "bootstrap-key"
                            else "OCI credential custody verified"
                        )
                        if reference
                        else "OCI bootstrap preflight blocked",
                        effect_knowledge="known" if reference else "none",
                        revision=row["revision"] + 1,
                        updated_at=self.authority.clock(),
                    )
                )
            return outcome

    # Observe a previous attempt only; 429 or eventual consistency leaves the durable claim pending.
    def reconcile(self, identifier):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            self._authorize(connection, row, writing=False)
            step = self._step(connection, identifier)
            if step is None:
                return None
            expected = self._evidence(connection, step)
            # A worker hold changes the parent revision after the create. Only this fresh read
            # snapshot may advance that same phase; a later cancel/review change stays untouched.
            projection_revision = row["revision"]
        if expected.safe_code == "OCI_BOOTSTRAP_NOT_SENT":
            return expected
        if expected.safe_code == "OCI_BOOTSTRAP_VERIFIED" and not (
            row["state"] in {"running", "needs_attention"}
            and row["stage"] == self.stage
            and row["effect_knowledge"] == "unknown"
        ):
            return expected

        context_current = False

        # Reconciliation never regenerates material or calls create. Revalidate the exact
        # pending receipt and authority before every delayed metadata/version/content-digest read.
        def check_current():
            nonlocal context_current
            context_current = False
            with self.engine.begin() as connection:
                current = self.authority._locked(connection, identifier)
                self._authorize(connection, current, writing=False)
                current_step = self._step(connection, identifier)
                if (
                    current["revision"] != projection_revision
                    or current["state"] in {"cancelled", "failed", "succeeded"}
                    or current_step is None
                    or self._evidence(connection, current_step) != expected
                ):
                    raise BootstrapPreparationBlocked("BOOTSTRAP_ATTEMPT_CHANGED")
                context_current = True

        # The lookup is read-only and must match both the original request token and digest.
        def find_current():
            prepared = expected.preparation
            reference = self.writer.find(
                prepared.binding, prepared.request_key, prepared.material_digest
            )
            if reference is None:
                raise ValueError("VAULT_SECRET_NOT_VISIBLE")
            return reference

        try:
            reference = retry_read(find_current, guard=check_current, delays=VAULT_READ_DELAYS)
        except BootstrapPreparationBlocked:
            # Supersession is a no-op for the outer worker, not a failure of its current phase.
            raise
        except Exception as failure:
            if context_current and expected.reference is None:
                self.publish(
                    expected,
                    None,
                    projection_revision=projection_revision,
                    diagnostic=read_failure_details(failure),
                )
            return None
        return self.publish(expected, reference, projection_revision=projection_revision)

    # Caller retries dispatch the same operation; only committed first claims can send a create.
    def run(self, identifier):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            self._authorize(connection, row, writing=False)
            existing = self._step(connection, identifier)
        if existing is not None:
            return self.reconcile(identifier)
        material_created_at = self.authority.clock()
        material = self.key_factory()
        expected = self.claim(identifier, material, material_created_at=material_created_at)
        if expected is None:
            return self.reconcile(identifier)
        try:
            self.before_send(expected)
        except Exception:
            return self.publish(expected, None, not_sent=True)
        try:
            with write_retry_authority(lambda: self.before_send(expected)):
                reference = self.writer.create(
                    expected.preparation.binding,
                    material.private_pem,
                    expected.preparation.request_key,
                )
        except Exception:
            # A lost response or delayed readback can only settle through the original
            # request-named version and retained digest. Never repeat the create request.
            self.publish(expected, None)
            return self.reconcile(identifier)
        return self.publish(expected, reference)

    # Authorized callers read authenticated public evidence without key creation or Vault reads.
    def public(self, workspace, identifier):
        from otm.storage.read_snapshot import read_snapshot

        if workspace != self.workspace:
            raise BootstrapPreparationBlocked("BOOTSTRAP_WORKSPACE_CHANGED")
        with read_snapshot(self.engine) as connection:
            row = (
                connection.execute(
                    select(operation).where(
                        operation.c.workspace_id == workspace, operation.c.id == identifier
                    )
                )
                .mappings()
                .one()
            )
            self._authorize(connection, row, writing=False)
            step = self._step(connection, identifier, lock=False)
            if step is None:
                return None
            evidence = self._evidence(connection, step)
            if evidence.safe_code != "OCI_BOOTSTRAP_VERIFIED":
                return None
            return (
                evidence.preparation.public_key.public_pem
                if evidence.preparation.public_key
                else None
            )
