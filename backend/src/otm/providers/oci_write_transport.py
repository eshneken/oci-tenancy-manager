"""Guard exact OCI write retries and classify direct rejections for durable dispatch owners."""

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic, sleep
from urllib.parse import urlsplit

import oci

from otm.operations.contracts import canonical_hash
from otm.providers.read_backoff_oci import READ_DELAYS, throttle_delay

HEADER_RETRY_SETTING = "OCI_HEADER_PARSING_ERROR_MAX_RETRIES"
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
WRITE_WAIT_BUDGET = sum(READ_DELAYS)
_write_context = ContextVar("otm_oci_write_context", default=None)
_retry_authority = ContextVar("otm_oci_write_retry_authority", default=None)
_logger = logging.getLogger(__name__)


# Failure stops before SDK egress; the dispatch owner classifies its existing claim knowledge.
class OciWriteTransportBlocked(RuntimeError):
    pass


# A dispatch journal can safely open a successor only for the exact directly rejected wire request.
class OciWriteThrottled(RuntimeError):
    # Retain an opaque request fingerprint, never request headers, body or credential data.
    def __init__(self, phase, fingerprint):
        super().__init__("OCI_WRITE_THROTTLED")
        self.phase = phase
        self.fingerprint = fingerprint


# Observe one physical mutation under one durable dispatch attempt.
@dataclass
class _WriteRejection:
    phase: str
    expected: str | None
    armed: bool = False
    writes: int = 0
    rejected: tuple[str, oci.exceptions.ServiceError] | None = None


# Isolate retry evidence to the actual mutation callback, before its receipt verification.
@contextmanager
def observe_write_rejection(phase, expected=None):
    context = _WriteRejection(phase, expected)
    token = _write_context.set(context)
    try:
        yield context
    except Exception:
        if context.writes == 1 and context.rejected is not None:
            fingerprint, rejection = context.rejected
            raise OciWriteThrottled(phase, fingerprint) from rejection
        raise
    finally:
        _write_context.reset(token)


# Bind a read-only, exact-dispatch authority check without moving the original send fence.
@contextmanager
def write_retry_authority(guard):
    parent = _retry_authority.get()

    # Run the enclosing operation's final deadline check after inner provider checks.
    def current():
        return guard() is not False and (parent is None or parent() is not False)

    token = _retry_authority.set(parent if guard is None else current)
    try:
        yield
    finally:
        _retry_authority.reset(token)


# A renewal or signer lock wait may outlive the operation's original authorization.
# Only rerun the pure dispatch check, never the original journal claim or the mutation.
def check_renewed_write(method):
    guard = _retry_authority.get()
    if method in WRITE_METHODS and guard is not None and guard() is False:
        raise OciWriteTransportBlocked("OCI_WRITE_RETRY_AUTHORITY_CHANGED")


# Hash the already serialized request, excluding per-send signatures and diagnostic request IDs.
def _write_fingerprint(request, signer):
    body = request.body
    if isinstance(body, str):
        body = body.encode()
    if body is not None and not isinstance(body, bytes):
        return None
    headers = {name.lower(): value for name, value in request.header_params.items()}
    return canonical_hash(
        {
            "method": request.method,
            "signer": signer.api_key,
            "url": request.url,
            "query": request.query_params,
            "headers": {
                name: headers[name]
                for name in ("if-match", "if-none-match", "opc-retry-token", "content-type")
                if name in headers
            },
            "payload": None if body is None else sha256(body).hexdigest(),
        }
    )


# Retry only the caller's single admitted write, with a fresh pure guard after each 429 wait.
def retry_rejected_write(send, guard=None, *, wait_budget=WRITE_WAIT_BUDGET):
    guard = guard if guard is not None else _retry_authority.get()
    if guard is None:
        return send()
    started = monotonic()
    for attempt in range(len(READ_DELAYS) + 1):
        try:
            return send()
        except oci.exceptions.ServiceError as error:
            if error.status != 429 or attempt == len(READ_DELAYS):
                raise
            delay = throttle_delay(attempt, error)
            if monotonic() - started + delay > wait_budget:
                raise
            _logger.info("OCI write throttled; retrying after %s seconds", delay)
            sleep(delay)
            if guard() is False or monotonic() - started > wait_budget:
                raise OciWriteTransportBlocked("OCI_WRITE_RETRY_AUTHORITY_CHANGED") from error


