"""A replacement can retire only its original, locally owned recovery account."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from test_onboarding_identity_oci import identity_case

from otm.providers import recovery_user_cutover_oci as cutover


# Supply independently identified synthetic accounts so tests can detect cross-account mutations.
def recovery_case():
    c = identity_case("recovery")
    c.old = c.writer._binding(c.user, c.request)
    c.automation = c.old.model_copy(
        update={
            "scim_id": "a" * 32,
            "user_ocid": "ocid1.user.oc1..testauto",
            "purpose": "automation",
        }
    )
    c.owner = c.old.model_copy(
        update={"scim_id": "c" * 32, "user_ocid": "ocid1.user.oc1..testowner", "purpose": "owner"}
    )
    c.guard = Mock()
    c.user.meta = oci.identity_domains.models.Meta(version="revision-1")
    c.client.get_user.return_value.status = 200
    c.client.list_users.return_value = NS(
        status=200, data=NS(total_results=0, resources=[], start_index=1)
    )
    c.client.delete_user.return_value = NS(status=204, data=None)
    return c


# Guarded readback must prove absence and username availability before any replacement create.
@pytest.mark.parametrize("outcome", ["present", "absent", "masked", "collision", "denied"])
def test_recovery_cutover_verifies_independent_admin_and_original_subject(outcome, monkeypatch):
    c = recovery_case()
    verify_user, verify_root, verify_grants, access = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(cutover, "verify_owner_subject", verify_user)
    monkeypatch.setattr(cutover, "verify_root_administration_policy", verify_root)
    monkeypatch.setattr(cutover, "prove_owner_access", verify_grants)
    monkeypatch.setattr(cutover, "ChildAccessWriter", Mock(return_value=access))
    if outcome in {"absent", "masked", "collision", "denied"}:
        c.client.get_user.side_effect = oci.exceptions.ServiceError(
            403 if outcome == "denied" else 404, "Synthetic", {}, "unavailable"
        )
    if outcome in {"absent", "collision"}:
        c.identity.get_user.side_effect = oci.exceptions.ServiceError(404, "Synthetic", {}, "gone")
    if outcome == "masked":
        c.identity.get_user.return_value.data = NS(id="substitute", compartment_id="unrelated")
    if outcome == "collision":
        c.client.list_users.side_effect = [
            c.client.list_users.return_value,
            NS(status=200, data=NS(total_results=1, resources=[c.user], start_index=1)),
        ]
    group, role = Mock(), Mock()
    if outcome in {"present", "absent"}:
        proof = cutover.prove_recovery_cutover(
            c.writer, c.old, c.automation, (c.owner, group, role), c.guard
        )
        assert proof.subject == c.old
        assert proof.revision == ("revision-1" if outcome == "present" else None)
    else:
        with pytest.raises(ValueError):
            cutover.prove_recovery_cutover(
                c.writer, c.old, c.automation, (c.owner, group, role), c.guard
            )
    verify_user.assert_called_once_with(c.writer, c.owner, c.guard)
    verify_grants.assert_called_once_with(access, c.owner, group, role, targets_verified=True)
    verify_root.assert_called_once_with(c.identity, c.scope, c.guard)
    c.client.delete_user.assert_not_called()


# Reused recovery or automation IDs cannot stand in for the independently verified owner.
def test_recovery_cutover_rejects_nonindependent_owner():
    c = recovery_case()
    with pytest.raises(ValueError, match="SCOPE_CHANGED"):
        cutover.prove_recovery_cutover(c.writer, c.old, c.automation, (c.old, None, None), c.guard)
    c.client.get_user.assert_not_called()


# A failed fence or stale identity never dispatches; uncertain sends have exactly one SDK call.
@pytest.mark.parametrize(
    "failure", [None, "binding", "revision", "fence", "denied_fence", "acknowledgement"]
)
def test_recovery_retirement_rechecks_and_fences_one_send(failure):
    c = recovery_case()
    proof = cutover.RecoveryUserCutover(subject=c.old, revision="revision-1")
    order = Mock()
    order.fence.return_value = failure != "denied_fence"
    c.client.delete_user.side_effect = order.send
    order.send.return_value = c.client.delete_user.return_value
    if failure == "revision":
        c.user.meta.version = "revision-2"
    if failure == "binding":
        c.user.external_id = "foreign-marker"
    if failure == "fence":
        order.fence.side_effect = ValueError("stale fence")
    if failure == "acknowledgement":
        order.send.side_effect = oci.exceptions.ServiceError(500, "Synthetic", {}, "unknown")
    if failure is None:
        cutover.retire_recovery_user(c.writer, proof, c.guard, order.fence, order.capture)
    else:
        with pytest.raises((ValueError, oci.exceptions.ServiceError)):
            cutover.retire_recovery_user(c.writer, proof, c.guard, order.fence, order.capture)
    assert [item[0] for item in order.mock_calls] == {
        None: ["fence", "send", "capture"],
        "binding": [],
        "revision": [],
        "fence": ["fence"],
        "denied_fence": ["fence"],
        "acknowledgement": ["fence", "send"],
    }[failure]
    if c.client.delete_user.called:
        assert c.client.delete_user.call_args.args == (c.old.scim_id,)
        assert c.client.delete_user.call_args.kwargs["force_delete"] is True
        assert isinstance(
            c.client.delete_user.call_args.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy
        )


# The reconciler checks both namespaces and never deletes a username found after the cutover.
@pytest.mark.parametrize("collision", [False, True])
def test_retirement_readback_requires_a_free_name(collision):
    c = recovery_case()
    c.identity.get_user.side_effect = oci.exceptions.ServiceError(404, "Synthetic", {}, "gone")
    empty = c.client.list_users.return_value
    c.client.list_users.side_effect = [
        empty,
        NS(status=200, data=NS(total_results=1, resources=[c.user], start_index=1))
        if collision
        else empty,
    ]
    proof = cutover.RecoveryUserCutover(subject=c.old, revision="revision-1")
    if collision:
        with pytest.raises(ValueError, match="NAME_NOT_AVAILABLE"):
            cutover.verify_recovery_user_retired(c.writer, proof, c.guard)
    else:
        cutover.verify_recovery_user_retired(c.writer, proof, c.guard)
    assert c.client.list_users.call_count == 2
    c.client.delete_user.assert_not_called()


# Missing preflight evidence and an unqualified OCI acknowledgement cannot be treated as a delete.
@pytest.mark.parametrize("problem", ["wrong_type", "not_present", "ambiguous_ack"])
def test_recovery_cutover_rejects_invalid_retirement(problem):
    c = recovery_case()
    if problem == "wrong_type":
        with pytest.raises(ValueError, match="SCOPE_CHANGED"):
            cutover.RecoveryUserCutover(subject=c.owner, revision="revision-1")
        return
    proof = cutover.RecoveryUserCutover(
        subject=c.old, revision=None if problem == "not_present" else "revision-1"
    )
    c.client.delete_user.return_value = NS(status=200, data={})
    fence, capture = Mock(return_value=True), Mock()
    with pytest.raises(ValueError, match="SCOPE_CHANGED|DELETE_UNVERIFIED"):
        cutover.retire_recovery_user(c.writer, proof, c.guard, fence, capture)
    assert c.client.delete_user.call_count == int(problem == "ambiguous_ack")
    capture.assert_not_called()
