"""Model the pinned Organizations SDK without creating or deleting any tenancy."""

from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest

from otm.providers.termination_oci import (
    OciChildTermination,
    TerminationRejected,
    TerminationTarget,
    TerminationUncertain,
)


# Keep organization, child, transport and the durable egress callback independently inspectable.
@pytest.fixture
def termination():
    target = TerminationTarget(
        operation_id=uuid4(),
        organization_id="test-organization",
        parent_tenancy_ocid="ocid1.tenancy.oc1..exampleparent",
        child_tenancy_ocid="ocid1.tenancy.oc1..examplechild",
    )
    client, writer, guard, claim = Mock(), Mock(), Mock(), Mock()
    parent = NS(
        id=target.organization_id,
        compartment_id=target.parent_tenancy_ocid,
        lifecycle_state="ACTIVE",
    )
    child = NS(
        tenancy_id=target.child_tenancy_ocid,
        role="CHILD",
        lifecycle_state="ACTIVE",
        is_approved_for_transfer=False,
    )
    client.list_organizations.return_value = NS(
        data=oci.tenant_manager_control_plane.models.OrganizationCollection(items=[parent]),
        headers={},
    )
    client.get_organization_tenancy.return_value = NS(data=child, headers={"etag": "test-etag"})
    writer.delete_organization_tenancy.return_value = NS(
        status=204, data=None, headers={"opc-request-id": "correlation"}
    )
    transport, writer_guard = Mock(), Mock()
    return NS(
        target=target,
        client=client,
        writer=writer,
        writer_guard=writer_guard,
        prepare_writer=Mock(return_value=(writer, writer_guard)),
        parent=parent,
        child=child,
        guard=guard,
        claim=claim,
        transport=transport,
        provider=OciChildTermination(client, transport_guard=transport),
    )


# An exact scoped response and post-write observation use one DELETE and three GETs.
@pytest.mark.parametrize("etag", [None, "test-etag"])
def test_termination_single_conditional_send_and_readback(termination, etag):
    c = termination
    c.client.get_organization_tenancy.return_value.headers = {"etag": etag}
    receipt = c.provider.initiate(
        c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
    )
    c.claim.assert_called_once_with()
    c.transport.assert_called_once_with(c.writer)
    c.writer_guard.assert_called_once_with()
    c.client.delete_organization_tenancy.assert_not_called()
    args, options = c.writer.delete_organization_tenancy.call_args
    assert args == (c.target.child_tenancy_ocid,)
    assert options.get("if_match") == etag
    assert options["opc_request_id"] == options["opc_retry_token"] == str(c.target.operation_id)
    assert isinstance(options["retry_strategy"], oci.retry.NoneRetryStrategy)
    assert receipt.request_id == "correlation" and receipt.target == c.target
    c.child.lifecycle_state = "DELETING"
    assert c.provider.initiated(receipt, c.guard)
    assert c.client.list_organizations.call_args.args == (c.target.parent_tenancy_ocid,)
    assert c.client.list_organizations.call_count == 1
    assert c.client.get_organization_tenancy.call_count == 2
    assert c.writer.delete_organization_tenancy.call_count == 1


# A transient child lookup retries alone and an intervening authority revocation prevents egress.
@pytest.mark.parametrize("revoked", [False, True])
def test_termination_retries_only_the_throttled_read(termination, revoked):
    c = termination
    child = c.client.get_organization_tenancy.return_value
    throttled = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "test throttling")
    c.client.get_organization_tenancy.side_effect = (throttled, child)
    if revoked:
        c.guard.side_effect = [None, None, ValueError("revoked")]
        with pytest.raises(ValueError, match="revoked"):
            c.provider.initiate(
                c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
            )
    else:
        c.provider.initiate(
            c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
        )
    assert c.client.list_organizations.call_count == 1
    assert c.client.get_organization_tenancy.call_count == (1 if revoked else 2)
    assert c.writer.delete_organization_tenancy.call_count == int(not revoked)


# A wrong owner, changed shape or failed dispatch fence must not touch another tenancy.
@pytest.mark.parametrize(
    "fault", ["parent", "page", "child", "role", "state", "transfer", "etag", "claim"]
)
def test_termination_preflight_failures_send_nothing(termination, fault):
    c = termination
    if fault == "parent":
        c.parent.compartment_id = c.target.child_tenancy_ocid
    elif fault == "page":
        c.client.list_organizations.return_value.headers = {"opc-next-page": "synthetic"}
    elif fault == "child":
        c.child.tenancy_id = c.target.parent_tenancy_ocid
    elif fault == "role":
        c.child.role = "PARENT"
    elif fault == "state":
        c.child.lifecycle_state = "DELETING"
    elif fault == "transfer":
        c.child.is_approved_for_transfer = True
    elif fault == "etag":
        c.client.get_organization_tenancy.return_value.headers = {"etag": "*"}
    else:
        c.claim.side_effect = ValueError("OCI_TERMINATION_CLAIM_REVOKED")
    with pytest.raises(ValueError, match="OCI_TERMINATION_"):
        c.provider.initiate(
            c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
        )
    c.writer.delete_organization_tenancy.assert_not_called()


