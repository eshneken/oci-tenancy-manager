"""Exact-version OCI automation-key rotation; Vault CURRENT is only a staging CAS anchor."""

import hashlib
import json

import oci
from cryptography.hazmat.primitives import serialization
from pydantic import SecretStr, TypeAdapter

from otm.contracts import UtcInstant
from otm.providers.automation_keys import AutomationKeyFacts, ObservedAutomationKey
from otm.providers.onboarding_access_oci import ChildAccessWriter, public_fingerprint
from otm.providers.onboarding_identity_oci import USER_ATTRIBUTES
from otm.providers.required_user_contracts import ObservedRequiredUser
from otm.providers.signing_key_rotation import (
    SigningKeyMaterial,
    SigningKeyMutation,
    SigningKeyProbe,
    SigningKeyReplacement,
    SigningKeyVersion,
)
from otm.secrets.vault_writer_oci import SecretReference


# Host callbacks authenticate existing genesis, current database head and the exact worker attempt.
# Client construction must use the supplied immutable version, never CURRENT or a parent signer.
class OciSigningKeys:
    # Genesis resolves (original reference, material digest, material creation time); the client
    # factory returns independently scoped users, the original user request and exact group/role
    # receipts. CURRENT never selects an active API signer.
    def __init__(self, vault, genesis, clients, authorize, clock):
        self.vault, self.genesis, self.clients = vault, genesis, clients
        self.authorize, self.clock = authorize, clock

    # Bind every private lookup to the registered original secret and exact positive version.
    def reference(self, version):
        version = SigningKeyVersion.model_validate(version)
        original, _, _ = self.genesis(version.target)
        original = SecretReference.model_validate(original)
        number = int(version.secret_version)
        if (
            original.secret_ocid != version.secret_reference
            or original.binding.purpose != "automation-key"
            or original.binding.credential_id != version.credential_id
            or original.binding.workspace_id != version.target.workspace_id
            or number < original.version_number
            or str(number) != version.secret_version
        ):
            raise ValueError("OCI_SIGNING_CUSTODY_CHANGED")
        return original.model_copy(update={"version_number": number})

    # Original keys are raw PEM; successors retain their pre-generation clock inside private Vault
    # content. No material can enter a database/audit contract or renew its age on a later read.
    def material(self, version):
        reference = self.reference(version)
        original, original_digest, original_created = self.genesis(version.target)
        value = self.vault.material(reference).get_secret_value()
        if reference == original:
            if (
                version.generation != 1
                or hashlib.sha256(value.encode()).hexdigest() != original_digest
                or version.material_created_at != original_created
            ):
                raise ValueError("OCI_SIGNING_CUSTODY_CHANGED")
            private = value
        else:
            envelope = json.loads(value)
            if (
                set(envelope) != {"private_pem", "created_at", "operation_id", "generation"}
                or envelope["operation_id"] != str(version.created_operation_id)
                or envelope["generation"] != version.generation
                or TypeAdapter(UtcInstant).validate_python(envelope["created_at"])
                != version.material_created_at
            ):
                raise ValueError("OCI_SIGNING_CUSTODY_CHANGED")
            private = envelope["private_pem"]
        key = serialization.load_pem_private_key(private.encode(), password=None)
        public = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        if public_fingerprint(public) != version.fingerprint:
            raise ValueError("OCI_SIGNING_CUSTODY_CHANGED")
        return SigningKeyMaterial(version, SecretStr(private), SecretStr(public))

    # Reconstruct a candidate only from the exact original operation token and private envelope.
    def reconcile_stage(self, old, context):
        reference = self.reference(old.version)
        found = self.vault.find_version(
            reference.binding, reference.secret_ocid, context.operation_id
        )
        if found is None:
            return None
        envelope = json.loads(self.vault.material(found).get_secret_value())
        candidate = self._staged_version(old, context, found, envelope)
        if self.reference(candidate) != found:
            raise ValueError("OCI_SIGNING_CANDIDATE_CHANGED")
        self.material(candidate)
        return candidate

    # The engine has already committed a possible-stage marker; a lost response permits lookup only.
    def stage(self, old, context):
        from otm.tenancies.bootstrap_oci import generate_bootstrap_material

        if self.authorize(context, old.version, "stage") is not True:
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        existing = self.reconcile_stage(old, context)
        if existing is not None:
            return existing
        reference = self.reference(old.version)
        anchor = self.vault.reference(reference.binding, reference.secret_ocid)
        created = self.clock()
        material = generate_bootstrap_material()
        # Vault allocates a monotonically numbered version; freeze the exact returned number only
        # after staging. The private envelope records a token-bound recipe without assuming +1.
        payload = {
            "private_pem": material.private_pem.get_secret_value(),
            "created_at": created.isoformat(),
            "operation_id": str(context.operation_id),
            "generation": old.version.generation + 1,
        }

        # Final DB authority runs after Vault CAS/transport preflight and before UpdateSecret.
        def before_send():
            if self.authorize(context, old.version, "stage") is not True:
                raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")

        staged = self.vault.stage_version(
            anchor,
            SecretStr(json.dumps(payload, separators=(",", ":"))),
            context.operation_id,
            before_send=before_send,
        )
        return self._staged_version(old, context, staged, payload)

    # Validate the operation-owned private recipe and build its immutable public-only locator.
    def _staged_version(self, old, context, reference, payload):
        key = serialization.load_pem_private_key(payload["private_pem"].encode(), password=None)
        public = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        if (
            set(payload) != {"private_pem", "created_at", "operation_id", "generation"}
            or payload["operation_id"] != str(context.operation_id)
            or payload["generation"] != old.version.generation + 1
            or reference.binding != self.reference(old.version).binding
            or reference.secret_ocid != old.version.secret_reference
            or reference.version_number <= int(old.version.secret_version)
        ):
            raise ValueError("OCI_SIGNING_CANDIDATE_CHANGED")
        candidate = SigningKeyVersion(
            credential_id=old.version.credential_id,
            created_operation_id=context.operation_id,
            generation=payload["generation"],
            target=old.version.target,
            secret_reference=reference.secret_ocid,
            secret_version=str(reference.version_number),
            fingerprint=public_fingerprint(public),
            material_created_at=TypeAdapter(UtcInstant).validate_python(payload["created_at"]),
        )
        SigningKeyReplacement(context=context, old=old, candidate=candidate)
        return candidate

    # Recheck independently returned user identity and exact signer bytes before each SDK boundary.
    def selected(self, material, context):
        actual = self.material(material.version)
        if actual != material:
            raise ValueError("OCI_SIGNING_CUSTODY_CHANGED")
        users, request, grants = self.clients(actual, context)
        expected = "/".join(
            (
                material.version.target.tenancy_ocid,
                material.version.target.provider_ocid,
                material.version.fingerprint,
            )
        )
        if (
            not isinstance(users.identity.base_client.signer, oci.signer.Signer)
            or users.identity.base_client.signer.api_key != expected
            or users.client.base_client.signer is not users.identity.base_client.signer
        ):
            raise ValueError("OCI_SIGNING_CLIENT_CHANGED")
        raw = users.client.get_user(
            material.version.target.scim_resource_id,
            attributes=USER_ATTRIBUTES,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        subject = users._binding(raw, request)
        target = material.version.target
        if (subject.user_ocid, subject.scim_id, subject.user_name, subject.scope.domain_ocid) != (
            target.provider_ocid,
            target.scim_resource_id,
            target.user_name,
            target.domain_ocid,
        ):
            raise ValueError("OCI_SIGNING_SUBJECT_CHANGED")
        if (
            len(grants) != 2
            or tuple(g.kind for g in grants) != ("group", "role")
            or any(g.subject != subject for g in grants)
        ):
            raise ValueError("OCI_SIGNING_GRANTS_CHANGED")
        return users, subject, grants, request

    # Complete exact-user key inventory uses the chosen signer's real permissions and pagination.
    def inventory(self, authority, context):
        users, subject, _, _ = self.selected(authority, context)
        keys = ChildAccessWriter(users)._keys(subject.user_ocid)
        return AutomationKeyFacts(
            user=ObservedRequiredUser(
                domain_ocid=subject.scope.domain_ocid,
                scim_resource_id=subject.scim_id,
                provider_ocid=subject.user_ocid,
                user_name=subject.user_name,
            ),
            authorized=True,
            complete=True,
            supported=True,
            keys=tuple(
                ObservedAutomationKey(
                    provider_key_id=k.fingerprint,
                    fingerprint=k.fingerprint,
                    created_at=k.time_created,
                    state="active" if k.lifecycle_state == "ACTIVE" else "inactive",
                )
                for k in keys
            ),
        )

    # Existing key material authenticates upload; extra keys and alternate principals are excluded.
    def upload(self, candidate, authority, context):
        sent = False
        try:
            if (
                self.material(candidate.version) != candidate
                or candidate.version.target != authority.version.target
                or candidate.version.credential_id != authority.version.credential_id
                or candidate.version.generation != authority.version.generation + 1
                or candidate.version.created_operation_id != context.operation_id
                or candidate.version.fingerprint == authority.version.fingerprint
                or candidate.version.secret_reference != authority.version.secret_reference
            ):
                raise ValueError("OCI_SIGNING_CANDIDATE_CHANGED")
            users, subject, _, _ = self.selected(authority, context)
            if self.authorize(context, candidate.version, "upload") is not True:
                raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
            users.transport_guard(users.identity)
            sent = True
            users.identity.upload_api_key(
                subject.user_ocid,
                oci.identity.models.CreateApiKeyDetails(
                    key=candidate.public_pem.get_secret_value()
                ),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            return SigningKeyMutation(effect="known")
        except Exception:
            return SigningKeyMutation(effect="unknown" if sent else "none")

    # Candidate-only live reads prove child identity, native/domain administrator assignments and
    # root policy visibility. A provider call made with old material cannot satisfy this probe.
    def probe(self, candidate, context):
        users, subject, grants, request = self.selected(candidate, context)
        users.verify_scope()
        writer = ChildAccessWriter(users)
        for receipt in grants:
            writer.read(receipt, request)
        users.identity.list_policies(
            subject.scope.tenancy_ocid, limit=1, retry_strategy=oci.retry.NoneRetryStrategy()
        )
        return SigningKeyProbe(
            context=context,
            version=candidate.version,
            checked_at=self.clock(),
            complete=True,
            oci_identity=True,
            identity_domain_administration=True,
            root_configuration=True,
        )

    # Only the exact managed old fingerprint may retire, and only through the replacement signer.
    def retire(self, old, authority, context):
        sent = False
        try:
            SigningKeyReplacement(context=context, old=old, candidate=authority.version)
            users, subject, _, _ = self.selected(authority, context)
            if self.authorize(context, old.version, "retire") is not True:
                raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
            users.transport_guard(users.identity)
            sent = True
            users.identity.delete_api_key(
                subject.user_ocid,
                old.version.fingerprint,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            return SigningKeyMutation(effect="known")
        except Exception:
            return SigningKeyMutation(effect="unknown" if sent else "none")
