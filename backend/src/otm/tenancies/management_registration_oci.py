"""Worker-only registration of existing OCI identities and Vault versions in one transaction."""

from uuid import uuid5

from sqlalchemy import select

from otm.configuration.rollout_contracts import ConfigurationOperationTarget
from otm.operations.contracts import canonical_hash
from otm.providers.automation_keys import PREPARE_LEAD
from otm.providers.recovery_password import PasswordLocation, PasswordVersion
from otm.providers.required_user_contracts import RequiredUserTarget
from otm.providers.signing_key_rotation import ManagedSigningKey, SigningKeyVersion
from otm.storage.tables import (
    audit_event,
    managed_object_binding,
    recovery_credential,
    recovery_version,
    signing_credential,
    tenancy,
    user_presence_connection,
)
from otm.tenancies.management_oci import (
    OciManagementGenesis,
    management_setup_sources,
    read_management_genesis,
)
from otm.tenancies.onboarding import load_intent
from otm.tenancies.signer_oci import OciAutomationSigner
from otm.tenancies.signing_key_contracts import SigningKeyIntent
from otm.tenancies.signing_key_records import admit


# Deterministic identifiers preserve existing bindings across worker restarts without new material.
def management_identifiers(operation_id):
    return {
        key: uuid5(operation_id, "oci-management:" + key)
        for key in ("domain", "automation", "recovery", "connection")
    }


# Construct exact provider subjects from authenticated identities and the same canonical bindings.
def management_target(proof, purpose):
    replacement = getattr(proof, "automation_replacement", None)
    if purpose == "automation" and replacement is not None:
        return replacement.target
    ids = management_identifiers(proof.operation_id)
    subject = getattr(proof.required_users, purpose)
    users = proof.required_users
    return RequiredUserTarget(
        workspace_id=users.workspace_id,
        tenancy_id=proof.tenancy_id,
        purpose=purpose,
        subject_binding_id=ids[purpose],
        binding_generation=1,
        identity_domain_binding_id=ids["domain"],
        domain_ocid=users.domain_ocid,
        scim_resource_id=subject.scim_resource_id,
        provider_ocid=subject.provider_ocid,
        user_name=subject.user_name,
        organization_id=users.organization_id,
        parent_tenancy_ocid=users.parent_tenancy_ocid,
        tenancy_ocid=users.tenancy_ocid,
    )


# Reuse only a genuine worker registration, never inferred custody from an existing username.
def existing_management(connection, workspace, identifier):
    event = connection.execute(
        select(audit_event.c.id).where(
            audit_event.c.workspace_id == workspace,
            audit_event.c.operation_id == identifier,
            audit_event.c.kind == "onboarding_outcome",
            audit_event.c.contract_version == "oci-management-1",
        )
    ).scalar_one_or_none()
    return (
        (read_management_genesis(connection, workspace, identifier, event), event)
        if event
        else None
    )


