"""Compose existing credential workers with exact OCI genesis, clients and attempt fences."""

import json
from types import SimpleNamespace
from uuid import uuid5

import oci
from sqlalchemy import select

from otm.operations.contracts import InspectionPolicy, canonical_hash
from otm.providers.automation_keys import MAXIMUM_AGE
from otm.providers.onboarding_identity_oci import configured_child_identity_writer
from otm.providers.recovery_password import PasswordVersion
from otm.providers.recovery_password_oci import OciRecoveryPasswords
from otm.providers.signing_key_rotation_oci import OciSigningKeys
from otm.storage.tables import (
    audit_event,
    operation_step,
    signing_credential,
    user_presence_connection,
)
from otm.tenancies.management_oci import read_management_genesis
from otm.tenancies.management_registration_oci import management_target
from otm.tenancies.recovery_password_worker import RecoveryPasswordWorker
from otm.tenancies.signing_key_contracts import SigningKeyEvidence
from otm.tenancies.signing_key_records import current_key
from otm.tenancies.signing_key_worker import SigningKeyWorker


# No credential fallback is composed; worker callbacks recheck exact persisted attempt identity.
class OciCredentialRuntime:
    # Construction registers no material and dispatches no work; the host owns queue selection.
    def __init__(
        self,
        steps,
        vault,
        settings_loader,
        oracle_mail,
        clock,
        signing_enqueuer,
        password_enqueuer,
        organization_enqueuer,
    ):
        self.steps, self.engine, self.workspace = steps, steps.engine, steps.workspace
        self.vault, self.settings_loader, self.oracle_mail, self.clock = (
            vault,
            settings_loader,
            oracle_mail,
            clock,
        )
        self.original = settings_loader()
        self.signing = OciSigningKeys(
            vault, self.signing_genesis, self.signing_clients, self.authorize_signing, clock
        )
        self.passwords = OciRecoveryPasswords(
            vault,
            self.password_genesis,
            self.password_users,
            clock,
            expected_current=self.expected_password_current,
            authorize_change=self.authorize_password,
            binding_resolver=self.password_binding,
            record_installation=self.record_password_installation,
            read_installation=self.read_password_installation,
            authorize_custody=self.authorize_password_custody,
        )
        self.signing_worker = SigningKeyWorker(
            self.engine,
            self.workspace,
            clock,
            self.policy,
            self.signing,
            signing_enqueuer,
            organization_enqueuer,
        )
        self.password_worker = RecoveryPasswordWorker(
            self.engine,
            self.workspace,
            clock,
            self.policy,
            self.passwords,
            self.passwords,
            password_enqueuer,
            organization_enqueuer,
            provider_mode="oci",
        )

    # Pausing new creation cannot disable existing registered key obligations.
    # Parent identity, policy revision and Vault changes still invalidate queued management work.
    def policy(self):
        current = self.settings_loader()
        excluded = {"enabled"}
        if (
            current.provider_mode != "oci"
            or current.oci != self.original.oci
            or current.oci_creation is None
            or current.oci_creation.model_dump(exclude=excluded)
            != self.original.oci_creation.model_dump(exclude=excluded)
        ):
            raise ValueError("OCI_MANAGEMENT_CONFIGURATION_CHANGED")
        profile = current.oci_creation
        return SimpleNamespace(
            execution_paused=False,
            provider_mode="oci",
            policy=InspectionPolicy(
                workspace_id=self.workspace,
                policy_revision=profile.policy_revision,
                organization_id=profile.organization_id,
                parent_tenancy_ocid=current.oci.tenancy_ocid,
                access_binding_id=uuid5(profile.policy_revision, "oci-managed-connection"),
            ),
        )

    # Database heads may advance; original provenance and exact identity/connection may not change.
    def source(self, target):
        self.policy()
        with self.engine.connect() as connection:
            head = (
                connection.execute(
                    select(signing_credential).where(
                        signing_credential.c.workspace_id == self.workspace,
                        signing_credential.c.tenancy_id == target.tenancy_id,
                        signing_credential.c.state.in_(("usable", "rotating")),
                    )
                )
                .mappings()
                .one()
            )
            proof = read_management_genesis(
                connection,
                self.workspace,
                head["source_operation_id"],
                head["source_evidence_event_id"],
            )
            binding = (
                connection.execute(
                    select(user_presence_connection).where(
                        user_presence_connection.c.workspace_id == self.workspace,
                        user_presence_connection.c.id == head["connection_id"],
                        user_presence_connection.c.tenancy_id == target.tenancy_id,
                        user_presence_connection.c.state == "active",
                        user_presence_connection.c.provider_mode == "oci",
                        user_presence_connection.c.contract_version == "oci-managed-connection-1",
                    )
                )
                .mappings()
                .one()
            )
            if (
                target != management_target(proof, target.purpose)
                or head["target"] != management_target(proof, "automation").model_dump(mode="json")
                or canonical_hash(head["target"]) != head["target_hash"]
                or proof.connection_id != binding["id"]
                or binding["source_evidence_event_id"] != head["source_evidence_event_id"]
                or binding["created_operation_id"] != proof.operation_id
            ):
                raise ValueError("OCI_MANAGEMENT_BINDING_CHANGED")
            return proof, dict(head)

    # Original secret ownership and key-generation clock survive every subsequent version.
    def signing_genesis(self, target):
        proof, _ = self.source(target)
        return (
            proof.signer.credential,
            proof.signer.material_digest,
            proof.signer.material_created_at,
        )

    # Password CURRENT is resolved from the actual stable secret, never substituted from a DB head.
    def password_genesis(self, location):
        proof, _ = self.source(location.target)
        if location.secret_reference != proof.recovery.reference.secret_ocid:
            raise ValueError("OCI_RECOVERY_GENESIS_CHANGED")
        return (
            PasswordVersion(
                location=location,
                version=str(proof.recovery.reference.version_number),
                operation_id=proof.operation_id,
            ),
            proof.recovery_input.request,
        )

    # Preserve the initial human-readable secret name binding across account or tenancy renames.
    def password_binding(self, location):
        proof, _ = self.source(location.target)
        if location.secret_reference != proof.recovery.reference.secret_ocid:
            raise ValueError("OCI_RECOVERY_GENESIS_CHANGED")
        return proof.recovery.reference

    # Private bytes come only from the supplied exact version; child endpoint discovery is scoped.
    def clients(self, material, proof):
        target, signer = material.version.target, proof.signer
        config = dict(
            region=signer.child.requested_home_region,
            tenancy=target.tenancy_ocid,
            user=target.provider_ocid,
            fingerprint=material.version.fingerprint,
            key_content=material.private_pem.get_secret_value(),
        )
        selected = oci.signer.Signer(
            config["tenancy"],
            config["user"],
            config["fingerprint"],
            None,
            private_key_content=config["key_content"],
        )
        return configured_child_identity_writer(
            signer.subject.scope, selected, config["region"], self.oracle_mail, client_config=config
        )

    # Authenticate the worker's exact immutable intent, connection and current checkpoint.
    def signing_context(self, connection, context):
        values = self.signing_worker.locked(connection, context.operation_id)
        if values is None or not self.signing_worker.current(connection, values):
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        row, frozen, _, _ = values
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == context.operation_id,
                    operation_step.c.step_key == context.step_key,
                )
            )
            .mappings()
            .one()
        )
        if (
            row["state"] != "running"
            or context.workspace_id != self.workspace
            or step["current_attempt_id"] != context.attempt_id
            or step["execution_generation"] != context.execution_generation
            or step["intent_revision"] != context.intent_revision
            or frozen.intent.connection_id != context.connection_id
            or frozen.intent.connection_revision != context.connection_revision
        ):
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == context.operation_id,
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.kind == "signing_key_outcome",
                    audit_event.c.contract_version == "signer-1",
                )
            )
            .mappings()
            .one()
        )
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["data"] != step["last_outcome"]
            or event["actor_subject"] != "otm-worker:signing-key"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "signing-key"}
        ):
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        checkpoint = SigningKeyEvidence.model_validate_json(
            json.dumps(step["last_outcome"])
        ).checkpoint
        return values, checkpoint

    # Inventory/probes may use only the journal's exact old or candidate version, never a fallback.
    def signing_clients(self, material, context):
        with self.engine.begin() as connection:
            values, checkpoint = self.signing_context(connection, context)
            allowed = [values[1].intent.old.version]
            if checkpoint is not None and checkpoint.candidate is not None:
                allowed.append(checkpoint.candidate)
            if material.version not in allowed:
                raise ValueError("OCI_SIGNING_VERSION_CHANGED")
            if (
                self.clock() < material.version.material_created_at
                or self.clock() >= material.version.material_created_at + MAXIMUM_AGE
                or material.version == values[1].intent.old.version
                and self.clock() >= values[1].intent.old.retire_at
            ):
                raise ValueError("OCI_SIGNING_CREDENTIAL_EXPIRED")
        proof, _ = self.source(material.version.target)
        users = self.clients(material, proof)
        return users, proof.signer.request, (proof.signer.group, proof.signer.role)

    # Every mutation rechecks the action-specific committed dispatch flag immediately before send.
    def authorize_signing(self, context, version, action):
        with self.engine.begin() as connection:
            _, checkpoint = self.signing_context(connection, context)
            if checkpoint is None:
                return False
            if action in {"stage", "upload"} and self.clock() >= checkpoint.old.retire_at:
                return False
            if action == "stage":
                return (
                    checkpoint.phase == "stage"
                    and checkpoint.stage_dispatched
                    and version == checkpoint.old.version
                )
            if action == "upload":
                return (
                    checkpoint.phase == "upload"
                    and checkpoint.upload_dispatched
                    and version == checkpoint.candidate
                )
            if action == "retire":
                return (
                    checkpoint.phase == "retire"
                    and checkpoint.retire_dispatched
                    and version == checkpoint.old.version
                )
            return False

    # Password machine authority is system-owned and independent of the requesting human session.
    def password_context(self, connection, context, location):
        values = self.password_worker.locked(connection, context.operation_id)
        if (
            values is None
            or values[0]["state"] != "running"
            or values[1].intent.location != location
            or not self.password_worker.current(
                connection, values[0], values[1].intent, values[2], values[3]
            )
            or not self.password_worker.same_context(
                connection, values[0], values[1].intent, context.attempt_id
            )
            or self.password_worker.context(
                connection, values[1].intent, context.operation_id, context.attempt_id
            )
            != context
        ):
            raise ValueError("OCI_RECOVERY_AUTHORITY_CHANGED")
        return values

    # A current exact machine credential is selected by DB version, never by Vault CURRENT.
    def password_users(self, target, context):
        proof, head = self.source(target)
        if head["state"] != "usable":
            raise ValueError("OCI_SIGNING_ROTATION_IN_PROGRESS")
        key = current_key(head)
        if key is None or self.clock() >= key.retire_at:
            raise ValueError("OCI_SIGNING_CREDENTIAL_EXPIRED")
        material = self.signing.material(key.version)
        users = self.clients(material, proof)
        return users, proof.recovery.subject

    # The provider invokes this after its own immutable candidate/target checks and preflight.
    def authorize_password(self, context, location):
        with self.engine.begin() as connection:
            self.password_context(connection, context, location)
        return True

    # The original CURRENT locator is part of the immutable rotation intent, not a later guess.
    def expected_password_current(self, context, location):
        with self.engine.begin() as connection:
            return self.password_context(connection, context, location)[1].intent.expected_current

    # Persist each nonsecret installation receipt before another provider read can fail.
    def record_password_installation(self, context, version, receipt):
        from otm.tenancies.password_receipts_oci import record_installation

        return record_installation(self, context, version, receipt)

    # Verification reads an authenticated worker receipt; a projection alone cannot prove a PUT.
    def read_password_installation(self, context, version):
        from otm.tenancies.password_receipts_oci import read_installation

        return read_installation(self, context, version)

    # Stage/promotion context comes from the existing claim, not a caller-supplied attempt token.
    def authorize_password_custody(self, location, identifier, action):
        from otm.providers.required_user_contracts import RequiredUserReadContext

        if action not in {"stage", "promote"}:
            return False
        with self.engine.begin() as connection:
            step = (
                connection.execute(
                    select(operation_step).where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == identifier,
                        operation_step.c.command_kind == "recovery_password",
                        operation_step.c.state == "running",
                        operation_step.c.effect_knowledge == "unknown",
                    )
                )
                .mappings()
                .one()
            )
            context = RequiredUserReadContext.model_validate_json(
                json.dumps(step["inputs"]["machine_context"])
            )
            self.password_context(connection, context, location)
            if action == "promote":
                from otm.tenancies.password_receipts_oci import installation_event

                version = PasswordVersion.model_validate_json(
                    json.dumps(step["inputs"]["candidate"])
                )
                receipt = installation_event(connection, self.workspace, context, version, step)
                if (
                    receipt is None
                    or receipt.revision is None
                    or receipt.password_set_at is None
                    or version.location != location
                    or version.operation_id != identifier
                ):
                    return False
        return True
