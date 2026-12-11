"""Conditionally initiate termination of one exact registered OCI child tenancy."""

from typing import Annotated, Literal
from uuid import UUID

import oci
from pydantic import Field, model_validator

from otm.contracts import Contract, Text, UtcInstant
from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.oci_write_transport import require_write_transport
from otm.providers.read_backoff_oci import retry_read, retry_refresh_read


# The worker supplies the immutable parent and child from its authenticated registration records.
class TerminationTarget(Contract):
    operation_id: UUID
    organization_id: Text
    parent_tenancy_ocid: TenancyOcid
    child_tenancy_ocid: TenancyOcid

    # Refuse parent or simulator identifiers before contacting OCI.
    @model_validator(mode="after")
    def exact_child(self):
        if (
            self.child_tenancy_ocid == self.parent_tenancy_ocid
            or self.child_tenancy_ocid.startswith("ocid1.tenancy.oc1..otmsim")
            or self.parent_tenancy_ocid.startswith("ocid1.tenancy.oc1..otmsim")
        ):
            raise ValueError("OCI_TERMINATION_TARGET_INVALID")
        return self


# Retain only provider correlation tied to the exact frozen operation and submitted target.
class TerminationReceipt(Contract):
    target: TerminationTarget
    status: Annotated[int, Field(ge=200, lt=300)]
    request_id: Text
    work_request_id: Text | None = None


# OCI's exact accepted child work request can confirm initiation before the parent view updates.
class TerminationWorkRequest(Contract):
    work_request_id: Text
    child_tenancy_ocid: TenancyOcid
    operation_type: Literal["SOFT_TERMINATE_TENANCY", "TERMINATE_ORGANIZATION_TENANCY"]
    state: Literal["ACCEPTED", "IN_PROGRESS", "SUCCEEDED"]
    started_at: UtcInstant | None = Field(default=None, exclude_if=lambda value: value is None)


# The caller uses this distinction to preserve a potentially effective attempt without resending.
class TerminationUncertain(RuntimeError):
    # Keep safe SDK diagnostics for reconciliation while excluding the response body.
    def __init__(self, message, *, service_error=None):
        super().__init__(message)
        self.status = getattr(service_error, "status", None)
        self.code = getattr(service_error, "code", None)
        self.request_id = getattr(service_error, "request_id", None)


# A correlated service rejection proves this request was refused without starting termination.
class TerminationRejected(RuntimeError):
    # Retain service correlation without exposing the OCI exception body or request.
    def __init__(self, status, request_id):
        super().__init__("OCI_TERMINATION_REJECTED")
        self.status, self.request_id = status, request_id


