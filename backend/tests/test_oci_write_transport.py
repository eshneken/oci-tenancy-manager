"""Real pinned SDK/session writes never follow redirects or replay malformed response headers."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from oci._vendor.requests import Response
from oci._vendor.requests.adapters import HTTPAdapter
from urllib3.exceptions import HeaderParsingError

from otm.providers.oci_write_transport import (
    HEADER_RETRY_SETTING,
    OciWriteTransportBlocked,
    configure_write_transport,
    require_write_transport,
)
from otm.tenancies.bootstrap_oci import generate_bootstrap_material


# An offline transport records actual SDK/session sends without creating any live resource.
class RecordingAdapter(HTTPAdapter):
    # Select a response failure beneath the SDK and Requests retry boundaries.
    def __init__(self, mode):
        super().__init__(max_retries=0)
        self.mode, self.sent, self.requests = mode, [], []

    # Never contact a network; the real Requests session still handles redirects above this adapter.
    def send(self, request, **kwargs):
        self.sent.append((request.method, request.url))
        self.requests.append(request)
        if self.mode == "headers":
            raise HeaderParsingError(defects=["synthetic"], unparsed_data="synthetic")
        response = Response()
        response.request = request
        response.url = request.url
        redirect = self.mode.startswith("redirect") and len(self.sent) == 1
        response.status_code = (
            (307 if self.mode == "redirect307" else 308)
            if redirect
            else 200
            if request.method == "PATCH"
            else 201
        )
        response.headers.update(
            {"Content-Type": "application/scim+json", "opc-request-id": "synthetic"}
        )
        if redirect:
            response.headers["Location"] = "https://redirect.example.test/capture"
            assert response.is_redirect
        response._content = (
            b'{"id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ocid":"ocid1.group.oc1..synthetic"}'
        )
        return response


# Construct a real non-refreshing signer with memory-only ephemeral RSA material and no private
# path.
def real_client(monkeypatch, mode):
    monkeypatch.setenv(HEADER_RETRY_SETTING, "0")
    material = generate_bootstrap_material()
    signer = oci.signer.Signer(
        tenancy="ocid1.tenancy.oc1..syntheticchild",
        user="ocid1.user.oc1..synthetic",
        fingerprint=":".join(["00"] * 16),
        private_key_file_location=None,
        private_key_content=material.private_pem.get_secret_value(),
    )
    client = oci.identity_domains.IdentityDomainsClient(
        {
            "region": "us-ashburn-1",
            "tenancy": signer.api_key.split("/")[0],
            "user": signer.api_key.split("/")[1],
            "fingerprint": signer.api_key.split("/")[2],
            "key_content": "provided-by-explicit-memory-signer",
        },
        signer=signer,
        service_endpoint="https://idcs-" + "a" * 32 + ".identity.oraclecloud.com",
        retry_strategy=oci.retry.NoneRetryStrategy(),
        log_requests=False,
        timeout=(1, 1),
        circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
    )
    adapter = RecordingAdapter(mode)
    client.base_client.session.mount("https://", adapter)
    return configure_write_transport(client), adapter


# A garbled response or 307/308 yields no receipt and exactly one original signed request.
@pytest.mark.parametrize("mode", ["headers", "redirect307", "redirect308", "success"])
def test_real_sdk_single_send_contract(monkeypatch, mode):
    client, adapter = real_client(monkeypatch, mode)
    before = client.base_client.endpoint
    require_write_transport(client)
    if mode == "success":
        result = client.create_group(
            group={
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                "displayName": "synthetic",
            }
        ).data
        assert result.id == "a" * 32
    else:
        with pytest.raises(oci.exceptions.RequestException):
            client.create_group(
                group={
                    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                    "displayName": "synthetic",
                }
            )
    assert adapter.sent == [("POST", before + "/admin/v1/Groups")]
    assert not any("redirect.example.test" in url for _, url in adapter.sent)


# Dispatch refuses changed SDK/session defaults and refreshing identities rather than silently
# replay.
@pytest.mark.parametrize(
    "damage", ["environment", "redirects", "adapter", "refresh", "retry", "url"]
)
def test_write_guard_fails_closed_before_sdk(monkeypatch, damage):
    client, adapter = real_client(monkeypatch, "success")
    if damage == "environment":
        monkeypatch.delenv(HEADER_RETRY_SETTING)
    elif damage == "redirects":
        client.base_client.session.max_redirects = 30
    elif damage == "adapter":
        adapter.max_retries = NS(total=1)
    elif damage == "refresh":
        client.base_client.is_instance_principal_or_resource_principal_signer = Mock(
            return_value=True
        )
    elif damage == "retry":
        client.retry_strategy = oci.retry.DEFAULT_RETRY_STRATEGY
    else:
        client.base_client.endpoint = "http://unqualified.example.test"
    with pytest.raises(OciWriteTransportBlocked):
        require_write_transport(client)
    assert adapter.sent == []


# The same real SDK/session follows a finite 307/308 when its redirect protection is removed.
@pytest.mark.parametrize("mode", ["redirect307", "redirect308"])
def test_recording_transport_control_actually_follows_redirects(monkeypatch, mode):
    client, adapter = real_client(monkeypatch, mode)
    client.base_client.session.max_redirects = 1
    # Deliberately exercise the unguarded dependency in this offline control, never an app writer.
    result = client.create_group(
        group={
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
            "displayName": "synthetic",
        }
    ).data
    assert result.id == "a" * 32
    assert adapter.sent == [
        ("POST", client.base_client.endpoint + "/admin/v1/Groups"),
        ("POST", "https://redirect.example.test/capture"),
    ]


# Exercise the normal application adapter through the real pinned SDK and signed HTTP session.
# Metadata fixtures isolate unrelated reads; the outbound DELETE must need no interceptor.
@pytest.mark.parametrize("key", ["bootstrap_user", "activation_user"])
@pytest.mark.parametrize("mode", ["success", "redirect307", "redirect308", "headers"])
def test_application_temporary_delete_uses_qualified_force_request(monkeypatch, key, mode):
    from urllib.parse import parse_qs, urlsplit

    from test_onboarding_retirement_oci import retirement_case

    from otm.providers.onboarding_retirement_oci import ChildRetirementBlocked

    c = retirement_case(monkeypatch, key)
    original_client = c.writer.client
    client, adapter = real_client(monkeypatch, mode)
    client.base_client.signer = c.identity.base_client.signer
    client.base_client.endpoint = original_client.base_client.endpoint
    client.get_user = original_client.get_user
    client.list_users = original_client.list_users
    c.writer.client = client
    c.writer.transport_guard = require_write_transport
    if mode == "success":
        c.retirement.retire(c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture)
        c.capture.assert_called_once()
    else:
        with pytest.raises(ChildRetirementBlocked, match="UNKNOWN"):
            c.retirement.retire(
                c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture
            )
        c.capture.assert_not_called()
    c.before.assert_called_once()
    c.reference_guard.assert_called_once()
    assert len(adapter.requests) == 1
    request = adapter.requests[0]
    target = c.proof.bootstrap_scim_id if key == "bootstrap_user" else c.proof.activation_scim_id
    assert request.method == "DELETE"
    assert urlsplit(request.url).path == "/admin/v1/Users/" + target
    assert parse_qs(urlsplit(request.url).query) == {"forceDelete": ["true"]}
    assert "if-match" not in request.headers
    assert c.protected[0].user_ocid in request.headers["authorization"]
    assert not any("redirect.example.test" in url for _, url in adapter.sent)
