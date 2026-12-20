"""Read-only OCI Vault custody using explicit platform identity; no fallback or cloud writes."""

import base64
import logging

import oci
from pydantic import SecretStr, TypeAdapter

from otm.platform_auth import oke_signer, platform_identity
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.secrets.contracts import SecretOcid, VaultReadScope, VaultSecretValue, VaultUnavailable
from otm.settings import ApplicationSettings

MAX_SECRET_BYTES = 25000
SECRET_ID = TypeAdapter(SecretOcid)


# Report only scheduled retries of a guarded read, never SDK error text or secret identifiers.
def guarded_read(read, guard, operation):
    if guard is None:
        return read()

    attempt = 0

    # Count only retries scheduled by the shared owner for this specific GET.
    def report(detail):
        nonlocal attempt
        attempt += 1
        status = detail.get("http_status")
        reason = f"http_{status}" if type(status) is int else "network"
        logging.getLogger(__name__).warning(
            "vault_read_retry operation=%s retry=%d reason=%s", operation, attempt, reason
        )

    return retry_refresh_read(read, guard, on_retry=report)


# Metadata scope is checked before secret bytes are requested, even if IAM grants are too broad.
class OciVaultReader:
    # Clients are supplied only by trusted server composition or synthetic test fixtures.
    def __init__(self, scope, metadata_client, bundle_client):
        self.scope = VaultReadScope.model_validate(scope)
        self.metadata_client = metadata_client
        self.bundle_client = bundle_client

    # CURRENT is resolved for every read, so rotations never depend on a cached version pointer.
    def current(self, secret_ocid, *, guard=None):
        return self._read(secret_ocid, None, guard=guard)

    # Immutable consumers such as MFA may request only an explicit positive numeric version.
    def version(self, secret_ocid, version_number):
        if type(version_number) is not int or version_number < 1:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE")
        return self._read(secret_ocid, version_number)

    # Reject wrong scope/state/identity/version and malformed or oversized content without logging.
    def _read(self, secret_ocid, version_number, *, guard=None):
        try:
            secret_ocid = SECRET_ID.validate_python(secret_ocid, strict=True)

            # Opt in only at a boundary that owns its retries and can recheck authority.
            def metadata_read():
                return self.metadata_client.get_secret(
                    secret_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
                ).data

            metadata = guarded_read(metadata_read, guard, "GetSecret")
            if (
                metadata.id != secret_ocid
                or metadata.vault_id != self.scope.vault_ocid
                or metadata.compartment_id != self.scope.compartment_ocid
                or metadata.lifecycle_state != "ACTIVE"
            ):
                raise ValueError("VAULT_SCOPE_MISMATCH")
            return self._read_bundle(secret_ocid, version_number, guard=guard)
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None

    # Called only after this reader or the writer verifies exact secret metadata in this attempt.
    # Bundle identity, immutable version and payload validation remain mandatory on every read.
    def _read_bundle(self, secret_ocid, version_number, *, guard=None):
        try:
            selection = (
                {"stage": "CURRENT"}
                if version_number is None
                else {"version_number": version_number}
            )

            # Keep verified metadata on a throttled bundle read. Never repeat a token POST.
            def bundle_read():
                return self.bundle_client.get_secret_bundle(
                    secret_ocid, retry_strategy=oci.retry.NoneRetryStrategy(), **selection
                ).data

            bundle = guarded_read(bundle_read, guard, "GetSecretBundle")
            if (
                bundle.secret_id != secret_ocid
                or type(bundle.version_number) is not int
                or bundle.version_number < 1
                or (version_number is not None and bundle.version_number != version_number)
                or (version_number is None and "CURRENT" not in (bundle.stages or []))
            ):
                raise ValueError("VAULT_VERSION_MISMATCH")
            content = bundle.secret_bundle_content
            if (
                content.content_type != "BASE64"
                or not isinstance(content.content, str)
                or not 0 < len(content.content) <= 4 * ((MAX_SECRET_BYTES + 2) // 3)
            ):
                raise ValueError("VAULT_CONTENT_INVALID")
            raw = base64.b64decode(content.content, validate=True)
            if not 0 < len(raw) <= MAX_SECRET_BYTES or b"\0" in raw:
                raise ValueError("VAULT_CONTENT_INVALID")
            value = raw.decode("utf-8")
            return VaultSecretValue(secret_ocid, bundle.version_number, SecretStr(value))
        except Exception:
            raise VaultUnavailable("VAULT_SECRET_UNAVAILABLE") from None


# One signer is reused by both clients; credentials never come from ~/.oci or instance principals.
# Construction intentionally contacts OKE only when explicitly invoked by hosted composition.
def oke_vault_reader(scope):
    try:
        scope = VaultReadScope.model_validate(scope)
        signer = oke_signer(scope.region)
        options = {
            "signer": signer,
            "timeout": (5, 10),
            "retry_strategy": oci.retry.NoneRetryStrategy(),
            "circuit_breaker_strategy": oci.circuit_breaker.NoCircuitBreakerStrategy(),
        }
        metadata = oci.vault.VaultsClient({"region": scope.region}, **options)
        bundles = oci.secrets.SecretsClient({"region": scope.region}, **options)
        return OciVaultReader(scope, metadata, bundles)
    except Exception:
        raise VaultUnavailable("OKE_VAULT_STARTUP_FAILED") from None


# A configured laptop/hosted identity uses the same reader and guards, never another custody path.
def configured_vault_reader(settings, scope, *, identity=None):
    try:
        settings = ApplicationSettings.model_validate(settings)
        scope = VaultReadScope.model_validate(scope)
        if settings.oci is None or settings.oci.region != scope.region:
            raise ValueError("VAULT_IDENTITY_REGION_MISMATCH")
        identity = platform_identity(settings) if identity is None else identity
        options = {
            "signer": identity.signer,
            "timeout": (5, 10),
            "retry_strategy": oci.retry.NoneRetryStrategy(),
            "circuit_breaker_strategy": oci.circuit_breaker.NoCircuitBreakerStrategy(),
        }
        return OciVaultReader(
            scope,
            oci.vault.VaultsClient(dict(identity.client_config), **options),
            oci.secrets.SecretsClient(dict(identity.client_config), **options),
        )
    except Exception:
        raise VaultUnavailable("CONFIGURED_VAULT_STARTUP_FAILED") from None
