"""OCI child creation; application dispatch remains disabled pending durable qualification."""

import re
from collections.abc import Mapping

import oci

from otm.providers.creation_contracts import (
    ChildCreationRequest,
    ChildCreationSubmission,
    CreatedChildBinding,
)
from otm.providers.discovery_oci import DiscoverySnapshot
from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.oci_write_transport import require_write_transport, write_retry_authority


# Closed failures distinguish rejected preflight from an external outcome requiring reconciliation.
class ChildCreationBlocked(RuntimeError):
    pass


# Only positive name-conflict evidence may unlock a new name; transport failures stay uncertain.
class ChildCreationNameTaken(ChildCreationBlocked):
    # Retain whether the exact create call was rejected or blocked before SDK egress.
    def __init__(self, *, not_sent):
        super().__init__("CHILD_CREATION_NAME_TAKEN")
        self.not_sent = not_sent


# Do not infer rejection from HTTP status alone or erase contradictory acceptance evidence.
def name_conflict_response(failure, name):
    if (
        not isinstance(failure, oci.exceptions.ServiceError)
        or failure.status not in {400, 409}
        or failure.code not in {"InvalidParameter", "Conflict"}
        or not isinstance(failure.message, str)
        or len(failure.message) > 2048
        or not isinstance(failure.headers, Mapping)
    ):
        return False
    if any(
        str(key).lower() in {"opc-work-request-id", "location"} and value
        for key, value in (failure.headers or {}).items()
    ):
        return False
    message = " ".join(failure.message.split()).casefold().rstrip(".")
    if message in {
        "cloud account name already exists",
        "tenancy name already exists",
        "tenant name already exists",
        "tenancy name is already taken",
    }:
        return True
    return bool(
        re.fullmatch(
            r"(?:a )?(?:cloud account|tenancy|tenant)(?: with)? name ['\"]?"
            + re.escape(name.casefold())
            + r"['\"]? (?:already exists|is already taken)",
            message,
        )
    )


