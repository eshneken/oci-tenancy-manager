"""Recover contact with the exact registered OCI automation account using existing custody."""

from contextlib import nullcontext
from typing import Annotated, Literal
from uuid import UUID

import oci
from pydantic import StringConstraints
from sqlalchemy import select

from otm.configuration.service import require_published_baseline
from otm.contracts import Contract
from otm.operations.contracts import canonical_hash
from otm.providers.automation_replacement_oci import verify_automation_replacement
from otm.providers.onboarding_access_oci import canonical_public
from otm.providers.onboarding_identity_oci import ChildIdentityBlocked
from otm.providers.owner_transfer_oci import verify_root_administration_policy
from otm.providers.presence_details_oci import OciPresenceDetails
from otm.providers.required_user_contracts import UserOcid
from otm.storage.admission import RequestConflict
from otm.storage.organization import OrganizationConflict
from otm.storage.tables import operation
from otm.tenancies.automation_replacement_records import scheduled_rotation
from otm.tenancies.contracts import ActionReceipt
from otm.tenancies.signing_key_contracts import SigningKeyIntent, SigningReplacementAuthority
from otm.tenancies.signing_key_records import admit, current_key


# Export only the current managed public key and the immutable user that must receive it.
class AutomationRecoveryPreview(Contract):
    tenancy_id: UUID
    tenancy_name: str
    user_ocid: str
    user_name: str
    fingerprint: str
    public_key: str
    preview_hash: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


# Bind a verification request to the exact custody and child reviewed by the administrator.
class AutomationRecoveryVerification(Contract):
    preview_hash: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


# Browser confirmation identifies just the recreated account, never custody or scope.
class AutomationReplacementRequest(AutomationRecoveryVerification):
    user_ocid: UserOcid
    client_request_key: UUID
    acknowledged: Literal[True]


# Report a positive proof separately from the full asynchronous required-user check.
class AutomationRecoveryResult(Contract):
    verified: bool


