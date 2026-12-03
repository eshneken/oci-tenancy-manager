"""Public availability probes send one candidate, no identity, and cannot fail open."""

import json
from unittest.mock import Mock

import httpx
import pytest

from otm.providers.name_availability_oci import (
    ENDPOINT,
    SIGNUP_ORIGIN,
    NameAvailabilityUnavailable,
    OracleSignupNameAvailability,
)


# A fixed, credential-free POST accepts only the two qualified response shapes.
@pytest.mark.parametrize("taken", [True, False])
def test_public_name_lookup_is_fixed_and_read_only(taken):
    requests = []

    # Inspect the real httpx request at its transport boundary without contacting a network.
    def reply(request):
        requests.append(request)
        assert str(request.url) == ENDPOINT
        assert request.method == "POST" and request.headers["origin"] == SIGNUP_ORIGIN
        assert json.loads(request.content) == {"name": "synthetic-child"}
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return (
            httpx.Response(409, json={"code": 409, "message": "Cloud account name already exists."})
            if taken
            else httpx.Response(204)
        )

    lookup = OracleSignupNameAvailability(transport=httpx.MockTransport(reply))
    assert lookup.available("synthetic-child") is (not taken)
    assert len(requests) == 1


# Redirects, errors, unexpected bodies and oversized replies cannot authorize a creation attempt.
@pytest.mark.parametrize(
    "case",
    [
        "redirect",
        "auth",
        "server",
        "changed",
        "extra",
        "oversize",
        "nonempty204",
        "timeout",
        "deadline",
        "html",
    ],
)
def test_unqualified_lookup_fails_closed_without_redirect_or_retry(case):
    requests = []

    # Every failure remains inside one fixed request, with no metadata or credential lookup.
    def reply(request):
        requests.append(request)
        if case == "timeout":
            raise httpx.ReadTimeout("not persisted")
        if case == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.example.test"})
        if case == "auth":
            return httpx.Response(403)
        if case == "server":
            return httpx.Response(503)
        if case == "changed":
            return httpx.Response(409, json={"code": 409, "message": "different"})
        if case == "extra":
            return httpx.Response(
                409,
                json={
                    "code": 409,
                    "message": "Cloud account name already exists.",
                    "extra": "ignored?",
                },
            )
        if case == "oversize":
            return httpx.Response(409, content=b"x" * 1025)
        if case == "nonempty204":
            return httpx.Response(204, content=b"unexpected")
        if case == "html":
            return httpx.Response(409, text="<html>unavailable</html>")
        return httpx.Response(204)

    elapsed = Mock(side_effect=[0, 4]) if case == "deadline" else lambda: 0
    lookup = OracleSignupNameAvailability(transport=httpx.MockTransport(reply), elapsed=elapsed)
    with pytest.raises(NameAvailabilityUnavailable, match="^OCI_NAME_CHECK_UNAVAILABLE$"):
        lookup.available("synthetic-child")
    assert len(requests) == 1


# Invalid or unbounded names are rejected locally before any public probe.
@pytest.mark.parametrize("name", [None, "", "Upper", "a\n", "a/b", "x" * 51])
def test_invalid_name_never_reaches_public_endpoint(name):
    transport = Mock()
    with pytest.raises(ValueError, match="VALID_CREATE_NAME_REQUIRED"):
        OracleSignupNameAvailability(transport=transport).available(name)
    transport.handle_request.assert_not_called()
