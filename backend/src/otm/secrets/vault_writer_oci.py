"""Bounded OCI secret writes with exact custody bindings and explicit uncertain outcomes."""

import base64
import hashlib
import hmac
import re
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

import oci
from pydantic import Field, SecretStr, model_validator

from otm.contracts import Contract, Text
from otm.providers.oci_write_transport import configure_write_transport, require_write_transport
from otm.providers.read_backoff_oci import preflight_read
from otm.secrets.contracts import SecretOcid, VaultReadScope, VaultUnavailable
from otm.secrets.names import TenancySecretName, managed_secret_name
from otm.secrets.vault_oci import MAX_SECRET_BYTES, OciVaultReader


# Encryption authority is an exact existing software key in the application custody Vault.
class VaultWriteScope(VaultReadScope):
    # Exact symmetric encryption key OCID; this adapter never creates or rotates the master key.
    key_ocid: Annotated[str, Field(pattern=r"^ocid1\.key\.oc[0-9]+\.[a-z0-9.-]{1,220}$")]


# Names and ownership markers derive only from nonsecret application identity, never employee data.
class SecretBinding(Contract):
    workspace_id: Text
    credential_id: UUID
    purpose: Literal["bootstrap-key", "automation-key", "recovery-password"]
    # Frozen approved OCI tenancy name for new allocations; omission preserves historical JSON.
    tenancy_name: TenancySecretName | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # New bootstrap allocations include a stable 12-hex attempt suffix; old locators stay fixed.
    name_version: Literal[2] | None = Field(default=None, exclude_if=lambda value: value is None)

    # Only temporary bootstrap allocations can select the new attempt-specific naming mode.
    @model_validator(mode="after")
    def naming_mode(self):
        if self.name_version is not None and (
            self.purpose != "bootstrap-key" or self.tenancy_name is None
        ):
            raise ValueError("VAULT_SECRET_NAME_MODE_INVALID")
        return self

    # New allocations are inspectable; every historical binding retains its exact locator.
    @property
    def name(self):
        if self.tenancy_name is not None:
            readable = managed_secret_name(
                self.credential_id, self.purpose, tenancy_name=self.tenancy_name
            )
            return (
                readable + "-" + self.credential_id.hex[:12] if self.name_version == 2 else readable
            )
        return "otm-" + self.purpose + "-" + self.marker[:32]

    # Keep the original ownership marker independent of descriptive naming versions.
    @property
    def marker(self):
        return hashlib.sha256(
            self.model_dump_json(exclude={"tenancy_name", "name_version"}).encode()
        ).hexdigest()


# Only this nonsecret locator is eligible for database, job and audit serialization.
class SecretReference(Contract):
    binding: SecretBinding
    secret_ocid: SecretOcid
    version_number: Annotated[int, Field(ge=1)]


# A sent mutation may have succeeded; the worker must reconcile instead of replaying a new value.
class VaultMutationUncertain(RuntimeError):
    pass


