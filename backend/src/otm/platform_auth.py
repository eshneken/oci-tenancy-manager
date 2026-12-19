"""Explicit platform SDK signing: private named laptop API-key profile or hosted OKE identity."""

import configparser
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

import oci

from otm.providers.oci_write_transport import check_renewed_write
from otm.settings import ApplicationSettings

SERVICE_ACCOUNT_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"


# Keep SDK construction data internal; neither a local key nor its path appears in representations.
@dataclass(frozen=True, slots=True)
class PlatformIdentity:
    client_config: dict = field(repr=False)
    signer: object = field(repr=False)


# Authentication failures contain no config contents, filenames, private keys or raw SDK errors.
class OciAuthenticationUnavailable(RuntimeError):
    pass


# Fail startup instead of serving configured credential material from the public asset tree.
class PublicOciCredentialPath(ValueError):
    pass


# Read bounded private regular files; no relative paths, symlink leaves, FIFOs or shared custody.
def private_text(filename):
    path = Path(filename).expanduser()
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("PRIVATE_OCI_FILE_REQUIRED")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_nlink != 1
            or not 0 < info.st_size <= 65536
        ):
            raise ValueError("PRIVATE_OCI_FILE_REQUIRED")
        content = stream.read(65537)
    if not 0 < len(content) <= 65536:
        raise ValueError("PRIVATE_OCI_FILE_REQUIRED")
    return content.decode("utf-8")


# Parse a private named section without inheriting another profile's credential values.
def api_key_profile(policy):
    parser = configparser.ConfigParser(interpolation=None, default_section="OTM_NO_INHERITANCE")
    parser.read_string(private_text(policy.config_file))
    if parser.defaults() or not parser.has_section(policy.profile):
        raise ValueError("EXPLICIT_OCI_PROFILE_REQUIRED")
    return dict(parser[policy.profile])


# Check each configured profile independently of signer validity or feature availability.
def reject_public_oci_profile(policy, frontend):
    public = frontend.resolve()
    if Path(policy.config_file).expanduser().resolve().is_relative_to(public):
        raise PublicOciCredentialPath("OCI_CREDENTIALS_CANNOT_BE_PUBLIC")
    try:
        key = api_key_profile(policy).get("key_file")
    except (OSError, ValueError, configparser.Error):
        return
    if key and Path(key).expanduser().resolve().is_relative_to(public):
        raise PublicOciCredentialPath("OCI_CREDENTIALS_CANNOT_BE_PUBLIC")


# Require a complete named API-key section; DEFAULT inheritance cannot choose another identity.
def api_key_signer(policy):
    values = api_key_profile(policy)
    required = {"user", "tenancy", "fingerprint", "key_file", "region"}
    if not required <= values.keys() or values.keys() - required - {"pass_phrase"}:
        raise ValueError("COMPLETE_OCI_API_KEY_PROFILE_REQUIRED")
    if (
        values["tenancy"] != policy.tenancy_ocid
        or values["region"] != policy.region
        or re.fullmatch(r"ocid1\.user\.oc[0-9]+\.[a-z0-9.-]{1,220}", values["user"]) is None
        or re.fullmatch(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){15}", values["fingerprint"]) is None
    ):
        raise ValueError("OCI_PROFILE_TARGET_MISMATCH")
    # Pass only explicit signer fields, not profile-controlled endpoints, logging or auth overrides.
    signer = oci.signer.Signer(
        tenancy=values["tenancy"],
        user=values["user"],
        fingerprint=values["fingerprint"].lower(),
        private_key_file_location=None,
        private_key_content=private_text(values["key_file"]),
        pass_phrase=values.get("pass_phrase"),
    )

    return PlatformIdentity(
        {key: values[key] for key in required} | {"fingerprint": values["fingerprint"].lower()},
        signer,
    )


# Present a security-token signer without opting into the SDK's post-401 request replay.
# The OKE delegate owns both the rotating private key and the token, never copied here.
class RenewingWorkloadSigner(oci.auth.signers.SecurityTokenSigner):
    # One lock covers all clients sharing this workload identity, including Vault and mail.
    def __init__(self, delegate):
        self._delegate = delegate
        self._lock = Lock()

    # Expose the current signer key ID for guarded write fingerprints.
    @property
    def api_key(self):
        return self._delegate.api_key

    # The SDK checks its cached lifetime locally and renews only when due. Serialize the
    # check and signing so a concurrent refresh cannot pair a new key with an old token.
    def __call__(self, request, enforce_content_headers=True):
        previous = self.api_key
        contended = self._lock.locked()
        with self._lock:
            try:
                self._delegate.get_security_token()
            except Exception:
                # Raise outside the handler so read backoff cannot follow a chained
                # timeout or 429 and replay the proxy authentication exchange.
                failed = True
            else:
                failed = False
            if failed:
                raise OciAuthenticationUnavailable("OCI_AUTHENTICATION_UNAVAILABLE")
            renewed = previous != self.api_key
            signed = self._delegate(request, enforce_content_headers=enforce_content_headers)
        # Revalidation may itself need signed reads. Never hold the signing lock here.
        if renewed or contended:
            check_renewed_write(getattr(request, "method", None))
        return signed


# Keep one workload signer per composition; never select config files or node instance identity.
def oke_signer(region):
    if (
        region not in oci.regions.REGIONS
        or os.environ.get("OCI_RESOURCE_PRINCIPAL_REGION") != region
    ):
        raise ValueError("OKE_REGION_REQUIRED")
    delegate = oci.auth.signers.get_oke_workload_identity_resource_principal_signer(
        service_account_token_path=SERVICE_ACCOUNT_PATH,
        retry_strategy=oci.retry.NoneRetryStrategy(),
        log_requests=False,
    )
    return RenewingWorkloadSigner(delegate)


# Revalidate the full trusted profile before loading any private file or exchanging an OKE token.
def platform_identity(settings):
    try:
        settings = ApplicationSettings.model_validate(settings)
        if settings.provider_mode != "oci" or settings.oci.region not in oci.regions.REGIONS:
            raise ValueError("EXPLICIT_OCI_CONFIGURATION_REQUIRED")
        if settings.oci.auth_method == "api_key_profile":
            return api_key_signer(settings.oci)
        return PlatformIdentity({"region": settings.oci.region}, oke_signer(settings.oci.region))
    except Exception:
        raise OciAuthenticationUnavailable("OCI_AUTHENTICATION_UNAVAILABLE") from None
