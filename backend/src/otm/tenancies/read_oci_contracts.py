"""Sanitized read-only OCI observation diagnostics, separate from uncertain mutation receipts."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from otm.contracts import Contract


# No provider body, URL, headers, account name or credential enters a public operation event.
class OciReadEvidence(Contract):
    contract_version: Literal["oci-read-1"] = "oci-read-1"
    safe_code: Literal[
        "OCI_CREATION_OBSERVATION_UNAVAILABLE",
        "OCI_CREATION_OBSERVATION_PENDING",
        "OCI_CREATION_OBSERVATION_VERIFIED",
        "OCI_REGISTRY_UNAVAILABLE",
        "OCI_CREATION_PREFLIGHT_BLOCKED",
    ] = "OCI_CREATION_OBSERVATION_UNAVAILABLE"
    operation_id: UUID
    operation: Literal[
        "get_work_request",
        "organization_discovery",
        "child_observation",
        "registry_publication",
        "dispatch_preflight",
    ]
    http_status: int | None = Field(default=None, ge=400, le=599)