# Inject trusted scope and mail policy; no browser chooses a parent, subscription or SDK options.
class OciChildCreation:
    # The caller must persist intent/request_key before dispatch and own replay/authority fencing.
    def __init__(
        self, discovery, organizations, mail_policy, *, transport_guard=require_write_transport
    ):
        self.discovery, self.organizations, self.mail_policy = discovery, organizations, mail_policy
        self.transport_guard = transport_guard

    # A fresh complete parent observation and unchanged mail route precede every possible write.
    def preflight(self, request: ChildCreationRequest) -> DiscoverySnapshot:
        try:
            request = ChildCreationRequest.model_validate(request)
            policy = self.mail_policy()
            policy.guard(request.activation)
            snapshot = DiscoverySnapshot.model_validate(self.discovery.discover())
            if request.home_region not in {region.identifier for region in snapshot.regions}:
                raise ValueError("REGION_NOT_SUBSCRIBED")
            return snapshot
        except Exception:
            raise ChildCreationBlocked("CHILD_CREATION_PREFLIGHT_FAILED") from None

    # Submit one admitted request with the caller's stable token. Only a direct refusal can
    # repeat the physical call; uncertain responses still use the original receipt workflow.
    def submit(self, request: ChildCreationRequest, *, before_send=None) -> ChildCreationSubmission:
        snapshot = self.preflight(request)
        # Discovery can take time; route changes during that read must block before SDK egress.
        try:
            self.transport_guard(self.organizations)
            if before_send is not None:
                before_send(snapshot)
            destination = self.mail_policy().guard(request.activation)
        except Exception:
            raise ChildCreationBlocked("CHILD_CREATION_PREFLIGHT_FAILED") from None
        # The caller must bind this inventory to its frozen parent before it can reject a name.
        if any(child.name.casefold() == request.name.casefold() for child in snapshot.tenancies):
            raise ChildCreationNameTaken(not_sent=True)

        # The existing dispatch check is pure and binds the same parent and frozen mail route.
        def retry_guard():
            before_send(snapshot)
            if self.mail_policy().guard(request.activation) != destination:
                raise ChildCreationBlocked("CHILD_CREATION_PREFLIGHT_FAILED")

        try:
            with write_retry_authority(retry_guard if before_send is not None else None):
                response = self.organizations.create_child_tenancy(
                    oci.tenant_manager_control_plane.models.CreateChildTenancyDetails(
                        compartment_id=snapshot.parent_tenancy_ocid,
                        tenancy_name=request.name,
                        home_region=request.home_region,
                        admin_email=destination,
                    ),
                    opc_retry_token=str(request.request_key),
                    opc_request_id=str(request.request_key),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            if response.status != 202:
                raise ValueError("UNEXPECTED_CREATION_RESPONSE")
            return ChildCreationSubmission(
                request_key=request.request_key,
                request_id=response.headers.get("opc-request-id"),
                work_request_id=response.headers.get("opc-work-request-id"),
            )
        except oci.exceptions.ServiceError as failure:
            if name_conflict_response(failure, request.name):
                raise ChildCreationNameTaken(not_sent=False) from None
            raise ChildCreationBlocked("CHILD_CREATION_OUTCOME_UNKNOWN") from None
        except Exception:
            raise ChildCreationBlocked("CHILD_CREATION_OUTCOME_UNKNOWN") from None


# Observe only a retained work-request ID; missing receipts require manual settlement.
def observe_created_child(
    discovery, work_requests, request, submission, *, expected_parent, expected_organization
):
    from pydantic import TypeAdapter

    try:
        request = ChildCreationRequest.model_validate(request)
        submission = ChildCreationSubmission.model_validate(submission)
        if request.request_key != submission.request_key or submission.work_request_id is None:
            raise ValueError("CREATION_LINK_REQUIRED")
        work = work_requests.get_work_request(
            submission.work_request_id,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        if (
            work.id != submission.work_request_id
            or work.compartment_id != expected_parent
            or work.operation_type != "CREATE_CHILD_TENANCY"
        ):
            raise ValueError("CREATION_LINK_CHANGED")
        if work.status in {"ACCEPTED", "IN_PROGRESS", "CANCELING"}:
            return None
        if work.status != "SUCCEEDED":
            raise ValueError("CREATION_NOT_VERIFIED")
        # In-progress polling needs only the exact parent-bound work request. Refresh the full
        # parent/organization inventory once OCI succeeds, before binding any child identity.
        snapshot = DiscoverySnapshot.model_validate(discovery.discover())
        if (
            snapshot.parent_tenancy_ocid != expected_parent
            or snapshot.organization_id != expected_organization
        ):
            raise ValueError("CREATION_LINK_CHANGED")
        tenancy_resources = [
            r
            for r in (work.resources or [])
            if isinstance(r.identifier, str) and r.identifier.startswith("ocid1.tenancy.")
        ]
        if len(tenancy_resources) != 1 or tenancy_resources[0].action_type != "CREATED":
            raise ValueError("CREATED_CHILD_RESOURCE_REQUIRED")
        identifier = TypeAdapter(TenancyOcid).validate_python(tenancy_resources[0].identifier)
        if identifier == snapshot.parent_tenancy_ocid:
            raise ValueError("CHILD_CANNOT_BE_PARENT")
        children = [child for child in snapshot.tenancies if child.tenancy_ocid == identifier]
        if len(children) != 1 or children[0].lifecycle_state != "ACTIVE":
            raise ValueError("CREATED_CHILD_NOT_VISIBLE")
        if children[0].name != request.name:
            raise ValueError("CREATION_LINK_CHANGED")
        return CreatedChildBinding(
            request_key=request.request_key,
            parent_tenancy_ocid=snapshot.parent_tenancy_ocid,
            organization_id=snapshot.organization_id,
            work_request_id=work.id,
            tenancy_ocid=identifier,
            observed_name=children[0].name,
            requested_home_region=request.home_region,
        )
    except Exception:
        raise ChildCreationBlocked("CHILD_CREATION_RECONCILIATION_REQUIRED") from None
