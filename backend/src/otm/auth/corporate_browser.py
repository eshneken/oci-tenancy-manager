"""Browser-bound single-use Oracle SSO attempts for laptop and hosted deployments."""

import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic

import httpx
import jwt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Request
from oci._vendor.requests import exceptions as transport_errors
from oci.exceptions import ServiceError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse, RedirectResponse

from otm.auth.corporate_enrollment import EnrollmentTarget
from otm.auth.corporate_exchange import ExchangeFailure, ExchangeStage, OracleCodeExchange
from otm.auth.corporate_oidc import (
    CALLBACK_PATH,
    START_PATH,
    OidcAttemptMaterial,
    OracleOidcBinding,
)
from otm.auth.http import COOKIE_NAME
from otm.platform_auth import OciAuthenticationUnavailable
from otm.storage.corporate_sessions import SqlCorporateSessions

LAPTOP_PILOT_ORIGIN = "https://127.0.0.1:8445"
ATTEMPT_COOKIE = "__Host-otm_oidc_attempt"
ATTEMPT_TTL = 300
ATTEMPT_LIMIT = 128
CORRELATION = re.compile(r"[A-Za-z0-9_-]{43}\Z")


# Keep the PKCE material private and the browser binding in a separate digest.
@dataclass(frozen=True, repr=False)
class PendingAttempt:
    material: OidcAttemptMaterial
    browser_hash: bytes = field(repr=False)
    expires: float


# Bound pending state to one local server process. Hosted replicas need shared atomic storage.
class LaptopOidcAttempts:
    # Use a monotonic clock so the local expiry cannot be extended by a wall-clock adjustment.
    def __init__(self, clock=monotonic):
        self.clock, self.lock = clock, Lock()
        self.pending: dict[str, PendingAttempt] = {}

    # Reject pressure before replacing an unexpired attempt from another browser.
    def begin(self):
        material = OidcAttemptMaterial.generate()
        browser = secrets.token_urlsafe(32)
        with self.lock:
            now = self.clock()
            self.pending = {state: row for state, row in self.pending.items() if row.expires > now}
            if len(self.pending) >= ATTEMPT_LIMIT:
                raise ValueError("OIDC_ATTEMPTS_BUSY")
            self.pending[material.state] = PendingAttempt(
                material, hashlib.sha256(browser.encode()).digest(), now + ATTEMPT_TTL
            )
        return material, browser

    # Consume only the matching browser's valid attempt under one lock, before token exchange.
    def consume(self, state, browser):
        if not CORRELATION.fullmatch(state) or not CORRELATION.fullmatch(browser):
            raise ValueError("OIDC_ATTEMPT_INVALID")
        with self.lock:
            row = self.pending.get(state)
            if (
                row is None
                or row.expires <= self.clock()
                or not secrets.compare_digest(
                    row.browser_hash, hashlib.sha256(browser.encode()).digest()
                )
            ):
                raise ValueError("OIDC_ATTEMPT_INVALID")
            del self.pending[state]
            return row.material


# Use a browser-held random key so database inspection never exposes the PKCE verifier.
# Bind the single-use row to the full installation, provider, state and initiating browser.
class HostedOidcAttempts:
    # Reject accidental use of a different gateway, issuer or identity domain.
    def __init__(self, engine, target: EnrollmentTarget, binding: OracleOidcBinding):
        if (
            target.environment not in {"staging", "production"}
            or target.oidc_client_id != binding.client_id
            or target.group != binding.group
            or not re.fullmatch(
                r"https://[a-z0-9-]+[.]apigateway[.]us-ashburn-1[.]oci[.]customer-oci[.]com",
                binding.installation_origin,
            )
            or not re.fullmatch(r"idcs-[a-z0-9]+", binding.domain_claim)
            or binding.provider_origin != f"https://{binding.domain_claim}.identity.oraclecloud.com"
            or binding.wire_issuer != "https://identity.oraclecloud.com/"
        ):
            raise ValueError("INVALID_HOSTED_OIDC_TARGET")
        self.engine, self.target, self.binding = engine, target, binding

    # Use separate hash domains for the public lookup digest and private encryption key.
    def _keys(self, state, browser):
        context = json.dumps(
            [self.target.model_dump(), self.binding.model_dump(), state, browser], sort_keys=True
        ).encode()
        return hashlib.sha256(b"lookup" + context).digest(), AESGCM(
            hashlib.sha256(b"seal" + context).digest()
        )

    # Serialize only the bounded admission check, never remote calls or callback handling.
    def begin(self):
        material = OidcAttemptMaterial.generate()
        browser = secrets.token_urlsafe(32)
        digest, cipher = self._keys(material.state, browser)
        iv = secrets.token_bytes(12)
        payload = json.dumps([material.nonce, material.verifier.get_secret_value()]).encode()
        sealed = iv + cipher.encrypt(iv, payload, digest)
        with self.engine.begin() as db:
            db.execute(text("SELECT pg_advisory_xact_lock(172933,84)"))
            db.execute(
                text("DELETE FROM public.otm_oidc_attempt WHERE expires_at <= clock_timestamp()")
            )
            if db.scalar(text("SELECT count(*) FROM public.otm_oidc_attempt")) >= ATTEMPT_LIMIT:
                raise ValueError("OIDC_ATTEMPTS_BUSY")
            db.execute(
                text(
                    "INSERT INTO public.otm_oidc_attempt (binding,sealed,expires_at) "
                    "VALUES (:binding,:sealed,clock_timestamp()+make_interval(secs=>:ttl))"
                ),
                dict(binding=digest, sealed=sealed, ttl=ATTEMPT_TTL),
            )
        return material, browser

    # Commit the deletion before decrypting or exchanging the code, including on failure.
    def consume(self, state, browser):
        if not CORRELATION.fullmatch(state) or not CORRELATION.fullmatch(browser):
            raise ValueError("OIDC_ATTEMPT_INVALID")
        digest, cipher = self._keys(state, browser)
        with self.engine.begin() as db:
            sealed = db.scalar(
                text(
                    "DELETE FROM public.otm_oidc_attempt WHERE binding=:binding "
                    "AND expires_at>clock_timestamp() RETURNING sealed"
                ),
                dict(binding=digest),
            )
        if sealed is None:
            raise ValueError("OIDC_ATTEMPT_INVALID")
        nonce, verifier = json.loads(cipher.decrypt(sealed[:12], sealed[12:], digest))
        return OidcAttemptMaterial(state=state, nonce=nonce, verifier=verifier)


