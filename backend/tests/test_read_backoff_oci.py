"""Propagation retries are bounded, diagnostic-safe and never inferred from a binding mismatch."""

from unittest.mock import Mock

import pytest
from oci._vendor.requests.exceptions import ConnectionError as HttpConnectionError
from oci._vendor.requests.exceptions import ReadTimeout, SSLError, Timeout
from oci.exceptions import ConnectTimeout, RequestException, ServiceError

from otm.providers import read_backoff_oci
from otm.providers.read_backoff_oci import READ_DELAYS, read_failure_details, retry_read


# Healthy reads return directly, while transport/visibility retries have the exact bounded schedule.
@pytest.mark.parametrize("failures", [0, 1, 3, 5, 6])
def test_read_backoff_success_and_exhaustion(failures):
    check = Mock(side_effect=[TimeoutError()] * failures + ["verified"])
    waits = []
    if failures == 6:
        with pytest.raises(TimeoutError):
            retry_read(check, pause=waits.append)
    else:
        assert retry_read(check, pause=waits.append) == "verified"
    assert waits == list(READ_DELAYS[: min(failures, 5)])
    assert check.call_count == min(failures + 1, 6)


# Only known missing-state errors may retry; changed targets, TLS and unclassified failures stop.
@pytest.mark.parametrize(
    "failure,reason,retries",
    [
        (TimeoutError(), "network", True),
        (ConnectionError(), "network", True),
        (HttpConnectionError(), "network", True),
        (Timeout(), "network", True),
        (ReadTimeout(), "network", True),
        (ConnectTimeout("timed out"), "network", True),
        (ValueError("CHILD_USER_NOT_VISIBLE"), "user_pending", True),
        (SSLError("private TLS detail"), "verification_failed", False),
        (ValueError("CHILD_BOOTSTRAP_MEMBERSHIP_REQUIRED"), "membership_pending", True),
        (ValueError("CHILD_BOOTSTRAP_DOMAIN_ROLE_REQUIRED"), "domain_role_pending", True),
        (ValueError("CHILD_PUBLIC_KEY_NOT_VISIBLE"), "key_pending", True),
        (ValueError("BASELINE_OBJECT_NOT_READY"), "object_pending", True),
        (ValueError("CHILD_USER_READBACK_CHANGED"), "binding_mismatch", False),
        (RuntimeError("private provider body"), "verification_failed", False),
    ],
)
def test_read_failure_classification(failure, reason, retries):
    assert read_failure_details(failure)["read_failure"] == reason
    check, waits = Mock(side_effect=failure), []
    with pytest.raises(type(failure)):
        retry_read(check, pause=waits.append)
    assert check.call_count == (6 if retries else 1)
    assert len(waits) == (5 if retries else 0)


# HTTP metadata survives generic SDK wrappers without leaking their messages or looping on cycles.
@pytest.mark.parametrize(
    "status,retry",
    [
        (401, True),
        (403, True),
        (404, True),
        (408, True),
        (429, True),
        (500, True),
        (503, True),
        (400, False),
        (422, False),
    ],
)
def test_nested_http_errors_and_safe_diagnostics(status, retry):
    inner = RuntimeError("private headers and address")
    inner.status = status
    outer = RuntimeError("private URL")
    outer.__context__ = inner
    inner.__cause__ = outer
    assert read_failure_details(outer) == {
        "read_failure": "http" if retry else "verification_failed",
        "http_status": status,
    }
    check = Mock(side_effect=[outer, "verified"])
    waits = []
    if retry:
        assert retry_read(check, pause=waits.append) == "verified"
        assert waits == [1]
    else:
        with pytest.raises(RuntimeError):
            retry_read(check, pause=waits.append)
        assert waits == []


# A retained identity/content mismatch wins over a stale transient cause in the exception chain.
def test_binding_failure_never_retries_even_with_timeout_context():
    failure = ValueError("BASELINE_BINDING_CHANGED")
    failure.__context__ = TimeoutError()
    check, waits = Mock(side_effect=failure), []
    with pytest.raises(ValueError):
        retry_read(check, pause=waits.append)
    check.assert_called_once()
    assert waits == []


# The pinned SDK wraps its vendored HTTP exceptions; both context and real TLS classes stay typed.
@pytest.mark.parametrize("tls", [False, True])
def test_actual_sdk_request_exception_preserves_network_vs_tls(tls):
    inner = SSLError("private certificate material") if tls else ReadTimeout("private URL")
    outer = RequestException(inner)
    outer.__context__ = inner
    check = Mock(side_effect=[outer, "verified"])
    waits = []
    if tls:
        with pytest.raises(RequestException):
            retry_read(check, pause=waits.append)
        assert waits == []
    else:
        assert retry_read(check, pause=waits.append) == "verified"
        assert waits == [1]


