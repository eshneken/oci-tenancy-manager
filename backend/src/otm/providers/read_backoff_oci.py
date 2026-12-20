"""Bounded propagation retries for explicit read-only verification callbacks, never mutations."""

from math import ceil
from random import SystemRandom
from time import sleep as read_sleep

from oci._vendor.requests.exceptions import ConnectionError as HttpConnectionError
from oci._vendor.requests.exceptions import SSLError, Timeout
from oci.exceptions import ConnectTimeout, ServiceError

# Upper-bound seconds between six attempts; equal jitter uses half-to-full caps (31s max waits).
# Successful checks never wait or add another request.
READ_DELAYS = (1, 2, 4, 8, 16)
uniform = SystemRandom().uniform
OBJECT_PENDING = "object_pending"


# Share the exponential caps and equal jitter, rounded to whole seconds for the durable queue.
# A numeric Retry-After sets a minimum. The caller still enforces its original intent deadline.
def throttle_delay(attempt, error):
    cap = READ_DELAYS[attempt]
    response = error if isinstance(error, ServiceError) else error.__cause__
    headers = getattr(response, "headers", None) or {}
    advertised = next(
        (value for name, value in headers.items() if name.lower() == "retry-after"), None
    )
    minimum = (
        int(advertised)
        if (
            isinstance(advertised, str)
            and advertised.isascii()
            and advertised.isdecimal()
            and len(advertised) <= 8
        )
        else 0
    )
    return max(minimum, ceil(uniform(cap / 2, cap)))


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
    "OCI_SIGNING_UPLOAD_PENDING": "key_pending",
    "OCI_SIGNING_RETIREMENT_PENDING": "key_pending",
    "OCI_RECOVERY_INSTALL_PENDING": "object_pending",
    "OCI_RECOVERY_PERIMETER_PENDING": "object_pending",
    "OCI_RECOVERY_CONSOLE_RETIREMENT_PENDING": OBJECT_PENDING,
    "OCI_RECOVERY_SELECTOR_CLEAR_PENDING": OBJECT_PENDING,
    "OCI_RECOVERY_CONDITION_LINK_PENDING": OBJECT_PENDING,
    "OCI_RECOVERY_CONSOLE_RENAME_PENDING": OBJECT_PENDING,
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
    "OCI_SHARED_COMPARTMENT_CREATING": OBJECT_PENDING,
    "OCI_SHARED_POLICY_PENDING": OBJECT_PENDING,
    "OCI_SHARED_MEMBER_ABSENCE_PENDING": "user_pending",
    "OCI_OWNER_TRANSFER_REVOCATION_PENDING": OBJECT_PENDING,
    "OCI_OWNER_TRANSFER_GRANT_PENDING": OBJECT_PENDING,
    "OCI_IMPORT_RECIPIENT_INVITATION_PENDING": OBJECT_PENDING,
}


# Exact staged absence, candidate-proof 401 or unresolved CURRENT publication may defer.
# A promotion dispatch receipt permits read-only reconciliation, never a repeated pointer update.
# The signal contains no SDK exception, credential, endpoint or response payload.
class SigningPropagationPending(Exception):
    pass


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


# Post-egress signing custody and durable read-only reconciliation share temporary failure classes.
# Denied/masked reads, TLS and binding/content failures must never inherit propagation recovery.
def signing_propagation_failure(error):
    seen, current = set(), error
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        status = getattr(current, "status", None)
        if type(status) is int and 400 <= status <= 599:
            allowed = (
                status in {408, 429}
                or (
                    status == 409
                    and getattr(current, "code", None) in {"IncorrectState", "LockConflict"}
                )
                or 500 <= status <= 599
                and status != 501
            )
            # An explicit denial anywhere in the chain outranks an older transient failure.
            if not allowed:
                return False
        current = current.__cause__ or current.__context__
    return read_failure_details(error)["read_failure"] in {OBJECT_PENDING, "network", "http"}


# Call only GET/list closures bound to exact durable evidence, including unknown write claims.
# Defaults stay short; Vault custody alone opts into its longer bounded propagation window.
# Guards recheck authority/revision before each attempt; no SDK mutation is repeated here.
def retry_read(check, *, pause=None, guard=None, on_retry=None, delays=READ_DELAYS):
    for attempt in range(len(delays) + 1):
        if guard is not None:
            guard()
        try:
            return check()
        except SigningPropagationPending:
            raise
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


# Stable reads stop on denial. Exact acknowledged creates may need time to become visible.
def retry_refresh_read(
    check,
    guard,
    *,
    candidate_auth_pending=False,
    acknowledged_create=False,
    delays=None,
    on_retry=None,
):
    if candidate_auth_pending and guard is None:
        raise ValueError("OCI_CANDIDATE_READ_GUARD_REQUIRED")
    if acknowledged_create and guard is None:
        raise ValueError("OCI_CREATED_READ_GUARD_REQUIRED")

    # Preserve shared throttling/transport handling while stopping on stable access responses.
    def attempt():
        try:
            return check()
        except ServiceError as error:
            # A new exact candidate can reach one IAM endpoint before another accepts its signer.
            if error.status == 401 and candidate_auth_pending:
                raise SigningPropagationPending() from None
            if error.status in {401, 403} or (error.status == 404 and not acknowledged_create):
                raise ValueError("OCI_REFRESH_READ_UNVERIFIED") from None
            raise

    return retry_read(
        attempt,
        guard=guard,
        on_retry=on_retry,
        delays=delays if delays is not None else READ_DELAYS if acknowledged_create else (1, 2, 4),
    )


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