# Inject only the capabilities needed by the browser routes; no default identity or writer exists.
@dataclass(frozen=True, repr=False)
class CorporateSignIn:
    attempts: LaptopOidcAttempts | HostedOidcAttempts
    exchange: OracleCodeExchange
    issuer: SqlCorporateSessions


# Inspect only known types through the exchange and Vault wrappers. Never log a
# provider message, exception name, HTTP request, token, browser data or traceback.
def callback_reason(error):
    reason = "unexpected"
    for _ in range(8):
        if isinstance(error, OciAuthenticationUnavailable):
            return "workload_auth"
        if isinstance(error, (httpx.ConnectTimeout, transport_errors.ConnectTimeout)):
            return "connect_timeout"
        if isinstance(error, (httpx.ReadTimeout, transport_errors.ReadTimeout)):
            return "read_timeout"
        if isinstance(error, (httpx.TimeoutException, transport_errors.Timeout, TimeoutError)):
            return "timeout"
        if isinstance(error, (httpx.HTTPStatusError, ServiceError)):
            status = error.status if isinstance(error, ServiceError) else error.response.status_code
            return f"http_{status}" if type(status) is int and 300 <= status <= 599 else "http"
        if isinstance(
            error, (httpx.TransportError, transport_errors.RequestException, ConnectionError)
        ):
            reason = "transport"
        elif isinstance(error, SQLAlchemyError):
            return "database"
        elif isinstance(error, PermissionError):
            return "denied"
        elif (
            isinstance(error, (ValueError, jwt.PyJWTError))
            and reason == "unexpected"
            and not isinstance(error, ExchangeFailure)
        ):
            reason = "invalid"
        error = error.__cause__ or error.__context__
        if error is None:
            break
    return reason


# Register routes only with explicit binding, exchange, and transactional session issuance.
def corporate_router(sign_in: CorporateSignIn):
    router = APIRouter()

    # The existing middleware requires same-origin Origin and custom header on this POST.
    @router.post(START_PATH)
    def start():
        try:
            material, browser = sign_in.attempts.begin()
        except ValueError:
            return JSONResponse({"code": "CORPORATE_SIGN_IN_UNAVAILABLE"}, status_code=503)
        response = JSONResponse(
            {"authorization_url": material.authorization_url(sign_in.exchange.binding)}
        )
        response.set_cookie(
            ATTEMPT_COOKIE,
            browser,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=ATTEMPT_TTL,
        )
        return response

    # Validate the callback without reflecting provider query data or creating a partial session.
    @router.get(CALLBACK_PATH)
    def callback(request: Request):
        response = RedirectResponse("/login?sso=failed", status_code=303)
        started = monotonic()
        stage = "callback_validation"
        try:
            query = request.query_params
            code = query.getlist("code")
            state = query.getlist("state")
            browser = [
                value.strip()
                for header in request.headers.getlist("cookie")
                for pair in header.split(";")
                for key, _, value in (pair.strip().partition("="),)
                if key.strip() == ATTEMPT_COOKIE
            ]
            if "error" in query:
                stage = "provider_rejection"
            elif len(browser) != 1:
                stage = "browser_cookie"
            if (
                len(request.scope["query_string"]) > 4096
                or "error" in query
                or len(code) != 1
                or not 1 <= len(code[0]) <= 2048
                or any(not 33 <= ord(char) <= 126 for char in code[0])
                or len(state) != 1
                or len(browser) != 1
            ):
                raise ValueError("OIDC_CALLBACK_INVALID")
            stage = "attempt_consumption"
            material = sign_in.attempts.consume(state[0], browser[0])
            stage = "exchange"
            verified = sign_in.exchange.exchange(code[0], material)
            stage = "session_issuance"
            issued = sign_in.issuer.issue(verified)
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(
                COOKIE_NAME,
                issued.handle.get_secret_value(),
                secure=True,
                httponly=True,
                samesite="lax",
                path="/",
                max_age=int(
                    (issued.session.expires_at - issued.session.created_at).total_seconds()
                ),
            )
        except Exception as error:
            if isinstance(error, ExchangeFailure) and isinstance(error.stage, ExchangeStage):
                stage = error.stage.value
            logging.getLogger(__name__).warning(
                "sso_callback_failed stage=%s reason=%s elapsed_ms=%d",
                stage,
                callback_reason(error),
                int((monotonic() - started) * 1000),
            )
        response.delete_cookie(ATTEMPT_COOKIE, secure=True, httponly=True, samesite="lax", path="/")
        return response

    return router
