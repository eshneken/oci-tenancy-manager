"""Candidate-only preflight against Oracle's public signup availability endpoint."""

import json
import re
from time import monotonic

import httpx

from otm.secrets.names import TENANCY_NAME_PATTERN

ENDPOINT = "https://signup-api.cloud.oracle.com/20200828/validateAccountName"
SIGNUP_ORIGIN = "https://signup.cloud.oracle.com"
MAX_RESPONSE_BYTES = 1024


# An unavailable preflight cannot silently become permission to create OCI resources.
class NameAvailabilityUnavailable(RuntimeError):
    pass


# No OCI credentials, application cookies, email, tokens, caller URL or redirects reach this client.
class OracleSignupNameAvailability:
    # Tests inject transport and clock; the provider destination, Origin and bounds stay fixed.
    def __init__(self, *, transport=None, elapsed=monotonic):
        self.transport, self.elapsed = transport, elapsed

    # One bounded lookup is advisory availability, never a reservation or a create/cleanup receipt.
    def available(self, name):
        if not isinstance(name, str) or re.fullmatch(TENANCY_NAME_PATTERN, name) is None:
            raise ValueError("VALID_CREATE_NAME_REQUIRED")
        deadline = self.elapsed() + 3
        try:
            with httpx.Client(
                transport=self.transport, timeout=1, follow_redirects=False, trust_env=False
            ) as client:
                with client.stream(
                    "POST", ENDPOINT, headers={"Origin": SIGNUP_ORIGIN}, json={"name": name}
                ) as response:
                    if self.elapsed() >= deadline:
                        raise ValueError("NAME_CHECK_DEADLINE")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES or self.elapsed() >= deadline:
                            raise ValueError("NAME_CHECK_RESPONSE_INVALID")
                    if response.status_code == 204 and not body:
                        return True
                    if (
                        response.status_code == 409
                        and response.headers.get("content-type", "").split(";")[0].lower()
                        == "application/json"
                        and json.loads(body)
                        == {"code": 409, "message": "Cloud account name already exists."}
                    ):
                        return False
        except Exception:
            raise NameAvailabilityUnavailable("OCI_NAME_CHECK_UNAVAILABLE") from None
        raise NameAvailabilityUnavailable("OCI_NAME_CHECK_UNAVAILABLE")
