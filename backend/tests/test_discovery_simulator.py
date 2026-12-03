"""Synthetic discovery uses the existing catalog without real OCI calls or registry writes."""

from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import UUID

import pytest

from otm.operations.sandbox import sample_sandbox
from otm.providers.discovery_oci import DiscoveryUnavailable
from otm.providers.discovery_simulator import SimulatedDiscovery

NOW = datetime(2026, 11, 30, tzinfo=UTC)


# Reuse the actual simulator catalog so discovery and lifecycle fixtures share virtual targets.
def fixture():
    config = sample_sandbox("synthetic", UUID(int=1))
    loader = Mock(return_value=config)
    return SimulatedDiscovery(loader, lambda: NOW), loader, config


# Inventory is an explicit catalog observation and retains independent inspection failure cases.
def test_simulated_discovery_catalog():
    provider, loader, config = fixture()
    snapshot = provider.discover()
    assert snapshot.parent_tenancy_ocid == config.policy.parent_tenancy_ocid
    assert snapshot.organization_id == config.policy.organization_id
    assert snapshot.observed_at == NOW
    assert [item.tenancy_ocid for item in snapshot.tenancies] == [
        target.tenancy_ocid for target in config.targets
    ]
    assert all(item.lifecycle_state == "ACTIVE" for item in snapshot.tenancies)
    assert [region.identifier for region in snapshot.regions] == [
        "us-ashburn-1",
        "us-phoenix-1",
        "eu-frankfurt-1",
    ]
    loader.assert_called_once_with()


# The healthy target exposes the same root and deterministic compartments as local lifecycle.
def test_simulated_discovery_compartments_and_reload():
    provider, loader, config = fixture()
    child = config.targets[0].tenancy_ocid
    rows = provider.compartments(child)
    assert [row.name for row in rows] == ["Root compartment", "Projects", "Shared environments"]
    assert rows[0].ocid == child
    assert provider.compartments(child) == rows
    loader.return_value = config.model_copy(update={"targets": config.targets[1:]})
    with pytest.raises(DiscoveryUnavailable, match="^OCI_DISCOVERY_UNAVAILABLE$"):
        provider.compartments(child)


# Parent, unrelated, malformed and scenario-denied targets cannot return compartment facts.
@pytest.mark.parametrize("target", ["parent", "unrelated", "malformed", 1, 2, 3, 4])
def test_simulated_discovery_target_guard(target):
    provider, _, config = fixture()
    identifier = (
        config.targets[target].tenancy_ocid
        if isinstance(target, int)
        else {
            "parent": config.policy.parent_tenancy_ocid,
            "unrelated": "ocid1.tenancy.oc1..otmsimunrelated",
            "malformed": "invalid",
        }[target]
    )
    with pytest.raises(DiscoveryUnavailable) as error:
        provider.compartments(identifier)
    assert error.value.__cause__ is None


# Configuration read errors and invalid scopes stay behind the fixed provider error boundary.
@pytest.mark.parametrize("operation", ["discover", "compartments"])
def test_simulated_discovery_configuration_failure(operation):
    provider, loader, config = fixture()
    loader.side_effect = RuntimeError("private operator path")
    with pytest.raises(DiscoveryUnavailable, match="^OCI_DISCOVERY_UNAVAILABLE$") as error:
        getattr(provider, operation)(
            *([config.targets[0].tenancy_ocid] if operation == "compartments" else [])
        )
    assert error.value.__cause__ is None
    loader.side_effect = None
    loader.return_value = config.model_copy(
        update={"targets": [config.targets[0], config.targets[0]]}
    )
    with pytest.raises(DiscoveryUnavailable):
        getattr(provider, operation)(
            *([config.targets[0].tenancy_ocid] if operation == "compartments" else [])
        )