# Optional diagnostics preserve old verified bytes and cannot coexist with a successful handoff.
def test_handoff_diagnostics_are_closed_and_legacy_hashes_stay_stable(monkeypatch):
    from test_setup_oci_policy import approval_case

    from otm.tenancies.handoff_oci_contracts import OciHandoffEvidence

    c = approval_case(monkeypatch)
    raw = c.handoff.model_dump()
    assert "read_failure" not in raw and "http_status" not in raw
    with pytest.raises(ValueError):
        OciHandoffEvidence.model_validate({**raw, "read_failure": "network"})
    blocked = OciHandoffEvidence.model_validate(
        {
            **raw,
            "safe_code": "OCI_HANDOFF_BLOCKED",
            "proof": None,
            "read_failure": "http",
            "http_status": 403,
        }
    )
    assert blocked.model_dump()["http_status"] == 403
    with pytest.raises(ValueError):
        OciHandoffEvidence.model_validate(
            {**blocked.model_dump(), "read_failure": "raw provider URL"}
        )


# Equal jitter spreads concurrent clients while retaining a positive, bounded exponential delay.
def test_retry_waits_use_equal_jitter_bounds(monkeypatch):
    from otm.providers import read_backoff_oci as module

    ranges, waits = [], []

    # Choose a reproducible interior value rather than relying on random production samples.
    def jitter(lower, upper):
        ranges.append((lower, upper))
        return lower + (upper - lower) / 4

    monkeypatch.setattr(module, "uniform", jitter)
    check = Mock(side_effect=[TimeoutError(), TimeoutError(), "verified"])
    assert retry_read(check, pause=waits.append) == "verified"
    assert ranges == [(0.5, 1), (1, 2)] and waits == [0.625, 1.25]


# A read authority failure stops outside the retry handler, regardless of its exception type.
def test_guard_failure_is_never_retried_or_sent():
    check, guard, waits = Mock(), Mock(side_effect=TimeoutError()), []
    with pytest.raises(TimeoutError):
        retry_read(check, guard=guard, pause=waits.append)
    check.assert_not_called()
    guard.assert_called_once()
    assert waits == []


# Only an explicitly supplied per-dispatch gate opts preflight into guarded retries.
def test_plain_preflight_callback_cannot_silently_enable_retries():
    from otm.providers.read_backoff_oci import preflight_read

    check = Mock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        preflight_read(check, Mock())
    check.assert_called_once()


# Read checks and send markers remain independent even though the write callback stays callable.
def test_dispatch_read_gate_keeps_egress_separate():
    from otm.providers.read_backoff_oci import DispatchReadGate, preflight_read

    send, guard = Mock(), Mock()
    gate = DispatchReadGate(send, guard)
    read = Mock(side_effect=[TimeoutError(), "ready"])
    assert preflight_read(read, gate) == "ready"
    assert guard.call_count == 2
    send.assert_not_called()
    gate()
    send.assert_called_once()


# Match documented SDK transport cases without retrying permanent NotImplemented or other conflicts.
@pytest.mark.parametrize(
    "status,code,retries",
    [
        (409, "IncorrectState", True),
        (409, "LockConflict", True),
        (409, "OtherConflict", False),
        (501, "NotImplemented", False),
    ],
)
def test_service_retry_codes_are_explicit(status, code, retries):
    error = RuntimeError("private provider text")
    error.status, error.code = status, code
    check = Mock(side_effect=[error, "ready"])
    if retries:
        assert retry_read(check) == "ready"
    else:
        with pytest.raises(RuntimeError):
            retry_read(check)
        check.assert_called_once()


# Vault custody can wait past a throttle window using the shared helper without retrying a write.
def test_vault_custody_uses_its_explicit_finite_read_schedule():
    from oci.exceptions import ServiceError

    from otm.tenancies.bootstrap_oci import VAULT_READ_DELAYS

    check = Mock(
        side_effect=[ServiceError(429, "TooManyRequests", {}, "synthetic")] * 7 + ["verified"]
    )
    waits = []
    guard = Mock()
    assert (
        retry_read(check, pause=waits.append, guard=guard, delays=VAULT_READ_DELAYS) == "verified"
    )
    assert check.call_count == 8 and guard.call_count == 8
    assert sum(waits) == 127 and waits == list(VAULT_READ_DELAYS)


# Durable delays share every exponential cap and respect OCI's numeric minimum.
@pytest.mark.parametrize(("header", "expected"), [(None, 4), ("12", 12), ("Tuesday", 4)])
def test_durable_throttle_delay(monkeypatch, header, expected):
    choose_cap = Mock(side_effect=lambda minimum, maximum: maximum)
    monkeypatch.setattr(read_backoff_oci, "uniform", choose_cap)
    response = ServiceError(429, "TooManyRequests", {"rEtRy-AfTeR": header}, "synthetic throttle")
    error = RuntimeError()
    error.__cause__ = response
    assert read_backoff_oci.throttle_delay(2, error) == expected
    choose_cap.assert_called_once_with(2, 4)
