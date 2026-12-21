"""Internal-only full CSV receiver. This application never mounts the browser router."""

import json
from time import monotonic
from uuid import UUID

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from otm.organization.csv_feed import MAX_BYTES, parse_csv
from otm.organization.guardrails import REASONS
from otm.storage.organization import OrganizationConflict

CONFLICTS = {
    "ORGANIZATION_NOT_CONFIGURED": "DEFINITION_REQUIRED",
    "DEFINITION_REQUIRED": "DEFINITION_REQUIRED",
    "MANUAL_SEED_REQUIRED": "MANUAL_SEED_REQUIRED",
    "BINDING_MISMATCH": "BINDING_MISMATCH",
    "ORGANIZATION_DELIVERY_CHANGED": "DELIVERY_CHANGED",
}
COUNTS = {
    "baseline_rows",
    "received_rows",
    "minimum_rows",
    "maximum_rows",
    "missing_managers",
    "unexpected_managers",
}


# Use fixed error text even when a parser or database exception includes private inputs.
def failure(status, code):
    return JSONResponse(
        {"code": code, "message": "Atlas could not accept the organization feed."},
        status_code=status,
    )


# Project aggregate diagnostics only. A replay reports the original decision and arrival time.
def receipt(feed, duplicate, delivery):
    state = feed["state"]
    body = {
        "delivery_id": str(delivery),
        "snapshot_id": str(feed["id"]),
        "received_at": feed["received_at"].isoformat(),
        "state": "duplicate" if duplicate else state,
    }
    if duplicate:
        body["original_state"] = state
    if state == "published":
        return JSONResponse({**body, "accepted_rows": len(feed["data"]["records"])})
    if state == "superseded":
        return JSONResponse(
            {**body, "code": "SUPERSEDED", "message": "A newer feed exists."}, status_code=409
        )
    if state != "rejected":
        return failure(503, "UNRESOLVED")
    guard = next((item["guard"] for item in feed["diagnostics"] if "guard" in item), {})
    code = guard.get("code")
    if code in REASONS:
        body.update(code=code, message="Atlas guardrails rejected the feed. " + REASONS[code])
        body.update({k: v for k, v in guard.items() if k in COUNTS and type(v) is int})
    else:
        body.update(code="VALIDATION_FAILED", message="Atlas organization validation failed.")
    return JSONResponse(body, status_code=422)


# Bind the service to one deployment. HTTP inputs cannot supply credentials, scope or policy.
def feed_application(store, binding):
    if not all(value and value.strip() for value in binding) or len(binding) != 3:
        raise ValueError("BINDING_REQUIRED")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    # A process-only probe exposes no configuration, directory data or database state.
    @app.get("/health/live")
    def live():
        return {"live": True}

    # Log each handled decision without logging request fields, people or error text.
    @app.post("/internal/v1/organization/feeds")
    async def submit(request: Request):
        started = monotonic()
        event = {"event": "organization_feed"}
        response = await receive(request, event)
        result = json.loads(response.body)
        event.update(
            status=response.status_code,
            elapsed_ms=int((monotonic() - started) * 1000),
            outcome=result.get("state", "failed"),
        )
        for key in ("code", "original_state", "snapshot_id", *COUNTS):
            if key in result:
                event[key] = result[key]
        try:
            print(json.dumps(event), flush=True)
        except OSError:
            # A broken output stream must not change an already committed receipt.
            pass
        return response

    # Bound the stream before parsing and capture arrival before waiting on database locks.
    async def receive(request, event):
        headers = request.headers
        media = headers.get("content-type", "").lower().replace(" ", "")
        if len(headers.getlist("content-type")) != 1 or media not in {
            "text/csv",
            "text/csv;charset=utf-8",
        }:
            return failure(415, "CSV_CONTENT_TYPE_REQUIRED")
        if (
            request.url.query
            or "origin" in headers
            or "authorization" in headers
            or len(headers.getlist("x-otm-delivery")) != 1
            or any(key.startswith("x-otm-") and key != "x-otm-delivery" for key in headers)
        ):
            return failure(400, "INVALID_CONTROLS")
        try:
            delivery = UUID(headers["x-otm-delivery"])
        except ValueError:
            return failure(400, "INVALID_DELIVERY")
        event["delivery_id"] = str(delivery)
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_BYTES:
                return failure(413, "CSV_TOO_LARGE")
            content.extend(chunk)
        received_at = store.clock()
        try:
            records = await run_in_threadpool(parse_csv, bytes(content))
        except ValueError:
            return failure(400, "INVALID_CSV")
        event["received_rows"] = len(records)
        try:
            feed, duplicate = await run_in_threadpool(
                store.submit_connector,
                binding,
                records,
                content,
                delivery,
                received_at,
            )
            return receipt(feed, duplicate, delivery)
        except OrganizationConflict as error:
            return failure(409, CONFLICTS.get(str(error), "PUBLICATION_CHANGED"))
        except Exception:
            return failure(503, "ORGANIZATION_UNAVAILABLE")

    return app
