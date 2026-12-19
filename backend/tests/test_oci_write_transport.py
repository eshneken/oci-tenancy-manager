"""Real pinned SDK/session writes never follow redirects or replay malformed response headers."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from oci._vendor.requests import Response
from oci._vendor.requests.adapters import HTTPAdapter
from urllib3.exceptions import HeaderParsingError

from otm.providers import oci_write_transport
from otm.providers.oci_write_transport import (
    HEADER_RETRY_SETTING,
    OciWriteThrottled,
    OciWriteTransportBlocked,
    configure_write_transport,
    observe_write_rejection,
    require_write_transport,
    write_retry_authority,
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
        redirect = (
            isinstance(self.mode, str) and self.mode.startswith("redirect") and len(self.sent) == 1
        )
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
        if self.mode == "throttled":
            response.status_code = 429
            response.headers["Retry-After"] = "3"
            response._content = b'{"code":"TooManyRequests","message":"synthetic throttle"}'
            return response
        if isinstance(self.mode, tuple):
            status = self.mode[len(self.sent) - 1]
            if status != 200:
                response.status_code = status
                response._content = b'{"code":"Rejected","message":"synthetic rejection"}'
                return response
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


# Physical attempts stay inside one admitted dispatch and retain the exact immutable request.
@pytest.mark.parametrize(
    ("statuses", "allowed", "sends", "final_code"),
    [
        ((429, 429, 200), True, 3, None),
        ((429, 412), True, 2, 412),
        ((429, 500), True, 2, 500),
        ((429,) * 6, True, 6, 429),
        ((429,), False, 1, None),
        ((500,), True, 1, 500),
        ((200,), True, 1, None),
    ],
)
def test_dispatch_retries_only_direct_throttle_with_current_authority(
    monkeypatch, statuses, allowed, sends, final_code
):
    client, adapter = real_client(monkeypatch, "success")
    # Script responses below the SDK so 429s are genuine ServiceError instances.
    adapter.mode = statuses
    pause = Mock()
    guard = Mock(return_value=allowed)
    monkeypatch.setattr(oci_write_transport, "sleep", pause)
    monkeypatch.setattr(oci_write_transport, "monotonic", lambda: 0)
    monkeypatch.setattr(oci_write_transport, "throttle_delay", lambda index, error: 2**index)

    # Exercise exact content, compare headers, idempotency and scoped query values.
    def mutation():
        return client.base_client.call_api(
            "/admin/v1/Rules/original",
            "PATCH",
            body="{}",
            query_params={"attributes": "id"},
            header_params={
                "Content-Type": "application/scim+json",
                "If-Match": "original-etag",
                "opc-retry-token": "original-token",
            },
        )

    with write_retry_authority(guard):
        if not allowed:
            with pytest.raises(OciWriteTransportBlocked, match="OCI_WRITE_RETRY_AUTHORITY_CHANGED"):
                mutation()
        elif final_code:
            with pytest.raises(oci.exceptions.ServiceError) as error:
                mutation()
            assert error.value.status == final_code
        else:
            assert mutation().status == 200
    assert len(adapter.requests) == sends
    assert all(
        (request.url, request.body, request.headers["If-Match"], request.headers["opc-retry-token"])
        == (adapter.requests[0].url, adapter.requests[0].body, "original-etag", "original-token")
        for request in adapter.requests
    )
    assert guard.call_count == pause.call_count == sends - int(allowed)


# A nested Vault or signer check cannot move signing promotion past the original proof deadline.
def test_nested_transport_checks_run_before_final_proof_deadline(monkeypatch):
    client, adapter = real_client(monkeypatch, "throttled")
    clock = {"now": 0}
    monkeypatch.setattr(oci_write_transport, "sleep", Mock())

    # Simulate a slow custody check after the service refused the first write.
    def custody():
        clock["now"] = 31

    configure_write_transport(client, retry_guard=custody)
    with pytest.raises(OciWriteTransportBlocked, match="OCI_WRITE_RETRY_AUTHORITY_CHANGED"):
        with write_retry_authority(lambda: clock["now"] < 30):
            with write_retry_authority(lambda: True):
                client.base_client.call_api("/20180608/secrets/original", "PUT", body="{}")
    assert len(adapter.requests) == 1


# Classify generated SDK and raw SCIM write rejections beneath any exception translation.
@pytest.mark.parametrize("raw", [False, True])
def test_transport_classifies_write_throttle_without_replay(monkeypatch, raw):
    client, adapter = real_client(monkeypatch, "throttled")
    configure_write_transport(client)

    # Both generated and raw calls share the configured client's serialized send path.
    def write():
        if raw:
            return client.base_client.call_api(
                "/admin/v1/Rules",
                "PATCH",
                body="{}",
                header_params={"Content-Type": "application/scim+json", "If-Match": "original"},
            )
        return client.create_group(group={"displayName": "synthetic"})

    with pytest.raises(OciWriteThrottled) as rejected:
        with observe_write_rejection("console") as context:
            context.armed = True
            try:
                write()
            except oci.exceptions.ServiceError:
                raise ValueError("synthetic provider translation") from None
    assert rejected.value.phase == "console"
    assert rejected.value.__cause__.headers["Retry-After"] == "3"
    assert len(adapter.requests) == 1

    with pytest.raises(OciWriteTransportBlocked, match="OCI_WRITE_RETRY_TARGET_CHANGED"):
        with observe_write_rejection("console", expected="0" * 64) as context:
            context.armed = True
            write()
    assert len(adapter.requests) == 1

    adapter.mode = "success"
    with observe_write_rejection("console", expected=rejected.value.fingerprint) as context:
        context.armed = True
        write()
    first, successor = adapter.requests
    assert (first.method, first.url, first.body, first.headers.get("If-Match")) == (
        successor.method,
        successor.url,
        successor.body,
        successor.headers.get("If-Match"),
    )


# Throttled reads, authentication and callbacks without a dispatch fence cannot arm writes.
@pytest.mark.parametrize(
    ("path", "method", "armed"),
    [
        ("/admin/v1/Groups", "GET", True),
        ("/admin/v1/Groups/.search", "POST", True),
        ("/admin/v1/PasswordAuthenticator", "POST", True),
        ("/admin/v1/Groups", "POST", False),
    ],
)
def test_transport_leaves_nonmutation_retry_ownership_intact(monkeypatch, path, method, armed):
    client, adapter = real_client(monkeypatch, "throttled")
    with pytest.raises(oci.exceptions.ServiceError, match="TooManyRequests"):
        with observe_write_rejection("console") as context:
            context.armed = armed
            client.base_client.call_api(path, method)
    assert len(adapter.requests) == 1


# A stream can make its initial send but cannot create replay evidence after consuming bytes.
def test_transport_classifies_no_replay_for_streaming_body(monkeypatch):
    from io import BytesIO

    client, adapter = real_client(monkeypatch, "throttled")
    with pytest.raises(oci.exceptions.ServiceError):
        with observe_write_rejection("upload") as context:
            context.armed = True
            client.base_client.call_api(
                "/synthetic/upload",
                "PUT",
                body=BytesIO(b"synthetic"),
                header_params={"Content-Type": "application/octet-stream"},
            )
    assert len(adapter.requests) == 1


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


# A client-only custody guard must still veto a mutation after a slow workload renewal.
def test_renewal_rechecks_client_custody_before_send(monkeypatch):
    from otm.platform_auth import RenewingWorkloadSigner

    client, adapter = real_client(monkeypatch, (200,))
    delegate = Mock(api_key="initial")
    delegate.side_effect = lambda request, enforce_content_headers: request
    delegate.get_security_token.side_effect = lambda: setattr(delegate, "api_key", "new")
    client.base_client.signer = RenewingWorkloadSigner(delegate)
    custody = Mock(side_effect=lambda: delegate.api_key == "initial")
    configure_write_transport(client, retry_guard=custody)
    with pytest.raises(OciWriteTransportBlocked, match="OCI_WRITE_RETRY_AUTHORITY_CHANGED"):
        client.base_client.call_api("/20180608/secrets/original", "PUT", body="{}")
    custody.assert_called_once()
    assert adapter.sent == []