# Caller-owned durable dispatch fences are required; this adapter never retries or generates values.
class OciVaultWriter:
    # Share explicitly configured clients, exact scope and the same guarded read implementation.
    def __init__(
        self,
        scope,
        metadata_client,
        bundle_client,
        *,
        elapsed=monotonic,
        transport_guard=require_write_transport,
    ):
        self.elapsed = elapsed
        self.scope = VaultWriteScope.model_validate(scope)
        self.metadata, self.bundles = metadata_client, bundle_client
        self.transport_guard = transport_guard
        self.reader = OciVaultReader(
            VaultReadScope.model_validate(self.scope.model_dump(exclude={"key_ocid"})),
            metadata_client,
            bundle_client,
        )

    # Refuse another Vault, compartment, key or binding even when IAM permits a wider target.
    def _owned(self, value, binding, *, secret_id=None):
        if (
            value.vault_id != self.scope.vault_ocid
            or value.compartment_id != self.scope.compartment_ocid
            or value.key_id != self.scope.key_ocid
            or value.secret_name != binding.name
            or (value.freeform_tags or {}).get("otm-binding") != binding.marker
            or (secret_id is not None and value.id != secret_id)
        ):
            raise ValueError("VAULT_SECRET_BINDING_CHANGED")
        return value

    # Complete name-filtered discovery is read-only and never adopts a same-name foreign secret.
    def find(self, binding, request_key, expected_content_sha256):
        try:
            binding = SecretBinding.model_validate(binding)
            found, seen, page = [], set(), None
            deadline = self.elapsed() + 30
            for _ in range(100):
                if self.elapsed() >= deadline:
                    raise ValueError("VAULT_READ_BUDGET_EXCEEDED")
                response = self.metadata.list_secrets(
                    compartment_id=self.scope.compartment_ocid,
                    vault_id=self.scope.vault_ocid,
                    name=binding.name,
                    page=page,
                    limit=100,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
                if self.elapsed() >= deadline:
                    raise ValueError("VAULT_READ_BUDGET_EXCEEDED")
                found.extend(response.data)
                if len(found) > 1:
                    raise ValueError("AMBIGUOUS_SECRET")
                page = response.headers.get("opc-next-page")
                if not page:
                    break
                if page in seen:
                    raise ValueError("INCOMPLETE_SECRET_INVENTORY")
                seen.add(page)
            else:
                raise ValueError("INCOMPLETE_SECRET_INVENTORY")
            if not found:
                return None
            secret_id = found[0].id
            return self.created_reference(binding, secret_id, request_key, expected_content_sha256)
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Read metadata independently before reading bytes or applying a conditional write.
    def _metadata(self, binding, secret_id):
        from pydantic import TypeAdapter

        secret_id = TypeAdapter(SecretOcid).validate_python(secret_id)
        response = self.metadata.get_secret(secret_id, retry_strategy=oci.retry.NoneRetryStrategy())
        self._owned(response.data, binding, secret_id=secret_id)
        if response.data.lifecycle_state in {"CREATING", "UPDATING"}:
            raise ValueError("VAULT_SECRET_NOT_READY")
        if response.data.lifecycle_state != "ACTIVE" or not response.headers.get("etag"):
            raise ValueError("VAULT_SECRET_BINDING_CHANGED")
        return response

    # Creating a secret accepts one already generated value; no retries or name-based overwrites.
    def create(self, binding, value, request_key):
        try:
            binding = SecretBinding.model_validate(binding)
            if binding.tenancy_name is None:
                raise ValueError("VAULT_SECRET_TENANCY_NAME_REQUIRED")
            if not isinstance(value, SecretStr) or not isinstance(request_key, UUID):
                raise ValueError("INVALID_SECRET_MATERIAL")
            content = value.get_secret_value().encode()
            if not 0 < len(content) <= MAX_SECRET_BYTES or b"\0" in content:
                raise ValueError("INVALID_SECRET_MATERIAL")
            details = oci.vault.models.CreateSecretDetails(
                compartment_id=self.scope.compartment_ocid,
                vault_id=self.scope.vault_ocid,
                key_id=self.scope.key_ocid,
                secret_name=binding.name,
                description="Application managed credential",
                freeform_tags={"otm-binding": binding.marker},
                secret_content=oci.vault.models.Base64SecretContentDetails(
                    content=base64.b64encode(content).decode(),
                    name=str(request_key),
                    stage="CURRENT",
                ),
            )
            self.transport_guard(self.metadata)
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_INPUT_INVALID") from None
        try:
            response = self.metadata.create_secret(
                details,
                opc_retry_token=str(request_key),
                opc_request_id=str(request_key),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            self._owned(response.data, binding)
            return self.created_reference(
                binding, response.data.id, request_key, hashlib.sha256(content).hexdigest()
            )
        except Exception:
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN") from None

    # A recovered creation must prove its request-named immutable version and retained commitment.
    def created_reference(self, binding, secret_id, request_key, expected_content_sha256):
        try:
            if (
                not isinstance(expected_content_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_content_sha256) is None
            ):
                raise ValueError("MATERIAL_COMMITMENT_REQUIRED")
            reference = self.find_version(binding, secret_id, request_key)
            if reference is None:
                raise ValueError("CREATED_VERSION_NOT_VISIBLE")
            digest = hashlib.sha256(
                self.material(reference).get_secret_value().encode()
            ).hexdigest()
            if not hmac.compare_digest(digest, expected_content_sha256):
                raise ValueError("MATERIAL_COMMITMENT_CHANGED")
            return reference
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Resolve CURRENT metadata without reading material, including after an accepted async create.
    def reference(self, binding, secret_id):
        try:
            binding = SecretBinding.model_validate(binding)
            metadata = self._metadata(binding, secret_id).data
            return SecretReference(
                binding=binding,
                secret_ocid=secret_id,
                version_number=metadata.current_version_number,
            )
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Credential consumers verify current owned metadata, then read one exact immutable bundle.
    def material(self, reference):
        try:
            reference = SecretReference.model_validate(reference)
            self._metadata(reference.binding, reference.secret_ocid)
            return self.reader._read_bundle(reference.secret_ocid, reference.version_number).value
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Reconcile a version by the exact persisted operation token, never by newest or CURRENT.
    def find_version(self, binding, secret_id, request_key):
        try:
            if not isinstance(request_key, UUID):
                raise ValueError("INVALID_VERSION_TOKEN")
            binding = SecretBinding.model_validate(binding)
            self._metadata(binding, secret_id)
            versions, tokens, page = [], set(), None
            deadline = self.elapsed() + 30
            for _ in range(100):
                if self.elapsed() >= deadline:
                    raise ValueError("VAULT_READ_BUDGET_EXCEEDED")
                response = self.metadata.list_secret_versions(
                    secret_id,
                    page=page,
                    limit=100,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
                if self.elapsed() >= deadline:
                    raise ValueError("VAULT_READ_BUDGET_EXCEEDED")
                versions.extend(response.data)
                if len(versions) > 1024:
                    raise ValueError("VERSION_INVENTORY_LIMIT")
                page = response.headers.get("opc-next-page")
                if not page:
                    break
                if page in tokens:
                    raise ValueError("INCOMPLETE_VERSION_INVENTORY")
                tokens.add(page)
            else:
                raise ValueError("INCOMPLETE_VERSION_INVENTORY")
            if len({item.version_number for item in versions}) != len(versions):
                raise ValueError("AMBIGUOUS_VERSION_INVENTORY")
            matched = [item for item in versions if item.name == str(request_key)]
            if not matched:
                return None
            if (
                len(matched) != 1
                or matched[0].secret_id != secret_id
                or matched[0].time_of_deletion is not None
            ):
                raise ValueError("VERSION_BINDING_CHANGED")
            return SecretReference(
                binding=binding, secret_ocid=secret_id, version_number=matched[0].version_number
            )
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Stage one replacement under a conditional metadata revision; do not switch current authority.
    def stage_version(self, reference, value, request_key, *, before_send=None):
        try:
            reference = SecretReference.model_validate(reference)
            if not isinstance(value, SecretStr) or not isinstance(request_key, UUID):
                raise ValueError("INVALID_SECRET_MATERIAL")
            content = value.get_secret_value().encode()
            if not 0 < len(content) <= MAX_SECRET_BYTES or b"\0" in content:
                raise ValueError("INVALID_SECRET_MATERIAL")
            metadata = self._metadata(reference.binding, reference.secret_ocid)
            if metadata.data.current_version_number != reference.version_number:
                raise ValueError("CURRENT_VERSION_CHANGED")
            details = oci.vault.models.UpdateSecretDetails(
                secret_content=oci.vault.models.Base64SecretContentDetails(
                    content=base64.b64encode(content).decode(),
                    name=str(request_key),
                    stage="PENDING",
                ),
            )
            self.transport_guard(self.metadata)
            if before_send is not None:
                before_send()
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_INPUT_INVALID") from None
        try:
            self.metadata.update_secret(
                reference.secret_ocid,
                details,
                if_match=metadata.headers["etag"],
                opc_request_id=str(request_key),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            candidate = self.find_version(reference.binding, reference.secret_ocid, request_key)
            if candidate is None or candidate.version_number <= reference.version_number:
                raise ValueError("STAGED_VERSION_NOT_VISIBLE")
            return candidate
        except Exception:
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN") from None

    # Promote only a previously staged immutable version after the caller's independent child probe.
    def promote(
        self, reference, expected_current, request_key, expected_content_sha256, *, before_send=None
    ):
        try:
            reference = SecretReference.model_validate(reference)
            expected_current = SecretReference.model_validate(expected_current)
            if (
                reference.binding != expected_current.binding
                or reference.secret_ocid != expected_current.secret_ocid
                or reference.version_number <= expected_current.version_number
                or self.created_reference(
                    reference.binding, reference.secret_ocid, request_key, expected_content_sha256
                )
                != reference
            ):
                raise ValueError("PROMOTION_PROOF_CHANGED")
            version = self.metadata.get_secret_version(
                reference.secret_ocid,
                str(reference.version_number),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ).data
            if (
                version.secret_id != reference.secret_ocid
                or version.version_number != reference.version_number
                or version.time_of_deletion is not None
                or not set(version.stages or ()) & {"PENDING", "CURRENT"}
            ):
                raise ValueError("VERSION_BINDING_CHANGED")
            metadata = self._metadata(reference.binding, reference.secret_ocid)
            if metadata.data.current_version_number == reference.version_number:
                return reference
            if metadata.data.current_version_number != expected_current.version_number:
                raise ValueError("CURRENT_VERSION_CHANGED")
            self.transport_guard(self.metadata)
            if before_send is not None:
                before_send()
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None
        try:
            self.metadata.update_secret(
                reference.secret_ocid,
                oci.vault.models.UpdateSecretDetails(
                    current_version_number=reference.version_number
                ),
                if_match=metadata.headers["etag"],
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            observed = self.reference(reference.binding, reference.secret_ocid)
            if observed != reference:
                raise ValueError("PROMOTION_NOT_VISIBLE")
            return observed
        except Exception:
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN") from None

    # Retire only temporary bootstrap custody, with explicit consent and OCI's delayed deletion.
    def retire_bootstrap(
        self,
        reference,
        deletion_at,
        clock,
        *,
        confirmed=False,
        before_send=None,
        capture_receipt=None,
    ):
        from datetime import timedelta

        from pydantic import TypeAdapter

        from otm.contracts import UtcInstant

        try:
            reference = SecretReference.model_validate(reference)
            deletion_at = TypeAdapter(UtcInstant).validate_python(deletion_at)
            now = TypeAdapter(UtcInstant).validate_python(clock())
            if (
                not confirmed
                or reference.binding.purpose != "bootstrap-key"
                or not now + timedelta(days=7) <= deletion_at <= now + timedelta(days=30)
            ):
                raise ValueError("BOOTSTRAP_RETIREMENT_NOT_AUTHORIZED")
            metadata = preflight_read(
                lambda: self._metadata(reference.binding, reference.secret_ocid), before_send
            )
            if metadata.data.current_version_number != reference.version_number:
                raise ValueError("CURRENT_VERSION_CHANGED")
            self.transport_guard(self.metadata)
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_RETIREMENT_BLOCKED") from None
        try:
            if before_send is not None:
                before_send()
            self.metadata.schedule_secret_deletion(
                reference.secret_ocid,
                oci.vault.models.ScheduleSecretDeletionDetails(time_of_deletion=deletion_at),
                if_match=metadata.headers["etag"],
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            if capture_receipt is not None:
                capture_receipt()
                return
            self.retired_bootstrap(reference, deletion_at)
        except Exception:
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN") from None

    # Scheduling acknowledgement is separate from a fresh exact-secret delayed-deletion read.
    def retired_bootstrap(self, reference, deletion_at):
        try:
            reference = SecretReference.model_validate(reference)
            if reference.binding.purpose != "bootstrap-key":
                raise ValueError("BOOTSTRAP_RETIREMENT_NOT_AUTHORIZED")
            observed = self.metadata.get_secret(
                reference.secret_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
            self._owned(observed, reference.binding, secret_id=reference.secret_ocid)
            # Live OCI readback truncates this field to milliseconds. Preserve the original
            # receipt and accept only that exact representation, never a tolerance window.
            accepted_times = {
                deletion_at,
                deletion_at.replace(microsecond=deletion_at.microsecond // 1000 * 1000),
            }
            if observed.current_version_number != reference.version_number:
                raise ValueError("CURRENT_VERSION_CHANGED")
            if observed.time_of_deletion is None and observed.lifecycle_state in {
                "ACTIVE",
                "UPDATING",
                "SCHEDULING_DELETION",
                "PENDING_DELETION",
            }:
                raise ValueError("BOOTSTRAP_RETIREMENT_PENDING")
            # An acknowledged time can appear before PENDING_DELETION becomes visible. Retry only
            # metadata reads of this exact owned version/time; this never verifies completion.
            if (
                observed.lifecycle_state in {"SCHEDULING_DELETION", "UPDATING"}
                and observed.time_of_deletion in accepted_times
            ):
                raise ValueError("BOOTSTRAP_RETIREMENT_PENDING")
            if (
                observed.lifecycle_state != "PENDING_DELETION"
                or observed.time_of_deletion not in accepted_times
                or observed.current_version_number != reference.version_number
            ):
                raise ValueError("BOOTSTRAP_RETIREMENT_NOT_VISIBLE")
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_RETIREMENT_UNVERIFIED") from None


# Laptop custody uses a qualified single-send API-key transport. Automatic 401 refresh is blocked;
# other hosted write paths still require independent qualification.
def configured_vault_writer(settings, scope, *, identity=None):
    from otm.platform_auth import platform_identity
    from otm.settings import ApplicationSettings

    try:
        settings = ApplicationSettings.model_validate(settings)
        scope = VaultWriteScope.model_validate(scope)
        if settings.oci is None or settings.oci.region != scope.region:
            raise ValueError("VAULT_REGION_MISMATCH")
        identity = platform_identity(settings) if identity is None else identity
        options = {
            "signer": identity.signer,
            "timeout": (5, 10),
            "retry_strategy": oci.retry.NoneRetryStrategy(),
            "log_requests": False,
            "circuit_breaker_strategy": oci.circuit_breaker.NoCircuitBreakerStrategy(),
        }
        return OciVaultWriter(
            scope,
            configure_write_transport(
                oci.vault.VaultsClient(dict(identity.client_config), **options)
            ),
            oci.secrets.SecretsClient(dict(identity.client_config), **options),
        )
    except Exception:
        raise VaultUnavailable("CONFIGURED_VAULT_STARTUP_FAILED") from None