# No network or key generation occurs here. Caller has freshly qualified actual management access;
# all original worker sources are reauthenticated under the normal operation lock before insertion.
def register_child_management(steps, identifier, policy, enqueuer, *, expected_context=None):
    with steps.engine.begin() as connection:
        row = steps.authority._locked(connection, identifier)
        steps.authority._intent(connection, row)
        if row["wait_reason"] != "oci_finalize" or row["state"] not in {"queued", "running"}:
            raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
        # Finalization pins its successful external probe to this transaction's exact selection.
        # Legacy internal callers still own qualification; no browser can invoke registration.
        if expected_context is not None:
            revision, selected, consent = expected_context
            current_consent = steps._step(connection, identifier, "retire_temporary")
            if (
                row["revision"] != revision
                or OciAutomationSigner(steps).selection(connection, row) != selected
                or current_consent is None
                or current_consent["evidence_event_id"] != consent
            ):
                raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
        existing = existing_management(connection, steps.workspace, identifier)
        if existing is not None:
            return existing
        intent, signer, users, password, recovery_input, sources = management_setup_sources(
            steps, connection, row
        )
        child = (
            connection.execute(
                select(tenancy)
                .where(
                    tenancy.c.workspace_id == steps.workspace,
                    tenancy.c.id == intent.pending_tenancy_id,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        if (
            child["provider_mode"] != "oci"
            or child["status"] != "pending"
            or child["operation_id"] != identifier
            or child["tenancy_ocid"] != users.tenancy_ocid
            or child["parent_tenancy_ocid"] != users.parent_tenancy_ocid
            or child["organization_id"] != users.organization_id
            or signer.material_created_at is None
            or signer.key.uploaded_at is None
            or policy.workspace_id != steps.workspace
            or policy.parent_tenancy_ocid != users.parent_tenancy_ocid
            or policy.organization_id != users.organization_id
        ):
            raise ValueError("OCI_MANAGEMENT_CHILD_CHANGED")
        ids = management_identifiers(identifier)
        proof = OciManagementGenesis(
            operation_id=identifier,
            intent_event_id=row["current_intent_event_id"],
            tenancy_id=child["id"],
            connection_id=ids["connection"],
            required_users=users,
            signer=signer,
            recovery=password,
            recovery_input=recovery_input,
            source_event_ids=sources,
        )
        at = steps.authority.clock()
        event = steps.authority._audit(connection, row, proof)
        common = dict(
            workspace_id=steps.workspace,
            tenancy_id=child["id"],
            generation=1,
            handler_contract_version="required-user-binding-1",
            state="active",
            created_operation_id=identifier,
            source_evidence_event_id=event,
            retired_operation_id=None,
            created_at=at,
            updated_at=at,
        )
        connection.execute(
            managed_object_binding.insert().values(
                **common,
                id=ids["domain"],
                logical_key="identity/domain",
                kind="identity_domain",
                provider_ocid=users.domain_ocid,
                ownership_mode="observed_reference",
            )
        )
        for purpose in ("automation", "recovery"):
            subject = getattr(users, purpose)
            connection.execute(
                managed_object_binding.insert().values(
                    **common,
                    id=ids[purpose],
                    logical_key="identity/user/" + purpose,
                    kind="managed_user",
                    provider_ocid=subject.provider_ocid,
                    scim_resource_id=subject.scim_resource_id,
                    user_name=subject.user_name,
                    ownership_mode="managed",
                    identity_domain_binding_id=ids["domain"],
                )
            )
        connection.execute(
            user_presence_connection.insert().values(
                id=ids["connection"],
                workspace_id=steps.workspace,
                tenancy_id=child["id"],
                automation_binding_id=ids["automation"],
                domain_binding_id=ids["domain"],
                revision=1,
                provider_mode="oci",
                contract_version="oci-managed-connection-1",
                state="active",
                created_operation_id=identifier,
                source_evidence_event_id=event,
                retired_operation_id=None,
                created_at=at,
                updated_at=at,
            )
        )
        location = PasswordLocation(
            credential_id=password.reference.binding.credential_id,
            secret_reference=password.reference.secret_ocid,
            target=management_target(proof, "recovery"),
        )
        original = PasswordVersion(
            location=location,
            version=str(password.reference.version_number),
            operation_id=identifier,
        )
        version_id = uuid5(location.credential_id, "original-version")
        connection.execute(
            recovery_credential.insert().values(
                id=location.credential_id,
                workspace_id=steps.workspace,
                tenancy_id=child["id"],
                principal_binding_id=ids["recovery"],
                source_operation_id=identifier,
                location=location.model_dump(mode="json"),
                location_hash=canonical_hash(location.model_dump(mode="json")),
                state="usable",
                generation=1,
                current_version_id=version_id,
                exposure_generation=0,
                rotation_operation_id=identifier,
                created_at=at,
                updated_at=at,
            )
        )
        connection.execute(
            recovery_version.insert().values(
                id=version_id,
                workspace_id=steps.workspace,
                credential_id=location.credential_id,
                version_number=1,
                reference=original.model_dump(mode="json"),
                reference_hash=canonical_hash(original.model_dump(mode="json")),
                created_operation_id=identifier,
                created_at=at,
            )
        )
        target = management_target(proof, "automation")
        key = ManagedSigningKey(
            version=SigningKeyVersion(
                credential_id=signer.credential.binding.credential_id,
                created_operation_id=identifier,
                generation=1,
                target=target,
                secret_reference=signer.credential.secret_ocid,
                secret_version=str(signer.credential.version_number),
                fingerprint=signer.key.fingerprint,
                material_created_at=signer.material_created_at,
            ),
            provider_key_id=signer.key.provider_id,
            uploaded_at=signer.key.uploaded_at,
        )
        scheduled = uuid5(key.version.credential_id, "rotation:1")
        command = SigningKeyIntent(
            phase="rotation",
            workspace_id=steps.workspace,
            credential_id=key.version.credential_id,
            subject=target,
            connection_id=ids["connection"],
            connection_revision=1,
            policy_hash=canonical_hash(policy.model_dump(mode="json")),
            expected_generation=1,
            source_operation_id=identifier,
            source_evidence_event_id=event,
            target=ConfigurationOperationTarget(
                tenancy_ocid=child["tenancy_ocid"], display_name=child["name"]
            ),
            old=key,
            due_at=key.retire_at - PREPARE_LEAD,
        )
        actor = load_intent(connection, row, onboarding_only=False).actor
        admit(
            connection,
            command,
            actor,
            at,
            enqueuer,
            identifier=scheduled,
            scheduled_rotation=True,
        )
        payload = key.model_dump(mode="json")
        connection.execute(
            signing_credential.insert().values(
                id=key.version.credential_id,
                workspace_id=steps.workspace,
                tenancy_id=child["id"],
                principal_binding_id=ids["automation"],
                connection_id=ids["connection"],
                source_operation_id=identifier,
                source_evidence_event_id=event,
                target=target.model_dump(mode="json"),
                target_hash=canonical_hash(target.model_dump(mode="json")),
                current_key=payload,
                current_hash=canonical_hash(payload),
                generation=1,
                state="usable",
                retire_at=key.retire_at,
                rotation_operation_id=scheduled,
                created_at=at,
                updated_at=at,
            )
        )
        return proof, event
