"""Bounded OCI secret writes with exact custody bindings and explicit uncertain outcomes."""

import base64
import hashlib
import hmac
import logging
import re
from datetime import datetime
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

import oci
from oci._vendor.requests.exceptions import RequestException as HttpRequestException
from pydantic import Field, SecretStr, model_validator

from otm.contracts import Contract, Text
from otm.providers.oci_write_transport import (
    configure_write_transport,
    require_write_transport,
    write_retry_authority,
)
from otm.providers.read_backoff_oci import (
    SigningPropagationPending,
    preflight_read,
    retry_read,
    retry_refresh_read,
    signing_propagation_failure,
)
from otm.secrets.contracts import SecretOcid, VaultReadScope, VaultUnavailable
from otm.secrets.names import TenancySecretName, managed_secret_name
from otm.secrets.vault_oci import MAX_SECRET_BYTES, OciVaultReader

logger = logging.getLogger(__name__)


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
    # Record the SDK exception class at the call boundary before retry or custody wrappers.
    def _metadata(self, binding, secret_id):
        from pydantic import TypeAdapter

        secret_id = TypeAdapter(SecretOcid).validate_python(secret_id)
        try:
            response = self.metadata.get_secret(
                secret_id, retry_strategy=oci.retry.NoneRetryStrategy()
            )
        except Exception as error:
            if binding.purpose == "recovery-password":
                transport = error.__cause__ or error.__context__
                logger.warning(
                    "OCI GetSecret failed for recovery password "
                    "(exception_type=%s, transport_exception_type=%s)",
                    type(error).__name__,
                    type(transport).__name__
                    if isinstance(
                        error, (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout)
                    )
                    and isinstance(transport, HttpRequestException)
                    else None,
                )
            raise
        self._owned(response.data, binding, secret_id=secret_id)
        if response.data.lifecycle_state in {"CREATING", "UPDATING"}:
            raise ValueError("VAULT_SECRET_NOT_READY")
        if response.data.lifecycle_state != "ACTIVE" or not response.headers.get("etag"):
            raise ValueError("VAULT_SECRET_BINDING_CHANGED")
        return response

    # Secret creation retains one generated value and only uses the admitting caller’s retry guard.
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

    # Only scoped staging and reconciliation opt into retries of individual Vault reads.
    def _version_read(self, read, guard, *, binding=None):
        if guard is None:
            return read()
        if binding is not None and binding.purpose == "recovery-password":
            return retry_refresh_read(read, guard)
        return retry_read(read, guard=guard, delays=(1, 2, 4))

    # Resolve CURRENT metadata without reading material, including after an accepted async create.
    def reference(self, binding, secret_id, *, read_guard=None):
        try:
            binding = SecretBinding.model_validate(binding)
            metadata = self._version_read(
                lambda: self._metadata(binding, secret_id), read_guard, binding=binding
            ).data
            return SecretReference(
                binding=binding,
                secret_ocid=secret_id,
                version_number=metadata.current_version_number,
            )
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Credential consumers verify current owned metadata, then read one exact immutable bundle.
    def material(self, reference, *, read_guard=None):
        try:
            reference = SecretReference.model_validate(reference)
            if read_guard is not None:
                self._version_read(
                    lambda: self._metadata(reference.binding, reference.secret_ocid),
                    read_guard,
                    binding=reference.binding,
                )
                return self._version_read(
                    lambda: self.reader._read_bundle(
                        reference.secret_ocid, reference.version_number
                    ),
                    read_guard,
                    binding=reference.binding,
                ).value
            self._metadata(reference.binding, reference.secret_ocid)
            return self.reader._read_bundle(reference.secret_ocid, reference.version_number).value
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Check the expected CURRENT once before reading its exact immutable bundle for repair.
    def current_material(self, reference, *, read_guard):
        reference = SecretReference.model_validate(reference)
        if (
            self.reference(reference.binding, reference.secret_ocid, read_guard=read_guard)
            != reference
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_CURRENT_UNVERIFIED")
        return self._version_read(
            lambda: self.reader._read_bundle(reference.secret_ocid, reference.version_number),
            read_guard,
            binding=reference.binding,
        ).value

    # Reconcile a version by the exact persisted operation token, never by newest or CURRENT.
    def find_version(
        self, binding, secret_id, request_key, *, read_guard=None, wait_for_visibility=False
    ):
        try:
            if not isinstance(request_key, UUID):
                raise ValueError("INVALID_VERSION_TOKEN")
            binding = SecretBinding.model_validate(binding)
            self._version_read(
                lambda: self._metadata(binding, secret_id), read_guard, binding=binding
            )
            versions, tokens, page = [], set(), None
            deadline = self.elapsed() + 30
            for _ in range(100):
                # A complete first page without our acknowledged token may be stale. Each
                # retry reads only that page and never repeats the version creation.
                def read_page(page=page):
                    if self.elapsed() >= deadline:
                        raise ValueError("VAULT_READ_BUDGET_EXCEEDED")
                    observed = self.metadata.list_secret_versions(
                        secret_id,
                        page=page,
                        limit=100,
                        retry_strategy=oci.retry.NoneRetryStrategy(),
                    )
                    if (
                        wait_for_visibility
                        and page is None
                        and not observed.headers.get("opc-next-page")
                        and not any(item.name == str(request_key) for item in observed.data)
                    ):
                        raise ValueError("CREATED_VERSION_NOT_VISIBLE")
                    return observed

                response = self._version_read(read_page, read_guard, binding=binding)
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
    def stage_version(
        self,
        reference,
        value,
        request_key,
        *,
        before_send=None,
        read_guard=None,
        defer_visibility=False,
    ):
        try:
            reference = SecretReference.model_validate(reference)
            if not isinstance(value, SecretStr) or not isinstance(request_key, UUID):
                raise ValueError("INVALID_SECRET_MATERIAL")
            content = value.get_secret_value().encode()
            if not 0 < len(content) <= MAX_SECRET_BYTES or b"\0" in content:
                raise ValueError("INVALID_SECRET_MATERIAL")
            metadata = self._version_read(
                lambda: self._metadata(reference.binding, reference.secret_ocid),
                read_guard,
                binding=reference.binding,
            )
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
            with write_retry_authority(read_guard):
                self.metadata.update_secret(
                    reference.secret_ocid,
                    details,
                    if_match=metadata.headers["etag"],
                    opc_request_id=str(request_key),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            # Acknowledged signing writes are asynchronous: yield before the first readiness GET.
            if defer_visibility and read_guard is not None:
                raise SigningPropagationPending() from None
            # Other callers retain their existing guarded visibility checks.
            options = (
                {"read_guard": read_guard, "wait_for_visibility": not defer_visibility}
                if read_guard is not None
                else {}
            )
            candidate = self.find_version(
                reference.binding, reference.secret_ocid, request_key, **options
            )
            if candidate is None or candidate.version_number <= reference.version_number:
                raise ValueError("STAGED_VERSION_NOT_VISIBLE")
            return candidate
        except SigningPropagationPending:
            raise
        except Exception as error:
            # The original update may already exist: delay exact-token GETs, never send it again.
            if defer_visibility and read_guard is not None and signing_propagation_failure(error):
                raise SigningPropagationPending() from None
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN") from None

    # Promote only a previously staged immutable version after the caller's independent child probe.
    def promote(
        self,
        reference,
        expected_current,
        request_key,
        expected_content_sha256,
        *,
        before_send=None,
        read_guard=None,
        defer_visibility=False,
        confirmed_version=False,
        legacy_current=None,
    ):
        try:
            reference = SecretReference.model_validate(reference)
            expected_current = SecretReference.model_validate(expected_current)
            if (
                reference.binding != expected_current.binding
                or reference.secret_ocid != expected_current.secret_ocid
                or reference.version_number <= expected_current.version_number
            ):
                raise ValueError("PROMOTION_PROOF_CHANGED")
            # Confirmed rotation reuses custody proof; other callers independently prove content.
            if confirmed_version:
                if (
                    read_guard is None
                    or before_send is None
                    or not isinstance(request_key, UUID)
                    or reference.binding.purpose not in {"automation-key", "recovery-password"}
                ):
                    raise ValueError("PROMOTION_PROOF_CHANGED")
                # Rotation already verified the exact envelope and successful child access.
                # The exact version GET below independently checks its immutable operation name.
                created = reference
            elif read_guard is None:
                created = self.created_reference(
                    reference.binding, reference.secret_ocid, request_key, expected_content_sha256
                )
            else:
                created = self.find_version(
                    reference.binding, reference.secret_ocid, request_key, read_guard=read_guard
                )
                if created != reference:
                    raise ValueError("PROMOTION_PROOF_CHANGED")
                digest = hashlib.sha256(
                    self.material(reference, read_guard=read_guard).get_secret_value().encode()
                ).hexdigest()
                if not hmac.compare_digest(digest, expected_content_sha256):
                    raise ValueError("PROMOTION_PROOF_CHANGED")
            if (
                reference.binding != expected_current.binding
                or reference.secret_ocid != expected_current.secret_ocid
                or reference.version_number <= expected_current.version_number
                or created != reference
            ):
                raise ValueError("PROMOTION_PROOF_CHANGED")
            version = self._version_read(
                lambda: self.metadata.get_secret_version(
                    reference.secret_ocid,
                    str(reference.version_number),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ),
                read_guard,
                binding=reference.binding,
            ).data
            if (
                version.secret_id != reference.secret_ocid
                or version.version_number != reference.version_number
                or confirmed_version
                and version.name != str(request_key)
                or version.time_of_deletion is not None
                or not set(version.stages or ()) & {"PENDING", "CURRENT"}
            ):
                raise ValueError("VERSION_BINDING_CHANGED")
            metadata = self._version_read(
                lambda: self._metadata(reference.binding, reference.secret_ocid),
                read_guard,
                binding=reference.binding,
            )
            if metadata.data.current_version_number == reference.version_number:
                return reference
            if metadata.data.current_version_number != expected_current.version_number:
                if (
                    not confirmed_version
                    or legacy_current is None
                    or legacy_current.binding != reference.binding
                    or legacy_current.secret_ocid != reference.secret_ocid
                    or legacy_current.version_number >= expected_current.version_number
                    or metadata.data.current_version_number != legacy_current.version_number
                ):
                    raise ValueError("CURRENT_VERSION_CHANGED")
            self.transport_guard(self.metadata)
            if before_send is not None:
                before_send()
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None
        try:
            with write_retry_authority(read_guard):
                self.metadata.update_secret(
                    reference.secret_ocid,
                    oci.vault.models.UpdateSecretDetails(
                        current_version_number=reference.version_number
                    ),
                    if_match=metadata.headers["etag"],
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            # Acceptance does not prove CURRENT readiness; its durable owner schedules readback.
            if defer_visibility and read_guard is not None:
                raise SigningPropagationPending() from None
            options = {"read_guard": read_guard} if read_guard is not None else {}
            observed = self.reference(reference.binding, reference.secret_ocid, **options)
            if observed != reference:
                if defer_visibility and observed == expected_current:
                    raise SigningPropagationPending() from None
                if read_guard is not None:
                    raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None
                raise ValueError("PROMOTION_NOT_VISIBLE")
            return observed
        except SigningPropagationPending:
            raise
        except VaultUnavailable as error:
            if defer_visibility and read_guard is not None and signing_propagation_failure(error):
                raise SigningPropagationPending() from None
            if read_guard is not None:
                raise
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN") from None
        except oci._vendor.requests.exceptions.SSLError:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None
        except Exception as error:
            # The SDK wraps TLS failures; preserve immediate stop instead of scheduling a wait.
            if read_guard is not None and not signing_propagation_failure(error):
                raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None
            raise VaultMutationUncertain("VAULT_SECRET_WRITE_UNCERTAIN") from None

    # Schedule only an exact deprecated permanent credential version under the owned CURRENT.
    # A missing writer callback means a previous dispatch may have happened: reconcile by GET only.
    def schedule_retired_version(self, retired, previous, current, *, read_guard, before_send):
        if (
            read_guard is None
            or retired.binding.purpose not in {"automation-key", "recovery-password"}
            or retired.binding != previous.binding
            or retired.binding != current.binding
            or retired.secret_ocid != previous.secret_ocid
            or retired.secret_ocid != current.secret_ocid
            or not retired.version_number < previous.version_number < current.version_number
        ):
            raise ValueError("VAULT_RETIREMENT_BINDING_CHANGED")

        # Require a positive deletion timestamp on this exact version, never a missing record.
        def version():
            response = self.metadata.get_secret_version(
                retired.secret_ocid,
                retired.version_number,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            found = response.data
            if (
                found.secret_id != retired.secret_ocid
                or found.version_number != retired.version_number
            ):
                raise ValueError("VAULT_RETIREMENT_BINDING_CHANGED")
            return response

        owned = self._version_read(
            lambda: self._metadata(current.binding, current.secret_ocid),
            read_guard,
            binding=current.binding,
        )
        if owned.data.current_version_number != current.version_number:
            raise ValueError("VAULT_RETIREMENT_CURRENT_CHANGED")
        observed = self._version_read(version, read_guard, binding=retired.binding)
        if set(observed.data.stages or ()) != {"DEPRECATED"}:
            if set(observed.data.stages or ()) == {"PREVIOUS"}:
                raise SigningPropagationPending() from None
            raise ValueError("VAULT_RETIREMENT_STAGE_CHANGED")
        deletion_at = observed.data.time_of_deletion
        if deletion_at is not None:
            # Preserve an existing schedule. New ones use the OCI service's default retention.
            if not isinstance(deletion_at, datetime) or deletion_at.utcoffset() is None:
                raise ValueError("VAULT_RETIREMENT_DATE_INVALID")
            return
        if before_send is None:
            raise SigningPropagationPending() from None
        etag = observed.headers["etag"]
        self.transport_guard(self.metadata)
        before_send()
        try:
            with write_retry_authority(read_guard):
                self.metadata.schedule_secret_version_deletion(
                    retired.secret_ocid,
                    retired.version_number,
                    oci.vault.models.ScheduleSecretVersionDeletionDetails(),
                    if_match=etag,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
        except Exception as error:
            if not signing_propagation_failure(error):
                raise VaultUnavailable("VAULT_RETIREMENT_UNAVAILABLE") from None
            raise SigningPropagationPending() from None
        # Acceptance temporarily makes the parent secret UPDATING. Read back on the native queue.
        raise SigningPropagationPending() from None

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

    # Read exact custody metadata and allow inventory-based absence only after a verified schedule.
    def terminated_secret(self, reference, *, after_due, read_guard):
        reference = SecretReference.model_validate(reference)
        if reference.binding.purpose not in {"automation-key", "recovery-password"}:
            raise ValueError("VAULT_TERMINATION_BINDING_CHANGED")

        # Ownership and lifecycle metadata never require a secret bundle.
        def get():
            try:
                return self.metadata.get_secret(
                    reference.secret_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
                )
            except oci.exceptions.ServiceError as error:
                if error.status == 404 and after_due:
                    return None
                raise

        response = retry_refresh_read(get, read_guard)
        if response is not None:
            self._owned(response.data, reference.binding, secret_id=reference.secret_ocid)
            return response

        # A denied or missing GET alone cannot prove removal from this authorized Vault.
        seen, page = set(), None
        for _ in range(5):
            inventory = retry_refresh_read(
                lambda page=page: self.metadata.list_secrets(
                    compartment_id=self.scope.compartment_ocid,
                    vault_id=self.scope.vault_ocid,
                    name=reference.binding.name,
                    page=page,
                    limit=20,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ),
                read_guard,
            )
            if inventory.status != 200:
                raise ValueError("VAULT_TERMINATION_INVENTORY_INCOMPLETE")
            for item in inventory.data:
                if item.id == reference.secret_ocid:
                    self._owned(item, reference.binding, secret_id=reference.secret_ocid)
                    if item.lifecycle_state == "DELETED":
                        return None
                    raise SigningPropagationPending()
            page = inventory.headers.get("opc-next-page")
            if not page:
                return None
            if page in seen:
                break
            seen.add(page)
        raise ValueError("VAULT_TERMINATION_INVENTORY_INCOMPLETE")

    # Schedule the whole owned secret once using the preflight ETag and an external send fence.
    def schedule_terminated_secret(self, reference, response, deletion_at, *, before_send):
        reference = SecretReference.model_validate(reference)
        self._owned(response.data, reference.binding, secret_id=reference.secret_ocid)
        etag = response.headers.get("etag")
        if (
            reference.binding.purpose not in {"automation-key", "recovery-password"}
            or response.data.lifecycle_state != "ACTIVE"
            or response.data.time_of_deletion is not None
            or not isinstance(etag, str)
            or not etag.strip()
            or etag.strip() == "*"
            or "\r" in etag
            or "\n" in etag
        ):
            raise ValueError("VAULT_TERMINATION_BINDING_CHANGED")
        self.transport_guard(self.metadata)
        before_send()
        try:
            self.metadata.schedule_secret_deletion(
                reference.secret_ocid,
                oci.vault.models.ScheduleSecretDeletionDetails(time_of_deletion=deletion_at),
                if_match=etag,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
        except Exception:
            # The retained fence makes every later delivery read-only for this secret.
            raise VaultMutationUncertain("VAULT_TERMINATION_SCHEDULE_UNCERTAIN") from None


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