# Verify that the qualified client and original serialized OCI request still match at egress.
def _send_with_backoff(send, request, args, kwargs, client, guard):
    base = client.base_client
    endpoint = base.endpoint
    immutable = _write_fingerprint(request, base.signer)
    if immutable is None:
        return send(request, *args, **kwargs)

    # The caller retains the original authority and a changed physical request always stops.
    def current():
        require_write_transport(client)
        return (
            guard() is not False
            and base.endpoint == endpoint
            and immutable == _write_fingerprint(request, base.signer)
        )

    return retry_rejected_write(lambda: send(request, *args, **kwargs), current)


# Bind exact response evidence below serialization. Only an explicit authority permits retry.
def _observe_client_requests(client):
    base = client.base_client
    if getattr(base, "_otm_observes_write_rejections", False) is True:
        return
    send = base.request

    # Authentication and SCIM search are POSTs but must retain their original retry policy.
    def dispatch(request, *args, **kwargs):
        if request.method not in WRITE_METHODS or urlsplit(request.url).path.endswith(
            ("/PasswordAuthenticator", "/.search", "/token", "/login", "/authenticate")
        ):
            return send(request, *args, **kwargs)
        with write_retry_authority(base._otm_write_retry_guard):
            return dispatch_write(request, *args, **kwargs)

    # Keep the combined client custody and operation checks active through SDK signing.
    def dispatch_write(request, *args, **kwargs):
        context = _write_context.get()
        if context is None:
            current = _retry_authority.get()
            if current is not None:
                return _send_with_backoff(send, request, args, kwargs, client, current)
            return send(request, *args, **kwargs)
        if not context.armed:
            return send(request, *args, **kwargs)
        context.writes += 1
        fingerprint = _write_fingerprint(request, base.signer)
        if context.expected is not None and (
            context.writes != 1 or context.expected != fingerprint
        ):
            raise OciWriteTransportBlocked("OCI_WRITE_RETRY_TARGET_CHANGED")
        try:
            return send(request, *args, **kwargs)
        except oci.exceptions.ServiceError as error:
            if error.status == 429 and fingerprint is not None:
                context.rejected = fingerprint, error
            raise

    base.request = dispatch
    base._otm_observes_write_rejections = True


# Disable transport replay for clients with their own explicit dispatch, including enrollment.
def harden_write_transport(client):
    client.base_client.session.max_redirects = 0
    require_write_transport(client)
    return client


# Standard OCI workers also observe serialized payloads at the qualified SDK boundary.
def configure_write_transport(client, *, retry_guard=None):
    harden_write_transport(client)
    if (
        retry_guard is not None
        or getattr(client.base_client, "_otm_write_retry_guard", None) is None
    ):
        client.base_client._otm_write_retry_guard = retry_guard
    _observe_client_requests(client)
    return client


# SDK NoneRetryStrategy alone does not disable header-parsing or authentication-refresh replay.
# Recheck the process, exact endpoint adapter, signer and redirect controls immediately before
# writes.
def require_write_transport(client):
    try:
        base = client.base_client
        endpoint = urlsplit(base.endpoint)
        if (
            os.environ.get(HEADER_RETRY_SETTING) != "0"
            or endpoint.scheme != "https"
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
            or base.session.max_redirects != 0
            or base.is_instance_principal_or_resource_principal_signer() is not False
            or base.session.get_adapter(base.endpoint).max_retries.total != 0
            or not isinstance(client.retry_strategy, oci.retry.NoneRetryStrategy)
        ):
            raise ValueError("OCI_SINGLE_SEND_TRANSPORT_REQUIRED")
    except Exception:
        raise OciWriteTransportBlocked("OCI_SINGLE_SEND_TRANSPORT_REQUIRED") from None
