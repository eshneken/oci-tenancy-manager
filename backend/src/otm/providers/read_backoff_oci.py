"""Bounded propagation retries for explicit read-only verification callbacks, never mutations."""

from random import SystemRandom
from time import sleep as read_sleep

from oci._vendor.requests.exceptions import ConnectionError as HttpConnectionError
from oci._vendor.requests.exceptions import SSLError, Timeout
from oci.exceptions import ConnectTimeout

# Upper-bound seconds between six attempts; equal jitter uses half-to-full caps (31s max waits).
# Successful checks never wait or add another request.
READ_DELAYS = (1, 2, 4, 8, 16)
uniform = SystemRandom().uniform
OBJECT_PENDING = "object_pending"
# Only these missing-state validations may become visible without changing the intended binding.
PENDING_CODES = {
    "CHILD_BOOTSTRAP_MEMBERSHIP_REQUIRED": "membership_pending",
    "CHILD_BOOTSTRAP_DOMAIN_ROLE_REQUIRED": "domain_role_pending",
    "CHILD_PUBLIC_KEY_NOT_VISIBLE": "key_pending",
    "BASELINE_OBJECT_NOT_READY": "object_pending",
    "CHILD_USER_NOT_VISIBLE": "user_pending",
    "VAULT_SECRET_NOT_VISIBLE": OBJECT_PENDING,
    "VAULT_SECRET_NOT_READY": OBJECT_PENDING,
    "CREATED_VERSION_NOT_VISIBLE": "object_pending",
    "OCI_RECOVERY_INSTALL_PENDING": "object_pending",
    "CHILD_CONSOLE_ASSIGNMENT_NOT_VISIBLE": "object_pending",
    "OCI_TEMPORARY_USER_ABSENCE_PENDING": "user_pending",
    "OCI_TEMPORARY_KEY_ABSENCE_PENDING": "key_pending",
    "BOOTSTRAP_RETIREMENT_PENDING": "object_pending",
    "CHILD_CONSOLE_OWNER_REMOVAL_PENDING": "object_pending",
    "CHILD_CONSOLE_OWNER_NOT_VISIBLE": "object_pending",
    "CHILD_ADMINISTRATOR_TARGET_NOT_VISIBLE": "object_pending",
    "CHILD_HOME_NOT_READY": "object_pending",
    "CHILD_DEFAULT_DOMAIN_NOT_READY": "object_pending",
    "CREATED_CHILD_NOT_VISIBLE": "object_pending",
}


# Inspect chained SDK errors without retaining messages, addresses, URLs or request headers.
# An explicit binding/content/input failure takes precedence over an older transient exception.
def read_failure_details(error):
    seen, reason, status = set(), "verification_failed", None
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, SSLError):
            return {"read_failure": "verification_failed"}
        if isinstance(error, ValueError):
            pending = PENDING_CODES.get(str(error))
            if pending is None:
                return {"read_failure": "binding_mismatch"}
            reason = pending
        candidate = getattr(error, "status", None)
        if type(candidate) is int and 400 <= candidate <= 599:
            status = candidate
            if (
                candidate in {401, 403, 404, 408, 429}
                or candidate == 409
                and getattr(error, "code", None) in {"IncorrectState", "LockConflict"}
                or candidate >= 500
                and candidate != 501
            ):
                reason = "http"
            else:
                return {"read_failure": "verification_failed", "http_status": candidate}
        if isinstance(
            error, (TimeoutError, ConnectionError, HttpConnectionError, Timeout, ConnectTimeout)
        ):
            reason = "network"
        error = error.__cause__ or error.__context__
    return {"read_failure": reason, **({"http_status": status} if status is not None else {})}


# Call only GET/list closures bound to exact durable evidence, including unknown write claims.
# Defaults stay short; Vault custody alone opts into its longer bounded propagation window.
# Guards recheck authority/revision before each attempt; no SDK mutation is repeated here.
def retry_read(check, *, pause=None, guard=None, on_retry=None, delays=READ_DELAYS):
    for attempt in range(len(delays) + 1):
        if guard is not None:
            guard()
        try:
            return check()
        except Exception as error:
            detail = read_failure_details(error)
            if attempt == len(delays) or detail["read_failure"] in {
                "verification_failed",
                "binding_mismatch",
            }:
                raise
            if on_retry is not None:
                on_retry(detail)
            # Equal jitter keeps a positive wait and spreads concurrent retrying operations.
            cap = delays[attempt]
            (pause or read_sleep)(uniform(cap / 2, cap))


# Preserve the final one-send callback while exposing a separate pure authority check for reads.
# This object is private to one claimed dispatch and carries no retry or operation journal.
class DispatchReadGate:
    # Both callbacks are bound by the durable kernel to the exact plan, attempt and revision.
    def __init__(self, send, check_read):
        self.send, self.check_read = send, check_read

    # Only the actual mutation boundary may mark the request as having reached egress.
    def __call__(self):
        return self.send()


# Opt in only with the kernel's explicit gate; mocks/plain standalone callbacks stay single-pass.
def preflight_read(check, gate):
    if not isinstance(gate, DispatchReadGate):
        return check()
    return retry_read(check, guard=gate.check_read)
