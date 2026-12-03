"""Sandbox-backed discovery observations using the existing local simulation catalog."""

from collections.abc import Callable
from datetime import datetime

from otm.operations.sandbox import SandboxConfig
from otm.providers.discovery_oci import (
    DiscoveredTenancy,
    DiscoverySnapshot,
    DiscoveryUnavailable,
)
from otm.providers.lifecycle_simulator import SimulatedLifecycleFacade


# Serve the same read interface as OCI with the operator's explicit simulated inventory.
class SimulatedDiscovery:
    # Reload the trusted catalog for every read so target removals immediately fence later access.
    def __init__(self, config_loader: Callable, clock: Callable[[], datetime]):
        self.config_loader, self.clock = config_loader, clock

    # Revalidate even an in-memory model so invalid edits cannot bypass sandbox scope checks.
    def _configuration(self):
        return SandboxConfig.model_validate(self.config_loader().model_dump())

    # The catalog describes known virtual children independently of their inspection scenarios.
    def discover(self) -> DiscoverySnapshot:
        try:
            config = self._configuration()
            facade = SimulatedLifecycleFacade(config.policy)
            return DiscoverySnapshot(
                parent_tenancy_ocid=config.policy.parent_tenancy_ocid,
                organization_id=config.policy.organization_id,
                observed_at=self.clock(),
                regions=facade.creation_regions(),
                tenancies=tuple(
                    DiscoveredTenancy(
                        tenancy_ocid=target.tenancy_ocid,
                        name=target.name,
                        lifecycle_state="ACTIVE",
                    )
                    for target in config.targets
                ),
            )
        except Exception:
            raise DiscoveryUnavailable("OCI_DISCOVERY_UNAVAILABLE") from None

    # Resolve only a current healthy virtual child; failure scenarios never become empty success.
    def compartments(self, tenancy_ocid: str):
        try:
            config = self._configuration()
            target = next(item for item in config.targets if item.tenancy_ocid == tenancy_ocid)
            if tenancy_ocid == config.policy.parent_tenancy_ocid or target.scenario != "healthy":
                raise ValueError("SIMULATED_CHILD_UNAVAILABLE")
            return SimulatedLifecycleFacade(config.policy).compartments(tenancy_ocid)
        except Exception:
            raise DiscoveryUnavailable("OCI_DISCOVERY_UNAVAILABLE") from None
