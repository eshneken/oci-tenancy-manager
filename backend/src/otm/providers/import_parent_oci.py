"""Read the destination-side attachment for an externally transferred OCI tenancy."""

from time import monotonic

import oci

from otm.contracts import Text, UtcInstant
from otm.providers.inspection_contracts import InspectionTarget
from otm.providers.read_backoff_oci import retry_refresh_read


# Record destination attachment separately from child identity, capabilities, and OCI origin.
class ImportParentObservation(InspectionTarget):
    observed_name: Text
    observed_at: UtcInstant


# Verify the configured parent and exact active child with the destination Organizations client.
# The caller owns operation authority and must recheck it independently before each SDK attempt.
def observe_import_parent(organizations, target, read_guard, clock, *, elapsed=monotonic):
    target = InspectionTarget.model_validate(target)
    if target.tenancy_ocid == target.parent_tenancy_ocid or not callable(read_guard):
        raise ValueError("OCI_IMPORT_TARGET_UNVERIFIED")
    deadline = elapsed() + 30

    # One deadline covers both reads and their backoff. Recheck local authority before network I/O.
    def guard():
        if elapsed() >= deadline:
            raise ValueError("OCI_IMPORT_ATTACHMENT_UNVERIFIED")
        read_guard()
        if elapsed() >= deadline:
            raise ValueError("OCI_IMPORT_ATTACHMENT_UNVERIFIED")

    try:
        parents = retry_refresh_read(
            lambda: organizations.list_organizations(
                target.parent_tenancy_ocid,
                limit=2,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ),
            guard,
        )
        if parents.headers.get("opc-next-page") or len(parents.data.items) != 1:
            raise ValueError("OCI_IMPORT_ATTACHMENT_UNVERIFIED")
        (parent,) = parents.data.items
        if (
            parent.id != target.organization_id
            or parent.compartment_id != target.parent_tenancy_ocid
            or parent.lifecycle_state != "ACTIVE"
        ):
            raise ValueError("OCI_IMPORT_ATTACHMENT_UNVERIFIED")

        child = retry_refresh_read(
            lambda: (
                organizations.get_organization_tenancy(
                    target.organization_id,
                    target.tenancy_ocid,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
            ),
            guard,
        )
        if (
            child.tenancy_id != target.tenancy_ocid
            or child.role != "CHILD"
            or child.lifecycle_state != "ACTIVE"
            or child.time_left is not None
        ):
            raise ValueError("OCI_IMPORT_ATTACHMENT_UNVERIFIED")
        guard()
        return ImportParentObservation(
            **target.model_dump(), observed_name=child.name, observed_at=clock()
        )
    except Exception:
        raise ValueError("OCI_IMPORT_ATTACHMENT_UNVERIFIED") from None
