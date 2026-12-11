"""Verify import attachment using only synthetic destination-side OCI responses."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import oci
import pytest

from otm.providers import read_backoff_oci
from otm.providers.import_parent_oci import observe_import_parent
from otm.providers.inspection_contracts import InspectionTarget

PARENT = "ocid1.tenancy.oc1..syntheticdestination"
CHILD = "ocid1.tenancy.oc1..syntheticexternalchild"
ORGANIZATION = "ocid1.organization.oc1..syntheticdestination"
OBSERVED = datetime(2026, 12, 9, tzinfo=UTC)


# Model the destination's active organization and exact child, with no mutation or source API.
@pytest.fixture
def attachment(monkeypatch):
    organizations = Mock(spec=["list_organizations", "get_organization_tenancy"])
    parent = SimpleNamespace(id=ORGANIZATION, compartment_id=PARENT, lifecycle_state="ACTIVE")
    child = oci.tenant_manager_control_plane.models.OrganizationTenancy(
        tenancy_id=CHILD, name="synthetic-external", role="CHILD", lifecycle_state="ACTIVE"
    )
    organizations.list_organizations.return_value = SimpleNamespace(
        data=SimpleNamespace(items=[parent]), headers={}
    )
    organizations.get_organization_tenancy.return_value = SimpleNamespace(data=child)
    target = InspectionTarget(
        parent_tenancy_ocid=PARENT, tenancy_ocid=CHILD, organization_id=ORGANIZATION
    )
    pause = Mock()
    monkeypatch.setattr(read_backoff_oci, "read_sleep", pause)
    return organizations, target, Mock(), Mock(return_value=OBSERVED), pause


# Prove positive attachment with exactly two destination reads and one owner for retries.
def test_import_confirms_exact_active_destination_child(attachment):
    organizations, target, guard, clock, pause = attachment
    result = observe_import_parent(organizations, target, guard, clock)
    assert result.model_dump() == {
        **target.model_dump(),
        "observed_name": "synthetic-external",
        "observed_at": OBSERVED,
    }
    parent, child = organizations.mock_calls
    assert parent[0] == "list_organizations" and parent.args == (PARENT,)
    assert parent.kwargs["limit"] == 2
    assert child[0] == "get_organization_tenancy" and child.args == (ORGANIZATION, CHILD)
    assert all(
        isinstance(call.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
        for call in (parent, child)
    )
    assert guard.call_count == 3
    pause.assert_not_called()


# Stop before the child lookup for missing, ambiguous, foreign, or inactive parent evidence.
@pytest.mark.parametrize("problem", ["paging", "missing", "organization", "parent", "inactive"])
def test_import_rejects_unverified_destination_parent(attachment, problem):
    organizations, target, guard, clock, pause = attachment
    response = organizations.list_organizations.return_value
    parent = response.data.items[0]
    if problem == "paging":
        response.headers["opc-next-page"] = "another-page"
    elif problem == "missing":
        response.data.items.clear()
    elif problem == "organization":
        parent.id = "foreign-organization"
    elif problem == "parent":
        parent.compartment_id = CHILD
    else:
        parent.lifecycle_state = "INACTIVE"
    with pytest.raises(ValueError, match="OCI_IMPORT_ATTACHMENT_UNVERIFIED"):
        observe_import_parent(organizations, target, guard, clock)
    organizations.get_organization_tenancy.assert_not_called()
    pause.assert_not_called()


# Never treat a foreign, inactive, detached, or parent record as an importable child.
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenancy_id", PARENT),
        ("role", "PARENT"),
        ("lifecycle_state", "CREATING"),
        ("time_left", OBSERVED),
    ],
)
def test_import_rejects_unverified_child(attachment, field, value):
    organizations, target, guard, clock, pause = attachment
    setattr(organizations.get_organization_tenancy.return_value.data, field, value)
    with pytest.raises(ValueError, match="OCI_IMPORT_ATTACHMENT_UNVERIFIED"):
        observe_import_parent(organizations, target, guard, clock)
    pause.assert_not_called()


# Guard expiry and protected targets both stop before the next provider request.
def test_import_requires_current_distinct_target_authority(attachment):
    organizations, target, guard, clock, _pause = attachment
    with pytest.raises(ValueError, match="OCI_IMPORT_TARGET_UNVERIFIED"):
        observe_import_parent(
            organizations, target.model_copy(update={"tenancy_ocid": PARENT}), guard, clock
        )
    with pytest.raises(ValueError, match="OCI_IMPORT_TARGET_UNVERIFIED"):
        observe_import_parent(organizations, target, None, clock)
    for timeline in ((0, 30), (0, 0, 30)):
        with pytest.raises(ValueError, match="OCI_IMPORT_ATTACHMENT_UNVERIFIED"):
            observe_import_parent(
                organizations, target, guard, clock, elapsed=iter(timeline).__next__
            )
    assert organizations.mock_calls == []


# Throttling repeats the exact child GET, retaining the completed parent read; revocation stops it.
@pytest.mark.parametrize("revoked", [False, True])
def test_import_child_retry_keeps_verified_parent(attachment, revoked):
    organizations, target, guard, clock, pause = attachment
    child = organizations.get_organization_tenancy
    child.side_effect = [
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
        child.return_value,
    ]
    if revoked:
        guard.side_effect = [None, None, PermissionError("revoked")]
        with pytest.raises(ValueError, match="OCI_IMPORT_ATTACHMENT_UNVERIFIED"):
            observe_import_parent(organizations, target, guard, clock)
        assert child.call_count == 1
    else:
        assert observe_import_parent(organizations, target, guard, clock).tenancy_ocid == CHILD
        assert child.call_count == 2
        assert child.call_args_list[0].args == child.call_args_list[1].args
    organizations.list_organizations.assert_called_once()
    pause.assert_called_once()


# An absent or denied child is unverified, while sustained throttling stops at the bounded limit.
@pytest.mark.parametrize(("status", "count"), [(401, 1), (404, 1), (429, 4)])
def test_import_read_failure_is_bounded_and_sanitized(attachment, status, count):
    organizations, target, guard, clock, pause = attachment
    child = organizations.get_organization_tenancy
    child.side_effect = oci.exceptions.ServiceError(status, "synthetic", {}, "private response")
    with pytest.raises(ValueError, match="^OCI_IMPORT_ATTACHMENT_UNVERIFIED$"):
        observe_import_parent(organizations, target, guard, clock)
    assert child.call_count == count and pause.call_count == count - 1
    organizations.list_organizations.assert_called_once()
