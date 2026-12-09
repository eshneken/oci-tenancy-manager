"""Inventory, create and verify shared-member compartments with signed child IAM."""

from time import monotonic
from uuid import uuid5

import oci
from pydantic import TypeAdapter

from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.oci_write_transport import require_write_transport
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.secrets.contracts import CompartmentOcid
from otm.tenancies.views import CompartmentOption

_TENANCY = TypeAdapter(TenancyOcid)
_COMPARTMENT = TypeAdapter(CompartmentOcid)
_DESCRIPTION = "Compartment for shared tenancy member access ({})."


# Keep the exact verified ancestry available to both the selector and the member worker.
def child_compartments(identity, tenancy_ocid, root_name, guard, *, elapsed=monotonic):
    tenancy_ocid = _TENANCY.validate_python(tenancy_ocid)
    deadline = elapsed() + 30
    compartments, tokens, page = {}, set(), None

    # Before each page or retry, recheck local authority and the whole request's deadline.
    def bounded_guard():
        guard()
        if elapsed() >= deadline:
            raise ValueError("OCI_COMPARTMENT_INVENTORY_EXPIRED")

    for _ in range(100):
        # Retry only this page. Earlier successful pages stay in the same observation.
        def list_page(page=page):
            return identity.list_compartments(
                tenancy_ocid,
                compartment_id_in_subtree=True,
                access_level="ANY",
                page=page,
                limit=100,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )

        response = retry_refresh_read(list_page, bounded_guard)
        for compartment in response.data:
            try:
                identifier = _COMPARTMENT.validate_python(compartment.id, strict=True)
            except ValueError:
                raise ValueError("OCI_COMPARTMENT_INVENTORY_INCOMPLETE") from None
            if identifier in compartments or len(compartments) >= 10000:
                raise ValueError("OCI_COMPARTMENT_INVENTORY_INCOMPLETE")
            compartments[identifier] = compartment
        page = response.headers.get("opc-next-page")
        if not page:
            bounded_guard()
            return _active_paths(tenancy_ocid, root_name, compartments)
        if page in tokens:
            break
        tokens.add(page)
    raise ValueError("OCI_COMPARTMENT_INVENTORY_INCOMPLETE")


# Require every advertised compartment to reach the signed root without gaps or cycles.
def _active_paths(tenancy_ocid, root_name, compartments):
    visible = [(CompartmentOption(ocid=tenancy_ocid, name=root_name), None)]
    for identifier, compartment in compartments.items():
        ancestry = {identifier}
        parent = compartment.compartment_id
        active = compartment.lifecycle_state == "ACTIVE"
        while parent != tenancy_ocid:
            if parent in ancestry or parent not in compartments:
                raise ValueError("OCI_COMPARTMENT_SCOPE_UNVERIFIED")
            ancestry.add(parent)
            ancestor = compartments[parent]
            active = active and ancestor.lifecycle_state == "ACTIVE"
            parent = ancestor.compartment_id
        if active:
            visible.append(
                (
                    CompartmentOption(ocid=identifier, name=compartment.name),
                    compartment.compartment_id,
                )
            )
    return tuple(visible)


# Create once under a verified selected parent. Retain the exact OCI acknowledgement before GET.
def create_member_compartment(
    identity, operation_id, paths, parent_ocid, name, *, before_send, capture
):
    if parent_ocid not in {item.ocid for item, _ in paths}:
        raise ValueError("OCI_COMPARTMENT_PARENT_UNVERIFIED")
    if (
        not name
        or len(name) > 100
        or not all(
            character.isascii() and (character.isalnum() or character in "-_.")
            for character in name
        )
    ):
        raise ValueError("OCI_COMPARTMENT_NAME_INVALID")
    token = uuid5(operation_id, "shared-member-compartment")
    details = oci.identity.models.CreateCompartmentDetails(
        compartment_id=parent_ocid,
        name=name,
        description=_DESCRIPTION.format(token),
    )
    require_write_transport(identity)
    before_send()
    compartment = identity.create_compartment(
        details, opc_retry_token=str(token), retry_strategy=oci.retry.NoneRetryStrategy()
    ).data
    identifier = _COMPARTMENT.validate_python(compartment.id, strict=True)
    capture(identifier)
    return identifier


# Verify the acknowledged ID, ownership marker, exact selected parent and active lifecycle.
def verify_member_compartment(identity, operation_id, identifier, parent_ocid, name, guard):
    identifier = _COMPARTMENT.validate_python(identifier, strict=True)
    token = uuid5(operation_id, "shared-member-compartment")

    # The acknowledged exact ID can be temporarily invisible or still report CREATING.
    def read():
        compartment = identity.get_compartment(
            identifier, retry_strategy=oci.retry.NoneRetryStrategy()
        ).data
        if (
            compartment.id != identifier
            or compartment.compartment_id != parent_ocid
            or compartment.name != name
            or compartment.description != _DESCRIPTION.format(token)
        ):
            raise ValueError("OCI_COMPARTMENT_BINDING_CHANGED")
        if compartment.lifecycle_state == "CREATING":
            raise ValueError("OCI_SHARED_COMPARTMENT_CREATING")
        if compartment.lifecycle_state != "ACTIVE":
            raise ValueError("OCI_COMPARTMENT_NOT_ACTIVE")
        return compartment

    return retry_refresh_read(read, guard, acknowledged_create=True)
