"""Prove OCI submission, routing, scope and unknown-outcome safety without live writes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import oci
import pytest
from pydantic import ValidationError

from otm.email_policy import MailPolicy
from otm.providers.creation_oci import (
    ChildCreationBlocked,
    ChildCreationNameTaken,
    ChildCreationRequest,
    OciChildCreation,
)
from otm.providers.discovery_oci import DiscoveredTenancy, DiscoverySnapshot
from otm.tenancies.views import CreationRegion


# Supply a verified synthetic parent and a frozen redirected activation route for each scenario.
def setup_creation():
    policy = MailPolicy(environment="local", email_override="activation@example.test")
    request = ChildCreationRequest(
        request_key=UUID(int=1),
        name="otmpilotexample",
        home_region="us-ashburn-1",
        activation=policy.route("owner@example.test"),
    )
    snapshot = DiscoverySnapshot(
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
        organization_id="synthetic-org",
        observed_at=datetime.now(UTC),
        regions=(CreationRegion(identifier="us-ashburn-1", name="Ashburn"),),
        tenancies=(),
    )
    discovery, client = Mock(), Mock()
    discovery.discover.return_value = snapshot
    client.create_child_tenancy.return_value = SimpleNamespace(
        status=202,
        headers={"opc-request-id": "synthetic-request", "opc-work-request-id": "synthetic-work"},
    )
    return (
        request,
        discovery,
        client,
        OciChildCreation(discovery, client, lambda: policy, transport_guard=Mock()),
    )


# Verify the mocked SDK call binds the parent, reviewed inputs and stable retry token.
def test_exact_single_create_and_preflight():
    request, discovery, client, facade = setup_creation()
    assert facade.preflight(request).parent_tenancy_ocid == "ocid1.tenancy.oc1..syntheticparent"
    client.assert_not_called()
    result = facade.submit(request)
    assert result.request_key == request.request_key and result.work_request_id == "synthetic-work"
    assert result.request_id == "synthetic-request"
    args, kwargs = client.create_child_tenancy.call_args
    assert oci.util.to_dict(args[0]) == {
        "compartment_id": "ocid1.tenancy.oc1..syntheticparent",
        "tenancy_name": "otmpilotexample",
        "home_region": "us-ashburn-1",
        "admin_email": "activation@example.test",
        "policy_name": None,
        "governance_status": None,
        "subscription_id": None,
        "features": None,
    }
    assert kwargs["opc_retry_token"] == str(request.request_key) == kwargs["opc_request_id"]
    assert isinstance(kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
    assert len(client.method_calls) == 1
    assert discovery.discover.call_count == 2


# Invalid syntax cannot reach discovery or an external create call.
@pytest.mark.parametrize("name", ["UpperCase", "has_underscore", "space name", "", "x" * 51, "a\n"])
def test_create_name_subset(name):
    request, _, client, _ = setup_creation()
    with pytest.raises(ValidationError):
        ChildCreationRequest.model_validate({**request.model_dump(), "name": name})
    client.create_child_tenancy.assert_not_called()


# Name collisions, unavailable discovery, unsubscribed regions and route changes block egress.
@pytest.mark.parametrize("failure", ["region", "name", "discovery", "mail", "missing-mail"])
def test_preflight_blocks_before_write(failure):
    request, discovery, client, facade = setup_creation()
    if failure == "region":
        request = request.model_copy(update={"home_region": "us-phoenix-1"})
    elif failure == "name":
        discovery.discover.return_value = discovery.discover.return_value.model_copy(
            update={
                "tenancies": (
                    DiscoveredTenancy(
                        tenancy_ocid="ocid1.tenancy.oc1..existing",
                        name=request.name.upper(),
                        lifecycle_state="CREATING",
                    ),
                )
            }
        )
    elif failure == "discovery":
        discovery.discover.side_effect = RuntimeError("private SDK diagnostics")
    elif failure == "missing-mail":
        policy = MailPolicy(environment="production")
        request = request.model_copy(update={"activation": policy.route(None)})
        facade.mail_policy = lambda: policy
    else:
        facade.mail_policy = lambda: MailPolicy(
            environment="local", email_override="changed@example.test"
        )
    with pytest.raises(
        ChildCreationBlocked,
        match=(
            "^CHILD_CREATION_NAME_TAKEN$"
            if failure == "name"
            else "^CHILD_CREATION_PREFLIGHT_FAILED$"
        ),
    ):
        facade.submit(request)
    client.create_child_tenancy.assert_not_called()


# A same-name inventory from another organization cannot bypass the frozen parent-scope guard.
def test_inventory_name_collision_cannot_bypass_frozen_scope_guard():
    request, discovery, client, facade = setup_creation()
    discovery.discover.return_value = discovery.discover.return_value.model_copy(
        update={
            "organization_id": "another-organization",
            "tenancies": (
                DiscoveredTenancy(
                    tenancy_ocid="ocid1.tenancy.oc1..otherchild",
                    name=request.name,
                    lifecycle_state="ACTIVE",
                ),
            ),
        }
    )
    guard = Mock(side_effect=ChildCreationBlocked("OCI_CREATION_SCOPE_CHANGED"))
    with pytest.raises(ChildCreationBlocked, match="^CHILD_CREATION_PREFLIGHT_FAILED$") as captured:
        facade.submit(request, before_send=guard)
    assert not isinstance(captured.value, ChildCreationNameTaken)
    guard.assert_called_once_with(discovery.discover.return_value)
    client.create_child_tenancy.assert_not_called()


# Only an affirmative response to this one create may release a rejected name for correction.
@pytest.mark.parametrize(
    "damage",
    [None, "named", "generic", "other_name", "code", "status", "accepted", "location", "oversize"],
)
def test_create_time_name_conflict_requires_specific_unambiguous_rejection(damage):
    request, _, client, facade = setup_creation()
    status, code, headers = 400, "InvalidParameter", {}
    message = "Cloud account name already exists."
    if damage == "named":
        message = f"Tenancy name '{request.name}' already exists."
    elif damage == "generic":
        message = "InvalidParameter"
    elif damage == "other_name":
        message = "Tenancy name 'anotherchild' already exists."
    elif damage == "code":
        code = "NotAuthenticated"
    elif damage == "status":
        status = 500
    elif damage in {"accepted", "location"}:
        headers = {"Opc-Work-Request-Id" if damage == "accepted" else "Location": "accepted"}
    elif damage == "oversize":
        message = "x" * 2049
    client.create_child_tenancy.side_effect = oci.exceptions.ServiceError(
        status, code, headers, message
    )
    expected = ChildCreationNameTaken if damage in {None, "named"} else ChildCreationBlocked
    with pytest.raises(expected) as caught:
        facade.submit(request)
    assert str(caught.value) == (
        "CHILD_CREATION_NAME_TAKEN"
        if damage in {None, "named"}
        else "CHILD_CREATION_OUTCOME_UNKNOWN"
    )
    if isinstance(caught.value, ChildCreationNameTaken):
        assert caught.value.not_sent is False
    client.create_child_tenancy.assert_called_once()


# The pinned SDK's actual error/header conversion must preserve duplicate and acceptance evidence.
@pytest.mark.parametrize("response_kind", ["duplicate", "accepted", "unknown"])
def test_pinned_sdk_response_headers_keep_duplicate_classification_conservative(response_kind):
    from oci._vendor.requests import Response
    from oci.base_client import BaseClient

    request, _, client, facade = setup_creation()
    response = Response()
    response.status_code = 409
    response.headers["opc-request-id"] = "synthetic-response"
    if response_kind == "accepted":
        response.headers["OPC-WORK-REQUEST-ID"] = "synthetic-work"
    message = (
        "InvalidParameter" if response_kind == "unknown" else "Cloud account name already exists."
    )
    with pytest.raises(oci.exceptions.ServiceError) as captured:
        BaseClient.raise_service_error(None, Mock(), response, "Conflict", message)
    assert not isinstance(captured.value.headers, dict)
    client.create_child_tenancy.side_effect = captured.value
    expected = (
        "CHILD_CREATION_NAME_TAKEN"
        if response_kind == "duplicate"
        else "CHILD_CREATION_OUTCOME_UNKNOWN"
    )
    with pytest.raises(ChildCreationBlocked, match=expected):
        facade.submit(request)
    client.create_child_tenancy.assert_called_once()


# Any ambiguous external response needs reconciliation; the adapter neither resubmits nor deletes.
@pytest.mark.parametrize("failure", ["timeout", "status", "headers"])
def test_unknown_outcome_never_retried(failure):
    request, _, client, facade = setup_creation()
    if failure == "timeout":
        client.create_child_tenancy.side_effect = TimeoutError("private SDK diagnostics")
    elif failure == "status":
        client.create_child_tenancy.return_value.status = 200
    else:
        client.create_child_tenancy.return_value.headers = {"opc-request-id": "\n"}
    with pytest.raises(ChildCreationBlocked, match="^CHILD_CREATION_OUTCOME_UNKNOWN$"):
        facade.submit(request)
    assert len(client.method_calls) == 1


# Discovery latency must not let a changed routing policy send to the previous test mailbox.
def test_mail_policy_rechecked_after_discovery():
    request, discovery, client, facade = setup_creation()
    policies = [
        MailPolicy(environment="local", email_override="activation@example.test"),
        MailPolicy(environment="local", email_override="changed@example.test"),
    ]
    facade.mail_policy = Mock(side_effect=policies)
    with pytest.raises(ChildCreationBlocked, match="^CHILD_CREATION_PREFLIGHT_FAILED$"):
        facade.submit(request)
    discovery.discover.assert_called_once()
    client.create_child_tenancy.assert_not_called()


# Only a successful parent-bound creation work request can connect an OCI child to the intent.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "pending",
        "key",
        "missing",
        "parent",
        "type",
        "failed",
        "resources",
        "action",
        "self",
        "invisible",
        "name",
    ],
)
def test_created_child_exact_work_request_binding(damage):
    from otm.providers.creation_oci import ChildCreationSubmission, observe_created_child

    request, discovery, client, facade = setup_creation()
    child = "ocid1.tenancy.oc1..actualsyntheticchild"
    discovery.discover.return_value = discovery.discover.return_value.model_copy(
        update={
            "tenancies": (
                DiscoveredTenancy(tenancy_ocid=child, name=request.name, lifecycle_state="ACTIVE"),
            )
        }
    )
    submission = ChildCreationSubmission(
        request_key=request.request_key, work_request_id="synthetic-work"
    )
    work = SimpleNamespace(
        id="synthetic-work",
        compartment_id="ocid1.tenancy.oc1..syntheticparent",
        operation_type="CREATE_CHILD_TENANCY",
        status="SUCCEEDED",
        resources=[SimpleNamespace(identifier=child, action_type="CREATED")],
    )
    work_requests = Mock()
    work_requests.get_work_request.return_value = SimpleNamespace(data=work)
    if damage == "pending":
        work.status = "IN_PROGRESS"
        discovery.discover.side_effect = TimeoutError("inventory temporarily unavailable")
    elif damage == "key":
        submission = submission.model_copy(update={"request_key": UUID(int=3)})
    elif damage == "missing":
        submission = submission.model_copy(update={"work_request_id": None})
    elif damage == "parent":
        work.compartment_id = "ocid1.tenancy.oc1..foreign"
    elif damage == "type":
        work.operation_type = "CREATE_SENDER_INVITATION"
    elif damage == "failed":
        work.status = "FAILED"
    elif damage == "resources":
        work.resources = []
    elif damage == "action":
        work.resources[0].action_type = "UPDATED"
    elif damage == "self":
        work.resources[0].identifier = work.compartment_id
    elif damage == "name":
        discovery.discover.return_value = discovery.discover.return_value.model_copy(
            update={
                "tenancies": (
                    DiscoveredTenancy(
                        tenancy_ocid=child, name="different-child-name", lifecycle_state="ACTIVE"
                    ),
                )
            }
        )
    elif damage == "invisible":
        discovery.discover.return_value = discovery.discover.return_value.model_copy(
            update={"tenancies": ()}
        )
    if damage is None:
        result = observe_created_child(
            discovery,
            work_requests,
            request,
            submission,
            expected_parent="ocid1.tenancy.oc1..syntheticparent",
            expected_organization="synthetic-org",
        )
        assert result.tenancy_ocid == child and result.observed_name == request.name
        assert result.requested_home_region == request.home_region
    elif damage == "pending":
        assert (
            observe_created_child(
                discovery,
                work_requests,
                request,
                submission,
                expected_parent="ocid1.tenancy.oc1..syntheticparent",
                expected_organization="synthetic-org",
            )
            is None
        )
    else:
        with pytest.raises(ChildCreationBlocked, match="^CHILD_CREATION_RECONCILIATION_REQUIRED$"):
            observe_created_child(
                discovery,
                work_requests,
                request,
                submission,
                expected_parent="ocid1.tenancy.oc1..syntheticparent",
                expected_organization="synthetic-org",
            )
    client.create_child_tenancy.assert_not_called()


# The final authority callback may wait on locks, so routing must be reloaded after it returns.
def test_routing_change_during_authority_check_blocks_create():
    request, discovery, client, facade = setup_creation()
    policy = [facade.mail_policy()]
    facade.mail_policy = lambda: policy[0]

    # Simulate a configuration replacement while dispatch waits for its last authority lock.
    def changed(_):
        policy[0] = MailPolicy(environment="local", email_override="changed@example.test")

    with pytest.raises(ChildCreationBlocked, match="CHILD_CREATION_PREFLIGHT_FAILED"):
        facade.submit(request, before_send=changed)
    client.create_child_tenancy.assert_not_called()


# Permit the operator's dash pilot unchanged; OCI, not a local mock, decides global availability.
def test_hyphenated_name_is_sent_unchanged_without_extra_requests():
    request, discovery, client, facade = setup_creation()
    request = ChildCreationRequest.model_validate(
        {**request.model_dump(), "name": "synthetic-child-1"}
    )
    facade.submit(request)
    assert client.create_child_tenancy.call_count == 1
    assert client.create_child_tenancy.call_args.args[0].tenancy_name == "synthetic-child-1"