# Keep parent registry reads available if the child signer loses access after initiation.
class OciChildTermination:
    # Inject the existing hardened parent transport. State checks and the send fence belong to SQL.
    def __init__(self, organizations, *, transport_guard=require_write_transport):
        self.organizations = organizations
        self.transport_guard = transport_guard

    # Read the exact current child in the exact parent organization without a fleet inventory.
    def child(self, target, read_guard):
        response = retry_refresh_read(
            lambda: self.organizations.get_organization_tenancy(
                target.organization_id,
                target.child_tenancy_ocid,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ),
            read_guard,
        )
        if response.data.tenancy_id != target.child_tenancy_ocid or response.data.role != "CHILD":
            raise ValueError("OCI_TERMINATION_TARGET_INVALID")
        return response

    # Verify the parent's sole organization without requiring a broader Organizations grant.
    def preflight(self, target, read_guard):
        parents = retry_refresh_read(
            lambda: self.organizations.list_organizations(
                target.parent_tenancy_ocid,
                limit=2,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ),
            read_guard,
        )
        if parents.headers.get("opc-next-page") or len(parents.data.items) != 1:
            raise ValueError("OCI_TERMINATION_PARENT_INVALID")
        (parent,) = parents.data.items
        if (
            parent.id != target.organization_id
            or parent.compartment_id != target.parent_tenancy_ocid
            or parent.lifecycle_state != "ACTIVE"
        ):
            raise ValueError("OCI_TERMINATION_PARENT_INVALID")
        child = self.child(target, read_guard)
        if child.data.lifecycle_state != "ACTIVE" or child.data.is_approved_for_transfer is True:
            raise ValueError("OCI_TERMINATION_TARGET_UNAVAILABLE")
        etag = child.headers.get("etag")
        if etag is not None and (
            not isinstance(etag, str)
            or not etag.strip()
            or etag.strip() == "*"
            or any(char in etag for char in "\r\n")
        ):
            raise ValueError("OCI_TERMINATION_ETAG_INVALID")
        return etag

    # Persist possible egress before the scoped DELETE. The client owns guarded direct-429 backoff.
    def initiate(self, target, *, read_guard, before_send, prepare_writer):
        target = TerminationTarget.model_validate(target)
        etag = self.preflight(target, read_guard)
        writer, guard = prepare_writer()
        self.transport_guard(writer)
        guard()
        before_send()
        try:
            response = writer.delete_organization_tenancy(
                target.child_tenancy_ocid,
                **({"if_match": etag} if etag is not None else {}),
                opc_request_id=str(target.operation_id),
                opc_retry_token=str(target.operation_id),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            if response.data is not None:
                raise ValueError("OCI_TERMINATION_RECEIPT_INVALID")
            return TerminationReceipt(
                target=target,
                status=response.status,
                request_id=response.headers.get("opc-request-id"),
                work_request_id=response.headers.get("opc-work-request-id"),
            )
        except oci.exceptions.ServiceError as error:
            if (
                isinstance(error.request_id, str)
                and error.request_id.strip()
                and (
                    error.status,
                    error.code,
                )
                in {
                    (400, "InvalidParameter"),
                    (401, "NotAuthenticated"),
                    (403, "NotAuthorized"),
                    (412, "NoEtagMatch"),
                }
            ):
                raise TerminationRejected(error.status, error.request_id) from None
            raise TerminationUncertain(
                "OCI_TERMINATION_OUTCOME_UNVERIFIED", service_error=error
            ) from None
        except Exception:
            # An unclear response is never a second send or sufficient to retire registry links.
            raise TerminationUncertain("OCI_TERMINATION_OUTCOME_UNVERIFIED") from None

    # Query only the acknowledged work request using the exact authenticated child and region.
    def work_request(self, receipt, prepare_writer):
        writer, guard = prepare_writer()
        base = writer.base_client
        reader = oci.tenant_manager_control_plane.WorkRequestClient(
            dict(base.config),
            signer=base.signer,
            retry_strategy=oci.retry.NoneRetryStrategy(),
            timeout=(5, 10),
            log_requests=False,
        )

        # Stable child suspension or unavailability reaches the parent without read retries.
        def read():
            try:
                return reader.get_work_request(
                    receipt.work_request_id, retry_strategy=oci.retry.NoneRetryStrategy()
                )
            except oci.exceptions.ServiceError as error:
                if error.status in {401, 403, 404}:
                    return None
                raise

        response = retry_read(read, guard=guard, delays=(1, 2, 4))
        if response is None:
            return None
        work = response.data
        child = receipt.target.child_tenancy_ocid
        if (
            response.status != 200
            or work.id != receipt.work_request_id
            or work.compartment_id != child
            or work.operation_type
            not in {"SOFT_TERMINATE_TENANCY", "TERMINATE_ORGANIZATION_TENANCY"}
            or work.status in {"FAILED", "CANCELED", "CANCELING"}
            or work.resources
            and {resource.identifier for resource in work.resources} != {child}
        ):
            raise ValueError("OCI_TERMINATION_WORK_REQUEST_UNVERIFIED")
        if work.resources and work.status in {"ACCEPTED", "IN_PROGRESS", "SUCCEEDED"}:
            return TerminationWorkRequest(
                work_request_id=work.id,
                child_tenancy_ocid=child,
                operation_type=work.operation_type,
                state=work.status,
                started_at=getattr(work, "time_started", None),
            )
        return None

    # A correlated child work request is sufficient. Without it require positive parent lifecycle.
    def initiated(self, receipt, read_guard, *, prepare_writer=None):
        receipt = TerminationReceipt.model_validate(receipt)
        if receipt.work_request_id is not None and prepare_writer is not None:
            proof = self.work_request(receipt, prepare_writer)
            if proof is not None:
                return proof
        state = self.child(receipt.target, read_guard).data.lifecycle_state
        if state not in {"ACTIVE", "DELETING", "DELETED"}:
            raise ValueError("OCI_TERMINATION_PARENT_STATE_UNVERIFIED")
        return state in {"DELETING", "DELETED"}
