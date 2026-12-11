"""Authorize termination only from authentic, matching OCI creation and registry evidence."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest

from otm.operations.contracts import canonical_hash
from otm.providers.creation_contracts import ChildCreationSubmission, CreatedChildBinding
from otm.storage.organization import OrganizationConflict
from otm.tenancies.creation_contracts import OciCreationEvidence
from otm.tenancies.registry_oci import OciPendingRegistryEvidence
from otm.tenancies.termination_source_oci import require_registered_child


# Generate both typed receipts for one disposable child without obtaining provider access.
@pytest.fixture
def origin():
    workspace, source, event = "termination-lab", uuid4(), uuid4()
    created_at = datetime(2030, 1, 1, tzinfo=UTC)
    child = CreatedChildBinding(
        request_key=source,
        parent_tenancy_ocid="ocid1.tenancy.oc1..testparent",
        tenancy_ocid="ocid1.tenancy.oc1..testchild",
        organization_id="test-org",
        work_request_id="request",
        observed_name="disposable",
        requested_home_region="us-ashburn-1",
    )
    evidence = OciCreationEvidence(
        request_key=source,
        attempt_id=uuid4(),
        safe_code="OCI_CREATE_VERIFIED",
        child=child,
        submission=ChildCreationSubmission(
            request_key=source, work_request_id=child.work_request_id
        ),
    )
    registry = OciPendingRegistryEvidence(
        workspace_id=workspace,
        operation_id=source,
        intent_event_id=uuid4(),
        creation_event_id=event,
        tenancy_id=uuid4(),
        association_id=uuid4(),
        person_id=uuid4(),
        baseline_id=uuid4(),
        child=child,
        registered_at=created_at,
    )
    row = dict(
        workspace_id=workspace,
        id=registry.tenancy_id,
        provider_mode="oci",
        origin="create",
        tenancy_ocid=child.tenancy_ocid,
        organization_id=child.organization_id,
        parent_tenancy_ocid=child.parent_tenancy_ocid,
        home_region=child.requested_home_region,
        created_at=created_at,
    )
    policy = NS(
        workspace_id=workspace,
        organization_id=child.organization_id,
        parent_tenancy_ocid=child.parent_tenancy_ocid,
    )
    record = dict(
        source_operation=source,
        creation_event=event,
        registry=registry.model_dump(mode="json"),
        creation=evidence.model_dump(mode="json"),
    )
    record.update(
        registry_hash=canonical_hash(record["registry"]),
        creation_hash=canonical_hash(record["creation"]),
    )
    connection = Mock()
    found = connection.execute.return_value.mappings.return_value.one_or_none
    found.return_value = record
    return NS(
        workspace=workspace,
        record=record,
        row=row,
        source=source,
        connection=connection,
        policy=policy,
        found=found,
    )


# Names, imported origin, on-disk corruption and mismatched receipts cannot widen the target.
@pytest.mark.parametrize(
    "damage", [None, "imported", "parent", "unrecorded", "tampered", "region", "receipt"]
)
def test_termination_requires_a_single_matching_creation_source(origin, damage):
    c = origin
    if damage == "imported":
        c.row["origin"] = "import"
        c.connection.scalar.return_value = None
    elif damage == "parent":
        c.row["tenancy_ocid"] = c.policy.parent_tenancy_ocid
    elif damage == "unrecorded":
        c.found.return_value = None
    elif damage == "tampered":
        c.record["creation_hash"] = "0" * 64
    elif damage == "region":
        c.row["home_region"] = "us-phoenix-1"
    elif damage == "receipt":
        c.record["creation_event"] = uuid4()
    if damage:
        with pytest.raises(OrganizationConflict, match="REGISTERED_CHILD_REQUIRED"):
            require_registered_child(c.connection, c.workspace, c.row, c.policy)
        if damage in {"imported", "parent"}:
            c.connection.execute.assert_not_called()
    else:
        assert require_registered_child(c.connection, c.workspace, c.row, c.policy) == c.source


# Import lineage uses the same database proof for preview, admission and worker dispatch.
def test_termination_accepts_verified_import_source(origin):
    origin.row["origin"] = "import"
    origin.connection.scalar.return_value = origin.source
    assert (
        require_registered_child(origin.connection, origin.workspace, origin.row, origin.policy)
        == origin.source
    )
    origin.connection.execute.assert_not_called()
