"""Map only the staging private load balancer hop to the pinned public gateway."""

from ipaddress import IPv4Address, ip_network
from urllib.parse import urlsplit

from starlette.responses import JSONResponse


# The gateway terminates TLS and rewrites Host. Client-supplied proxy headers prove neither.
class PrivateIngress:
    # The reservation and trusted subnet come from independently validated deployment inputs.
    def __init__(self, app, *, address, settings):
        ip = IPv4Address(address)
        self.trusted = tuple(ip_network(item) for item in settings.trusted_proxy_cidrs)
        if not ip.is_private or ip.is_loopback or not any(ip in net for net in self.trusted):
            raise ValueError("INVALID_PRIVATE_LISTENER")
        self.app = app
        self.listener = f"{ip}:8080".encode("ascii")
        self.authority = urlsplit(settings.public_origin).netloc.encode("ascii")

    # Keep kubelet probes separate. Require a single exact listener Host and an FLB peer.
    # Preserve Origin verbatim so the inner browser and CSRF checks still apply.
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in {"/health/live", "/health/ready"}:
            await self.app(scope, receive, send)
            return
        headers = scope["headers"]
        try:
            peer = IPv4Address((scope.get("client") or ("",))[0])
        except ValueError:
            peer = None
        if (
            scope["scheme"] != "http"
            or peer is None
            or not any(peer in net for net in self.trusted)
            or [v for k, v in headers if k.lower() == b"host"] != [self.listener]
        ):
            await JSONResponse(
                {"code": "INVALID_REQUEST_ORIGIN"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return
        clean = [
            (k, v)
            for k, v in headers
            if k.lower() not in {b"host", b"forwarded", b"x-real-ip"}
            and not k.lower().startswith(b"x-forwarded-")
        ]
        clean.append((b"host", self.authority))
        await self.app(dict(scope, scheme="https", headers=clean), receive, send)
