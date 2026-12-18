"""Exercise the exact private listener contract through the real browser boundary."""

from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from otm.auth.http import BrowserBoundaryMiddleware, BrowserSettings
from otm.auth.private_ingress import PrivateIngress

ORIGIN = "https://gateway.example.test"
LISTENER = "10.0.1.7"


# Expose only the synthetic values received by the inner application.
async def echo(scope, receive, send):
    request = Request(scope)
    await JSONResponse(dict(scheme=request.url.scheme, headers=dict(request.headers)))(
        scope, receive, send
    )


# Model the final private hop with a separate, operator-pinned public origin.
def client(peer="10.0.1.4", address=LISTENER):
    app = BrowserBoundaryMiddleware(echo, BrowserSettings(public_origin=ORIGIN))
    settings = SimpleNamespace(public_origin=ORIGIN, trusted_proxy_cidrs=["10.0.1.0/24"])
    return TestClient(
        PrivateIngress(app, address=address, settings=settings),
        base_url=f"http://{LISTENER}:8080",
        client=(peer, 9000),
    )


# Forwarding metadata cannot select the browser authority or satisfy the CSRF rule.
def test_gateway_origin():
    browser = client()
    forged = {
        "forwarded": "host=invalid.example;proto=http",
        "x-forwarded-proto": "https",
        "x-forwarded-host": "invalid.example",
        "x-real-ip": "192.0.2.1",
        "x-otm-request": "1",
    }
    for bad in ({}, {"origin": "https://invalid.example"}):
        assert browser.post("/api", headers={**forged, **bad}).status_code == 403
    result = browser.post("/api", headers={**forged, "origin": ORIGIN})
    assert result.status_code == 200
    data = result.json()
    assert data["scheme"] == "https" and data["headers"]["host"] == "gateway.example.test"
    assert not {"forwarded", "x-forwarded-host", "x-forwarded-proto", "x-real-ip"} & set(
        data["headers"]
    )


# A forged host, a second Host or a worker peer cannot reach protected routes.
def test_gateway_bypass():
    browser = client("10.0.2.4")
    assert browser.get("/login", headers={"x-forwarded-proto": "https"}).status_code == 400
    assert browser.get("/health/live").status_code == 200
    assert client().get("/login", headers={"host": "gateway.example.test"}).status_code == 400
    headers = [("host", f"{LISTENER}:8080")] * 2
    assert client().get("/login", headers=headers).status_code == 400
    assert client("not-an-ip").get("/login").status_code == 400
    with pytest.raises(ValueError, match="INVALID_PRIVATE_LISTENER"):
        client(address="10.0.2.7")
