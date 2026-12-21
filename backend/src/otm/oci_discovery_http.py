"""Authenticated read-only discovery for an explicitly composed provider."""

from fastapi import APIRouter, Request
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from otm.providers.discovery_oci import DiscoverySnapshot
from otm.storage.tables import tenancy


# Compare immutable IDs only; all recorded states remain Forge-owned, including pending/terminated.
# A short database read follows OCI acquisition, so no transaction spans a network request.
def registered_children(engine, workspace, parent):
    with engine.connect() as connection:
        return frozenset(
            connection.scalars(
                select(tenancy.c.tenancy_ocid).where(
                    tenancy.c.workspace_id == workspace,
                    tenancy.c.parent_tenancy_ocid == parent,
                )
            )
        )


# Use existing session authority before exposing private organization inventory. Hosted callers
# can fence inventory reads and omit the child-compartment capability altogether.
def discovery_router(
    sessions,
    workspace,
    discovery,
    *,
    registry,
    provider_mode="oci",
    compartment_reads=True,
    fence_reads=False,
):
    if provider_mode not in ("oci", "simulated"):
        raise ValueError("INVALID_DISCOVERY_PROVIDER_MODE")
    router = APIRouter(prefix="/api/oci/discovery")

    # Advertise the explicitly mounted read capability only to the current workspace administrator.
    @router.get("/status")
    async def status(request: Request):
        await run_in_threadpool(sessions.require_admin, request.user, workspace)
        return {"enabled": True, "provider_mode": provider_mode}

    # Subtract exact registry OCIDs from fresh provider children only for an active administrator.
    @router.get("")
    async def discover(request: Request):
        await run_in_threadpool(sessions.require_admin, request.user, workspace)

        # Resolve authority again in the same thread before each hosted provider attempt.
        def guard():
            sessions.require_admin(request.user, workspace)

        try:
            options = {"guard": guard} if fence_reads else {}
            snapshot = DiscoverySnapshot.model_validate(
                await run_in_threadpool(discovery.discover, **options)
            )
            known = await run_in_threadpool(registry, snapshot.parent_tenancy_ocid)
        except Exception:
            if fence_reads:
                await run_in_threadpool(guard)
            return JSONResponse({"code": "OCI_DISCOVERY_UNAVAILABLE"}, status_code=503)
        if fence_reads:
            await run_in_threadpool(guard)
        return snapshot.model_copy(
            update={
                "tenancies": tuple(
                    child for child in snapshot.tenancies if child.tenancy_ocid not in known
                )
            }
        )

    if compartment_reads:
        # Proof of active child membership precedes every compartment read.
        @router.get("/{tenancy_ocid}/compartments")
        async def compartments(tenancy_ocid: str, request: Request):
            await run_in_threadpool(sessions.require_admin, request.user, workspace)
            try:
                return await run_in_threadpool(discovery.compartments, tenancy_ocid)
            except Exception:
                return JSONResponse({"code": "OCI_DISCOVERY_UNAVAILABLE"}, status_code=503)

    return router