# The service has no OCI mutation path and does not derive a signer from caller-supplied IDs.
class OciAutomationRecovery:
    # Reuse the signing authority's registered child/head lookup and its OCI credential runtime.
    def __init__(self, signing_keys, runtime):
        self.signing_keys, self.runtime = signing_keys, runtime
        self.store = signing_keys.store

    # Reauthorize the original actor and bind the same live policy, snapshot and custody.
    def context(self, principal, identifier, *, existing=None):
        with (
            nullcontext(existing) if existing else self.store._write(principal) as (
                connection,
                workspace,
                at,
            )
        ):
            policy = self.runtime.policy()
            child, head = self.signing_keys.rows(connection, workspace, identifier)
            if (
                child["status"] != "active"
                or child["operation_id"] is not None
                or head is None
                or head["state"] != "usable"
                or policy.execution_paused
            ):
                raise OrganizationConflict("AUTOMATION_RECOVERY_UNAVAILABLE")
            key = current_key(head)
            if key is None or at >= key.retire_at or key.version.target.provider_ocid is None:
                raise OrganizationConflict("AUTOMATION_RECOVERY_UNAVAILABLE")
            proof, binding = self.runtime.source(key.version.target, connection=connection)
            if head["current_hash"] != binding["current_hash"]:
                raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
            digest = canonical_hash(
                {
                    "workspace": workspace,
                    "child": str(identifier),
                    "revision": child["revision"],
                    "principal": str(principal.session.id),
                    "key": head["current_hash"],
                    "rotation": str(head["rotation_operation_id"]),
                    "connection": str(head["connection_id"]),
                    "policy": str(policy.policy.policy_revision),
                }
            )
            return child["name"], key, proof, digest

    # Release the existing public key only; the private key remains under exact Vault custody.
    def preview(self, principal, identifier, *, replacement=False):
        with self.store._write(principal) as (connection, workspace, at):
            name, key, _, digest = self.context(
                principal, identifier, existing=(connection, workspace, at)
            )
            if replacement:
                _, head = self.signing_keys.rows(connection, workspace, identifier)
                scheduled_rotation(connection, workspace, head["rotation_operation_id"])

        # A concurrent retirement or actor revocation invalidates all subsequent provider reads.
        def guard():
            if self.context(principal, identifier)[-1] != digest:
                raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")

        material = self.runtime.signing.material(key.version, read_guard=guard)
        guard()
        return AutomationRecoveryPreview(
            tenancy_id=identifier,
            tenancy_name=name,
            user_ocid=key.version.target.provider_ocid,
            user_name=key.version.target.user_name,
            fingerprint=key.version.fingerprint,
            public_key=canonical_public(material.public_pem.get_secret_value()),
            preview_hash=digest,
        )

    # Authenticate with the restored key and independently verify the two administrator grants.
    def verify(self, principal, identifier, command):
        _, key, proof, digest = self.context(principal, identifier)
        if command.preview_hash != digest:
            raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")

        # Hold the same authority across reads without keeping a transaction open over OCI.
        def guard():
            if self.context(principal, identifier)[-1] != digest:
                raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")

        try:
            material = self.runtime.signing.material(key.version, read_guard=guard)
            users = self.runtime.clients(material, proof, read_guard=guard, stable_scope=True)
            signer = proof.signer
            users.inspect(signer.subject, signer.request, read_guard=guard)
            observed = OciPresenceDetails(
                users,
                self.store.clock,
                guard,
                None,
                self.runtime.settings_loader().oci_creation.resource_environment,
                None,
            )
            if (
                observed.group_assignment(signer.group) != "verified"
                or observed.role_assignment(signer.role) != "verified"
            ):
                return AutomationRecoveryResult(verified=False)
            verify_root_administration_policy(users.identity, users.scope, guard)
        except (ChildIdentityBlocked, ValueError, oci.exceptions.ServiceError):
            guard()
            return AutomationRecoveryResult(verified=False)
        guard()
        return AutomationRecoveryResult(verified=True)

    # Qualify a replacement under the administrator's reviewed custody without publishing it.
    def verify_replacement(self, principal, identifier, command, replacement_ocid: UserOcid):
        _, key, proof, digest = self.context(principal, identifier)
        if command.preview_hash != digest:
            raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")

        # A long-running OCI read can lose the exact original authority before cutover.
        def guard():
            if self.context(principal, identifier)[-1] != digest:
                raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")

        return verify_automation_replacement(self.runtime, proof, key, replacement_ocid, guard)

    # Admit one exact administrator-confirmed replacement through the existing native signing queue.
    def start_replacement(self, principal, identifier, command):
        with self.store._write(principal) as (connection, workspace, at):
            self.store._workspace(connection, workspace, lock=True)
            request_digest = canonical_hash(
                {"tenancy_id": str(identifier), **command.model_dump(mode="json")}
            )
            prior_request = (
                connection.execute(
                    select(operation).where(
                        operation.c.workspace_id == workspace,
                        operation.c.initiating_actor_subject == principal.actor.key,
                        operation.c.client_request_key == command.client_request_key,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if prior_request is not None:
                if (
                    prior_request["kind"] != "signing_key"
                    or prior_request["request_digest"] != request_digest
                ):
                    raise RequestConflict("REQUEST_KEY_REUSED_FOR_DIFFERENT_INTENT")
                return ActionReceipt(
                    operation_id=prior_request["id"],
                    provider_mode="oci",
                    state=prior_request["state"],
                    accepted_at=prior_request["accepted_at"],
                )
            require_published_baseline(connection, workspace, mode="oci")
            _, key, _, digest = self.context(
                principal, identifier, existing=(connection, workspace, at)
            )
            if (
                command.preview_hash != digest
                or command.user_ocid == key.version.target.provider_ocid
            ):
                raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
            child, head = self.signing_keys.rows(connection, workspace, identifier, lock=True)
            rotation_id = head["rotation_operation_id"]
            prior = scheduled_rotation(connection, workspace, rotation_id, lock=True).intent
            if prior.old != key:
                raise OrganizationConflict("AUTOMATION_RECOVERY_CONTEXT_CHANGED")
            intent = SigningKeyIntent.model_validate_json(
                prior.model_copy(
                    update={
                        "phase": "replacement",
                        "due_at": None,
                        "replacement": SigningReplacementAuthority(
                            user_ocid=command.user_ocid,
                            session_id=principal.session.id,
                            rotation_id=rotation_id,
                            tenancy_revision=child["revision"],
                        ),
                    }
                ).model_dump_json()
            )
            operation_id = admit(
                connection,
                intent,
                principal.actor,
                at,
                self.signing_keys.enqueuer,
                request_key=command.client_request_key,
                request_digest=request_digest,
            )
            return ActionReceipt(
                operation_id=operation_id, provider_mode="oci", state="queued", accepted_at=at
            )
