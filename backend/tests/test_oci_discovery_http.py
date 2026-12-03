"""Verify administrator authority and private failure handling for live inventory routes."""

import json
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from otm.oci_discovery_http import discovery_router
from otm.providers.discovery_oci import DiscoverySnapshot

SNAPSHOT = {
    "parent_tenancy_ocid": "ocid1.tenancy.oc1..syntheticparent",
    "organization_id": "synthetic-org",
    "observed_at": "2026-11-30T12:00:00Z",
    "regions": [],
    "tenancies": [],
}


# Exercise the mounted entry points with no SDK or real credentials.
def test_discovery_routes():
    authority = Mock()
    provider = Mock()
    provider.discover.return_value = DiscoverySnapshot.model_validate_json(json.dumps(SNAPSHOT))
    provider.compartments.return_value = []
    app = FastAPI()

    # Supply a request principal while the injected authority remains responsible for access.
    @app.middleware("http")
    async def principal(request, call_next):
        request.scope["user"] = "synthetic"
        return await call_next(request)

    app.include_router(
        discovery_router(authority, "development", provider, registry=lambda parent: frozenset())
    )
    with TestClient(app) as client:
        assert client.get("/api/oci/discovery/status").json() == {
            "enabled": True,
            "provider_mode": "oci",
        }
        provider.discover.assert_not_called()
        assert client.get("/api/oci/discovery").json()["tenancies"] == []
        assert client.get("/api/oci/discovery/synthetic/compartments").json() == []
        provider.compartments.assert_called_once_with("synthetic")
        provider.discover.side_effect = ValueError("private credential")
        response = client.get("/api/oci/discovery")
        assert response.status_code == 503
        assert "private" not in response.text
        authority.require_admin.side_effect = PermissionError("denied")
        with pytest.raises(PermissionError):
            client.get("/api/oci/discovery")
        assert provider.discover.call_count == 2


# A mode label is fixed at composition and cannot select unqualified providers.
def test_discovery_mode_validation():
    with pytest.raises(ValueError, match="INVALID_DISCOVERY_PROVIDER_MODE"):
        discovery_router(Mock(), "synthetic", Mock(), registry=Mock(), provider_mode="unqualified")


# The same authenticated route advertises synthetic observations without acquiring cloud clients.
def test_simulated_discovery_routes():
    from datetime import UTC, datetime
    from uuid import UUID

    from otm.operations.sandbox import sample_sandbox
    from otm.providers.discovery_simulator import SimulatedDiscovery

    config = sample_sandbox("synthetic", UUID(int=1))
    provider = SimulatedDiscovery(lambda: config, lambda: datetime.now(UTC))
    app = FastAPI()

    # Supply the synthetic principal while retaining the same injected authority checks.
    @app.middleware("http")
    async def principal(request, call_next):
        request.scope["user"] = "synthetic"
        return await call_next(request)

    authority = Mock()
    app.include_router(
        discovery_router(
            authority,
            "synthetic",
            provider,
            registry=lambda parent: frozenset(),
            provider_mode="simulated",
        )
    )
    with TestClient(app) as client:
        assert client.get("/api/oci/discovery/status").json() == {
            "enabled": True,
            "provider_mode": "simulated",
        }
        inventory = client.get("/api/oci/discovery")
        assert inventory.status_code == 200
        assert inventory.json()["parent_tenancy_ocid"] == config.policy.parent_tenancy_ocid
        child = config.targets[0].tenancy_ocid
        assert client.get(f"/api/oci/discovery/{child}/compartments").status_code == 200
        assert client.get("/api/oci/discovery/unrelated/compartments").status_code == 503
        assert authority.require_admin.call_count == 4


# Names never imply adoption; only registered immutable IDs are removed from the drift projection.
def test_drift_exact_ids_and_database_failure():
    provider, authority, registry = Mock(), Mock(), Mock()
    provider.discover.return_value = {
        **SNAPSHOT,
        "tenancies": [
            {
                "tenancy_ocid": "ocid1.tenancy.oc1..known",
                "name": "same-name",
                "lifecycle_state": "ACTIVE",
            },
            {
                "tenancy_ocid": "ocid1.tenancy.oc1..unknown",
                "name": "same-name",
                "lifecycle_state": "CREATING",
            },
        ],
    }
    provider.discover.return_value = DiscoverySnapshot.model_validate_json(
        json.dumps(provider.discover.return_value)
    )
    registry.return_value = frozenset({"ocid1.tenancy.oc1..known"})
    app = FastAPI()

    # Authentication is supplied by the host; this test keeps its injected authority explicit.
    @app.middleware("http")
    async def principal(request, call_next):
        request.scope["user"] = "synthetic"
        return await call_next(request)

    app.include_router(discovery_router(authority, "synthetic", provider, registry=registry))
    with TestClient(app) as client:
        result = client.get("/api/oci/discovery")
        assert [child["tenancy_ocid"] for child in result.json()["tenancies"]] == [
            "ocid1.tenancy.oc1..unknown"
        ]
        registry.assert_called_once_with(SNAPSHOT["parent_tenancy_ocid"])
        assert len(provider.discover.return_value.tenancies) == 2
        registry.side_effect = RuntimeError("private database error")
        result = client.get("/api/oci/discovery")
        assert result.status_code == 503 and "private" not in result.text
