"""Closed nonsecret OCI creation inputs, acceptance and exact work-request bindings."""

from typing import Annotated
from uuid import UUID

from pydantic import Field

from otm.contracts import Contract, Text
from otm.email_policy import EmailRoute
from otm.providers.inspection_contracts import TenancyOcid


# Bind reviewed human input to a persisted intent; never generate or reserve a name automatically.
class ChildCreationRequest(Contract):
    request_key: UUID
    # Atlas admits lowercase letters, digits and internal dashes, maximum 50 characters.
    name: Annotated[str, Field(pattern=r"^[a-z](?:[a-z0-9-]{0,48}[a-z0-9])?$")]
    home_region: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{2,63}$")]
    activation: EmailRoute = Field(repr=False)


# Submission is not a created tenancy; only later parent-bound readback can bind an actual OCID.
class ChildCreationSubmission(Contract):
    request_key: UUID
    request_id: Text | None = None
    work_request_id: Text | None = None


# A completed work request identifies the exact created child; names cannot establish this link.
class CreatedChildBinding(Contract):
    request_key: UUID
    parent_tenancy_ocid: TenancyOcid
    organization_id: Text
    work_request_id: Text
    tenancy_ocid: TenancyOcid
    observed_name: Text
    # Home region remains a request until child-bootstrap inspection independently verifies it.
    requested_home_region: Text


# Bind a transferred child to its reviewed destination and operation without creation lineage.
class ImportedChildBinding(Contract):
    request_key: UUID
    parent_tenancy_ocid: TenancyOcid
    organization_id: Text
    tenancy_ocid: TenancyOcid
    observed_name: Text
    # This operator-supplied region becomes authoritative only after signed child readback.
    requested_home_region: Text


ChildBinding = CreatedChildBinding | ImportedChildBinding
