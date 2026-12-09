"""Exact-version OCI rotation with confirmed CURRENT publication before signer activation."""

import hashlib
import json
from types import SimpleNamespace

import oci
from cryptography.hazmat.primitives import serialization
from pydantic import SecretStr, TypeAdapter

from otm.contracts import UtcInstant
from otm.providers.automation_keys import AutomationKeyFacts, ObservedAutomationKey
from otm.providers.oci_write_transport import require_write_transport, write_retry_authority
from otm.providers.onboarding_access_oci import (
    ChildAccessWriter,
    canonical_public,
    public_fingerprint,
)
from otm.providers.onboarding_identity_oci import USER_ATTRIBUTES
from otm.providers.read_backoff_oci import (
    SigningPropagationPending,
    retry_refresh_read,
    signing_propagation_failure,
)
from otm.providers.required_user_contracts import ObservedRequiredUser
from otm.providers.signing_key_rotation import (
    SigningKeyMaterial,
    SigningKeyMutation,
    SigningKeyProbe,
    SigningKeyReplacement,
    SigningKeyVersion,
)
from otm.secrets.vault_writer_oci import SecretReference, VaultMutationUncertain


# Host callbacks authenticate existing genesis, current database head and the exact worker attempt.
# Client construction must use the supplied immutable version, never CURRENT or a parent signer.
class OciSigningKeys:
    # Genesis resolves (original reference, material digest, material creation time); the client
    # factory returns independently scoped users, the original user request and exact group/role
    # receipts. CURRENT never selects an active API signer.
    def __init__(
        self, vault, genesis, clients, authorize, clock, *, authorize_read=None, native_client=None
    ):
        self.vault, self.genesis, self.clients = vault, genesis, clients
        self.authorize, self.clock = authorize, clock
        self.authorize_read = authorize_read
        self.native_client = native_client

    # Each retry rechecks the committed rotation attempt and the immutable credential version.
    def guard_reads(self, context, version):
        if self.authorize_read is None:
            return None

        # Failed local authority stops provider I/O before every read attempt.
        def guard():
            self.authorize_read(context, version)

        return guard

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
    def material(self, version, *, read_guard=None):
        reference = self.reference(version)
        original, original_digest, original_created = self.genesis(version.target)
        value = (
            self.vault.material(reference, read_guard=read_guard)
            if read_guard is not None
            else self.vault.material(reference)
        ).get_secret_value()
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

    # The engine uses the same scoped retry fence for its first exact-version bundle read.
    def rotation_material(self, version, context):
        return self.material(version, read_guard=self.guard_reads(context, version))

    # Reconstruct a candidate only from the exact original operation token and private envelope.
    def reconcile_stage(self, old, context, *, wait_if_missing=True):
        reference = self.reference(old.version)
        guard = self.guard_reads(context, old.version)
        options = {"read_guard": guard} if guard is not None else {}
        try:
            found = self.vault.find_version(
                reference.binding, reference.secret_ocid, context.operation_id, **options
            )
            if found is None:
                if wait_if_missing and guard is not None:
                    raise SigningPropagationPending() from None
                return None
            envelope = json.loads(self.vault.material(found, **options).get_secret_value())
            candidate = self._staged_version(old, context, found, envelope)
            if self.reference(candidate) != found:
                raise ValueError("OCI_SIGNING_CANDIDATE_CHANGED")
            # Reuse the exact validated envelope; capability proof happens independently later.
            return candidate
        except SigningPropagationPending:
            raise
        except Exception as error:
            # Only a prior durable dispatch permits queued reconciliation; preflight stays closed.
            if wait_if_missing and guard is not None and signing_propagation_failure(error):
                raise SigningPropagationPending() from None
            raise

    # The engine has already committed a possible-stage marker; a lost response permits lookup only.
    def stage(self, old, context):
        from otm.tenancies.bootstrap_oci import generate_bootstrap_material

        if self.authorize(context, old.version, "stage") is not True:
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        existing = self.reconcile_stage(old, context, wait_if_missing=False)
        if existing is not None:
            return existing
        reference = self.reference(old.version)
        guard = self.guard_reads(context, old.version)
        options = {"read_guard": guard} if guard is not None else {}
        anchor = self.vault.reference(reference.binding, reference.secret_ocid, **options)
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

        with write_retry_authority(before_send):
            staged = self.vault.stage_version(
                anchor,
                SecretStr(json.dumps(payload, separators=(",", ":"))),
                context.operation_id,
                before_send=before_send,
                **({"defer_visibility": True} if guard is not None else {}),
                **options,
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
    def selected(self, material, context, *, candidate_auth_pending=False):
        guard = self.guard_reads(context, material.version)
        actual = self.material(material.version, read_guard=guard)
        if actual != material:
            raise ValueError("OCI_SIGNING_CUSTODY_CHANGED")
        return self._selected_material(
            actual, context, candidate_auth_pending=candidate_auth_pending
        )

    # Locally reject substituted bytes or custody bindings without rereading immutable content.
    def validate_material(self, material):
        self.reference(material.version)
        key = serialization.load_pem_private_key(
            material.private_pem.get_secret_value().encode(), password=None
        )
        public = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        if public_fingerprint(public) != material.version.fingerprint or canonical_public(
            public
        ) != canonical_public(material.public_pem.get_secret_value()):
            raise ValueError("OCI_SIGNING_MATERIAL_CHANGED")

    # Reuse custody-verified bytes within this attempt; only the two access GETs prove readiness.
    def _selected_material(self, material, context, *, candidate_auth_pending=False):
        self.validate_material(material)
        guard = self.guard_reads(context, material.version)
        options = {"read_guard": guard} if guard else {}
        if candidate_auth_pending:
            options["candidate_auth_pending"] = True
        users, request, grants = self.clients(material, context, **options)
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

        # Keep transport retry limited to this exact subject lookup.
        def read_subject():
            return users.client.get_user(
                material.version.target.scim_resource_id,
                attributes=USER_ATTRIBUTES,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ).data

        read_options = {"candidate_auth_pending": True} if candidate_auth_pending else {}
        raw = retry_refresh_read(read_subject, guard, **read_options) if guard else read_subject()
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

    # Use one fresh native-only client after activation; no domain or grant rediscovery is needed.
    def retirement_client(self, authority, context):
        self.validate_material(authority)
        if self.native_client is None:
            raise ValueError("OCI_SIGNING_NATIVE_CLIENT_REQUIRED")
        identity, subject = self.native_client(authority, context)
        target = authority.version.target
        if not isinstance(identity.base_client.signer, oci.signer.Signer) or (
            identity.base_client.signer.api_key
            != "/".join((target.tenancy_ocid, target.provider_ocid, authority.version.fingerprint))
        ):
            raise ValueError("OCI_SIGNING_CLIENT_CHANGED")
        if (subject.user_ocid, subject.scim_id, subject.user_name, subject.scope.domain_ocid) != (
            target.provider_ocid,
            target.scim_resource_id,
            target.user_name,
            target.domain_ocid,
        ):
            raise ValueError("OCI_SIGNING_SUBJECT_CHANGED")
        return identity, subject

    # Complete exact-user key inventory uses the chosen signer's real permissions and pagination.
    def inventory(self, authority, context, *, replacement=None, settling=None):
        if settling in {"retire", "retire_preflight"}:
            identity, subject = self.retirement_client(authority, context)
            # Reuse authenticated enrollment provenance without claiming a new SCIM observation.
            users = SimpleNamespace(identity=identity, client=None, scope=subject.scope)
        else:
            users, subject, _, _ = self.selected(authority, context)
        guard = self.guard_reads(context, authority.version)

        # Recognize only the exact pre-write inventory as a delayed view of the intended change.
        def check(rows):
            exact = {key.fingerprint for key in rows if key.user_id == subject.user_ocid}
            if len(exact) != len(rows) or any(key.lifecycle_state != "ACTIVE" for key in rows):
                return
            old = replacement.old.version.fingerprint
            candidate = replacement.candidate.fingerprint
            if settling == "upload" and exact == {old}:
                raise ValueError("OCI_SIGNING_UPLOAD_PENDING")
            if settling == "retire" and exact == {old, candidate}:
                raise ValueError("OCI_SIGNING_RETIREMENT_PENDING")

        keys = ChildAccessWriter(
            users,
            read_guard=guard,
            candidate_auth_pending=guard is not None and settling in {"retire", "retire_preflight"},
        )._keys(
            subject.user_ocid,
            check_single_page=check if guard is not None and replacement is not None else None,
        )
        if any(key.user_id != subject.user_ocid for key in keys):
            raise ValueError("OCI_SIGNING_INVENTORY_SUBJECT_CHANGED")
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

    # Native preflight precedes DELETE; settlement checks visibility after the dispatch fence.
    def settled_inventory(self, authority, context, replacement, phase):
        return self.inventory(authority, context, replacement=replacement, settling=phase)

    # Existing key material authenticates upload; extra keys and alternate principals are excluded.
    def upload(self, candidate, authority, context):
        sent = False
        try:
            if (
                self.material(
                    candidate.version, read_guard=self.guard_reads(context, candidate.version)
                )
                != candidate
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
            with write_retry_authority(
                lambda: self.authorize(context, candidate.version, "upload")
            ):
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

    # The engine already loaded exact custody material. Two candidate-only GETs authenticate
    # native IAM and the exact domain user without repeating Vault or auditing unchanged grants.
    def probe(self, candidate, context):
        if (
            candidate.version.created_operation_id != context.operation_id
            or candidate.version.generation < 2
            or candidate.version.target.workspace_id != context.workspace_id
        ):
            raise ValueError("OCI_SIGNING_CANDIDATE_CHANGED")
        self._selected_material(
            candidate, context, candidate_auth_pending=self.authorize_read is not None
        )
        return SigningKeyProbe(
            context=context,
            version=candidate.version,
            checked_at=self.clock(),
            complete=True,
            oci_identity=True,
            identity_domain_access=True,
        )

    # Promote only the independently verified operation-owned version, never arbitrary latest.
    # A persisted dispatch permits pointer readback only, including after an unknown update outcome.
    def promote_rotation(self, replacement, *, reconcile_only=False, proof_expires_at=None):
        replacement = SigningKeyReplacement.model_validate(replacement)
        old, version, context = replacement.old, replacement.candidate, replacement.context
        guard = self.guard_reads(context, version)
        if not reconcile_only and guard is not None and proof_expires_at is None:
            raise ValueError("OCI_SIGNING_PROOF_REQUIRED")
        options = {"read_guard": guard} if guard is not None else {}
        candidate = self.reference(version)
        if reconcile_only:
            try:
                current = self.vault.reference(candidate.binding, candidate.secret_ocid, **options)
            except Exception as error:
                if guard is not None and signing_propagation_failure(error):
                    raise SigningPropagationPending() from None
                raise
            if current == candidate:
                return
            original, _, _ = self.genesis(version.target)
            if current != self.reference(old.version) and not (
                old.version.generation == 2 and current == original
            ):
                raise ValueError("OCI_SIGNING_CURRENT_CHANGED")
            raise SigningPropagationPending() from None
        # A sealed stage receipt and the immediately preceding proof identify this exact version.
        # Vault checks its immutable operation name and CURRENT/ETag without rereading its content.
        current = self.reference(old.version)

        # Database authority is rechecked after Vault proof/ETag reads at the one mutation boundary.
        def before_send():
            if self.authorize(context, version, "promote") is not True:
                raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
            # The database authority check can block; enforce the original deadline after it.
            if proof_expires_at is not None and self.clock() >= proof_expires_at:
                raise ValueError("OCI_SIGNING_PROOF_EXPIRED")

        try:
            with write_retry_authority(before_send):
                observed = self.vault.promote(
                    candidate,
                    current,
                    context.operation_id,
                    None,
                    before_send=before_send,
                    confirmed_version=True,
                    legacy_current=self.genesis(version.target)[0]
                    if old.version.generation == 2
                    else None,
                    **(
                        {"read_guard": guard, "defer_visibility": True} if guard is not None else {}
                    ),
                )
        except VaultMutationUncertain:
            # The update may have reached OCI; only another delivery's pointer reads may proceed.
            raise SigningPropagationPending() from None
        if observed != candidate:
            raise ValueError("OCI_SIGNING_CURRENT_CHANGED")

    # Only the exact managed old fingerprint may retire, and only through the replacement signer.
    def retire(self, old, authority, context):
        sent = False
        try:
            SigningKeyReplacement(context=context, old=old, candidate=authority.version)
            if old.provider_key_id != old.version.fingerprint:
                raise ValueError("OCI_SIGNING_RETIREMENT_TARGET_CHANGED")
            identity, _ = self.retirement_client(authority, context)
            if self.authorize(context, old.version, "retire") is not True:
                raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
            require_write_transport(identity)
            sent = True
            with write_retry_authority(lambda: self.authorize(context, old.version, "retire")):
                identity.delete_api_key(
                    old.version.target.provider_ocid,
                    old.version.fingerprint,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            return SigningKeyMutation(effect="known")
        except Exception:
            return SigningKeyMutation(effect="unknown" if sent else "none")