# Only the exact refusal codes with OCI correlation prove that this DELETE was rejected.
@pytest.mark.parametrize(
    ("status", "code", "request_id", "exception"),
    [
        (400, "InvalidParameter", "refusal", TerminationRejected),
        (401, "NotAuthenticated", "refusal", TerminationRejected),
        (403, "NotAuthorized", "refusal", TerminationRejected),
        (412, "NoEtagMatch", "refusal", TerminationRejected),
        (403, "NotAuthorized", None, TerminationUncertain),
        (403, "Other", "refusal", TerminationUncertain),
        (404, "NotAuthorizedOrNotFound", "refusal", TerminationUncertain),
        (429, "TooManyRequests", "refusal", TerminationUncertain),
        (500, "InternalError", "refusal", TerminationUncertain),
    ],
)
def test_termination_rejection_requires_explicit_oci_response(
    termination, status, code, request_id, exception
):
    c = termination
    headers = {"opc-request-id": request_id} if request_id else {}
    c.writer.delete_organization_tenancy.side_effect = oci.exceptions.ServiceError(
        status, code, headers, "synthetic response"
    )
    with pytest.raises(exception):
        c.provider.initiate(
            c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
        )
    c.claim.assert_called_once()
    c.writer.delete_organization_tenancy.assert_called_once()


# OCI errors, missing correlation and nonempty bodies cannot serve as accepted receipts.
@pytest.mark.parametrize(
    "fault", [404, 429, 500, "missing_header", "body", "not_ready", "unexpected_lifecycle"]
)
def test_termination_uncertainty_keeps_single_send(termination, fault):
    c = termination
    if isinstance(fault, int):
        c.writer.delete_organization_tenancy.side_effect = oci.exceptions.ServiceError(
            fault, "test-error", {}, "synthetic OCI response"
        )
    elif fault == "missing_header":
        c.writer.delete_organization_tenancy.return_value.headers = {}
    elif fault == "body":
        c.writer.delete_organization_tenancy.return_value.data = {}
    if fault == "unexpected_lifecycle":
        receipt = c.provider.initiate(
            c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
        )
        c.child.lifecycle_state = "CREATING"
        with pytest.raises(ValueError, match="OCI_TERMINATION_PARENT_STATE_UNVERIFIED"):
            c.provider.initiated(receipt, c.guard)
    elif fault == "not_ready":
        receipt = c.provider.initiate(
            c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
        )
        assert not c.provider.initiated(receipt, c.guard)
        c.client.get_organization_tenancy.side_effect = oci.exceptions.ServiceError(
            404, "NotAuthorizedOrNotFound", {}, "synthetic"
        )
        with pytest.raises(ValueError):
            c.provider.initiated(receipt, c.guard)
    else:
        with pytest.raises(TerminationUncertain):
            c.provider.initiate(
                c.target, read_guard=c.guard, before_send=c.claim, prepare_writer=c.prepare_writer
            )
    assert c.writer.delete_organization_tenancy.call_count == 1


# Parent and simulated children cannot get to the provider transport.
def test_termination_target_refuses_parent_and_simulator(termination):
    c = termination
    for child in (c.target.parent_tenancy_ocid, "ocid1.tenancy.oc1..otmsim123"):
        with pytest.raises(ValueError, match="OCI_TERMINATION_TARGET_INVALID"):
            TerminationTarget.model_validate(
                c.target.model_copy(update={"child_tenancy_ocid": child})
            )


# Independently verify the acknowledged child work request before checking stale parent state.
@pytest.mark.parametrize(
    "result", ["accepted", "pending", "forbidden", "foreign", "wrong_kind", "failed", "429"]
)
def test_terminate_verifies_exact_work_request(termination, monkeypatch, result):
    c = termination
    from otm.providers.termination_oci import TerminationReceipt, TerminationWorkRequest

    receipt = TerminationReceipt(
        target=c.target, status=202, request_id="response", work_request_id="work-request"
    )
    config, signer = {"region": "us-phoenix-1", "tenancy": c.target.child_tenancy_ocid}, Mock()
    c.writer.base_client = NS(config=config, signer=signer)
    factory = Mock()
    fn = factory.return_value.get_work_request
    work = NS(
        id=receipt.work_request_id,
        compartment_id=c.target.child_tenancy_ocid,
        operation_type="SOFT_TERMINATE_TENANCY",
        status="IN_PROGRESS",
        resources=[NS(identifier=c.target.child_tenancy_ocid)],
    )
    response = NS(data=work, status=200)
    fn.return_value = response
    monkeypatch.setattr(oci.tenant_manager_control_plane, "WorkRequestClient", factory)
    if result == "pending":
        work.resources = []
    elif result == "forbidden":
        fn.side_effect = oci.exceptions.ServiceError(403, "NotAuthorized", {}, "synthetic")
    elif result == "foreign":
        work.resources = [NS(identifier=c.target.parent_tenancy_ocid)]
    elif result == "wrong_kind":
        work.operation_type = "CREATE"
    elif result == "failed":
        work.status = "FAILED"
    elif result == "429":
        monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", Mock())
        fn.side_effect = [
            oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
            response,
        ]
    if result in {"foreign", "wrong_kind", "failed"}:
        with pytest.raises(ValueError, match="OCI_TERMINATION_WORK_REQUEST_UNVERIFIED"):
            c.provider.initiated(receipt, c.guard, prepare_writer=c.prepare_writer)
        c.client.get_organization_tenancy.assert_not_called()
    else:
        c.child.lifecycle_state = "DELETING"
        proof = c.provider.initiated(receipt, c.guard, prepare_writer=c.prepare_writer)
        if result in {"accepted", "429"}:
            assert isinstance(proof, TerminationWorkRequest)
            assert proof.work_request_id == receipt.work_request_id
            assert proof.child_tenancy_ocid == c.target.child_tenancy_ocid
            c.client.get_organization_tenancy.assert_not_called()
        else:
            assert proof is True
            c.client.get_organization_tenancy.assert_called_once()
    assert fn.call_count == (2 if result == "429" else 1)
    assert fn.call_args.args == (receipt.work_request_id,)
    assert factory.call_args.args == (config,) and factory.call_args.kwargs["signer"] is signer
    c.writer.delete_organization_tenancy.assert_not_called()
