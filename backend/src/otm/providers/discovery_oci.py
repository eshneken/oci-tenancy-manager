"""Read-only OCI organization discovery with complete, parent-bound observations."""

from collections.abc import Callable
from time import monotonic
from typing import Literal

import oci
from pydantic import TypeAdapter

from otm.contracts import Contract, Text, UtcInstant
from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.tenancies.views import CompartmentOption, CreationRegion


# Expose only fixed availability codes, never SDK messages or request details.
class DiscoveryUnavailable(RuntimeError):
    pass


# Show an existing organization child without registering or provisioning it.
class DiscoveredTenancy(Contract):
    tenancy_ocid: TenancyOcid
    name: Text
    lifecycle_state: Literal["CREATING", "ACTIVE", "INACTIVE", "DELETED", "FAILED", "DELETING"]


# One complete observation binds existing children and subscribed regions to the configured parent.
class DiscoverySnapshot(Contract):
    parent_tenancy_ocid: TenancyOcid
    organization_id: Text
    observed_at: UtcInstant
    regions: tuple[CreationRegion, ...]
    tenancies: tuple[DiscoveredTenancy, ...]


# Reuse injected SDK clients while keeping all discovery capabilities read-only.
class OciDiscovery:
    # The composition root owns verified signing and bounded client timeouts.
    def __init__(
        self,
        identity,
        organizations,
        parent_tenancy_ocid: str,
        clock: Callable,
        *,
        elapsed=monotonic,
    ):
        self.identity, self.organizations = identity, organizations
        self.parent = TypeAdapter(TenancyOcid).validate_python(parent_tenancy_ocid)
        self.clock, self.elapsed = clock, elapsed

    # Hosted reads revalidate session authority before every bounded attempt. Other callers
    # retain their existing single-read behavior under the same overall request deadline.
    def _read(self, read, deadline, *, guard=None, **kwargs):
        # Check the deadline again after acquiring current authority.
        def request():
            if self.elapsed() >= deadline:
                raise DiscoveryUnavailable("OCI_DISCOVERY_UNAVAILABLE")
            return read(retry_strategy=oci.retry.NoneRetryStrategy(), **kwargs)

        response = retry_refresh_read(request, guard) if guard is not None else request()
        if self.elapsed() >= deadline:
            raise DiscoveryUnavailable("OCI_DISCOVERY_UNAVAILABLE")
        return response

    # Refuse repeated tokens, duplicate entities and excessive pages instead of partial inventory.
    def _pages(self, read, deadline, *, collection=True, guard=None):
        rows, tokens, page = [], set(), None
        for _ in range(100):
            response = self._read(read, deadline, guard=guard, page=page, limit=100)
            rows.extend(response.data.items if collection else response.data)
            if len(rows) > 10000:
                raise DiscoveryUnavailable("OCI_DISCOVERY_INCOMPLETE")
            page = response.headers.get("opc-next-page")
            if not page:
                return rows
            if page in tokens:
                break
            tokens.add(page)
        raise DiscoveryUnavailable("OCI_DISCOVERY_INCOMPLETE")

    # Confirm the parent and organization before returning any child metadata.
    def discover(self, *, guard=None) -> DiscoverySnapshot:
        return self._discover(self.elapsed() + 30, guard=guard)

    # Allow compartment discovery to retain the original budget across its parent inventory reads.
    def _discover(self, deadline, *, guard=None) -> DiscoverySnapshot:
        try:
            parent = self._read(
                self.identity.get_tenancy, deadline, guard=guard, tenancy_id=self.parent
            ).data
            if parent.id != self.parent:
                raise ValueError("PARENT_MISMATCH")
            organizations = self._pages(
                lambda **kwargs: self.organizations.list_organizations(self.parent, **kwargs),
                deadline,
                guard=guard,
            )
            if len(organizations) != 1:
                raise ValueError("ORGANIZATION_UNVERIFIED")
            organization = organizations[0]
            if (
                organization.compartment_id != self.parent
                or organization.lifecycle_state != "ACTIVE"
            ):
                raise ValueError("ORGANIZATION_UNVERIFIED")
            rows = self._pages(
                lambda **kwargs: self.organizations.list_organization_tenancies(
                    organization.id, **kwargs
                ),
                deadline,
                guard=guard,
            )
            identifiers = [row.tenancy_id for row in rows]
            parents = [row for row in rows if row.role == "PARENT"]
            if len(identifiers) != len(set(identifiers)) or len(parents) > 1:
                raise ValueError("ORGANIZATION_INCOMPLETE")
            # OCI can omit the parent from its organization tenancy collection.
            # The independently verified organization compartment binds the parent.
            if parents and (
                parents[0].tenancy_id != self.parent or parents[0].lifecycle_state != "ACTIVE"
            ):
                raise ValueError("PARENT_MISMATCH")
            if any(
                row.role not in ("PARENT", "CHILD")
                or (row.tenancy_id == self.parent and row.role != "PARENT")
                for row in rows
            ):
                raise ValueError("ROLE_UNVERIFIED")
            regions = self._read(
                self.identity.list_region_subscriptions,
                deadline,
                guard=guard,
                tenancy_id=self.parent,
            ).data
            keys = [region.region_name for region in regions]
            if len(keys) > 10000 or len(keys) != len(set(keys)):
                raise ValueError("REGIONS_UNVERIFIED")
            return DiscoverySnapshot(
                parent_tenancy_ocid=self.parent,
                organization_id=organization.id,
                observed_at=self.clock(),
                regions=tuple(
                    CreationRegion(identifier=r.region_name, name=r.region_name)
                    for r in regions
                    if r.status == "READY"
                ),
                tenancies=tuple(
                    DiscoveredTenancy(
                        tenancy_ocid=r.tenancy_id, name=r.name, lifecycle_state=r.lifecycle_state
                    )
                    for r in rows
                    if r.role == "CHILD"
                ),
            )
        except Exception:
            raise DiscoveryUnavailable("OCI_DISCOVERY_UNAVAILABLE") from None

    # Prove current active-child membership before reading any compartments for a caller's target.
    def compartments(self, tenancy_ocid: str) -> tuple[CompartmentOption, ...]:
        try:
            tenancy_ocid = TypeAdapter(TenancyOcid).validate_python(tenancy_ocid)
        except ValueError:
            raise DiscoveryUnavailable("OCI_DISCOVERY_TARGET_UNVERIFIED") from None
        if tenancy_ocid == self.parent:
            raise DiscoveryUnavailable("OCI_DISCOVERY_TARGET_UNVERIFIED")
        deadline = self.elapsed() + 30
        snapshot = self._discover(deadline)
        if not any(
            row.tenancy_ocid == tenancy_ocid and row.lifecycle_state == "ACTIVE"
            for row in snapshot.tenancies
        ):
            raise DiscoveryUnavailable("OCI_DISCOVERY_TARGET_UNVERIFIED")
        try:
            root = self._read(self.identity.get_tenancy, deadline, tenancy_id=tenancy_ocid).data
            if root.id != tenancy_ocid:
                raise ValueError("CHILD_MISMATCH")
            rows = self._pages(
                lambda **kwargs: self.identity.list_compartments(
                    tenancy_ocid, compartment_id_in_subtree=True, access_level="ANY", **kwargs
                ),
                deadline,
                collection=False,
            )
            identifiers = [r.id for r in rows]
            if len(identifiers) != len(set(identifiers)) or tenancy_ocid in identifiers:
                raise ValueError("COMPARTMENTS_INCOMPLETE")
            parents = {r.id: r.compartment_id for r in rows}
            for row in rows:
                seen, parent = {row.id}, row.compartment_id
                while parent != tenancy_ocid:
                    if parent in seen or parent not in parents:
                        raise ValueError("COMPARTMENT_SCOPE_UNVERIFIED")
                    seen.add(parent)
                    parent = parents[parent]
            return (
                CompartmentOption(ocid=tenancy_ocid, name=root.name),
                *(
                    CompartmentOption(ocid=r.id, name=r.name)
                    for r in rows
                    if r.lifecycle_state == "ACTIVE"
                ),
            )
        except Exception:
            raise DiscoveryUnavailable("OCI_DISCOVERY_UNAVAILABLE") from None


# Both serving environments use the same bounded OCI read clients and exact parent scope.
def discovery_from_identity(identity, parent_tenancy_ocid, clock):
    options = dict(
        signer=identity.signer,
        retry_strategy=oci.retry.NoneRetryStrategy(),
        timeout=(3, 8),
        log_requests=False,
    )
    return OciDiscovery(
        oci.identity.IdentityClient(dict(identity.client_config), **options),
        oci.tenant_manager_control_plane.OrganizationClient(
            dict(identity.client_config), **options
        ),
        parent_tenancy_ocid,
        clock,
    )
