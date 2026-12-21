"""Verify provider access proofs and former-owner dispositions against synthetic OCI responses."""

from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest

from otm.providers import owner_transfer_oci as provider
from otm.providers.onboarding_access_oci import ChildAccessReceipt, ChildAdministratorTargets
from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
from otm.tenancies import owner_transfer_worker_oci as transfer

CHILD = "ocid1.tenancy.oc1..syntheticchild"
PARENT = "ocid1.tenancy.oc1..syntheticparent"
POLICY = "ocid1.policy.oc1..syntheticadmin"
COMP = "ocid1.compartment.oc1..syntheticworkload"
SCOPE = ChildIdentityScope(
    tenancy_ocid=CHILD, parent_tenancy_ocid=PARENT, domain_ocid="ocid1.domain.oc1..synthetic"
)
TARGETS = ChildAdministratorTargets(
    scope=SCOPE, group_id="a" * 32, group_ocid="ocid1.group.oc1..syntheticadmins", role_id="b" * 32
)


# Construct exact SCIM/native pairs with no real provider identities.
def subject(purpose, number):
    return ChildUserBinding(
        scope=SCOPE,
        purpose=purpose,
        user_ocid=f"ocid1.user.oc1..syntheticuser{number}",
        scim_id=f"{number:032x}",
        user_name=f"synthetic{number}@example.test",
        external_id=f"owner-{number}",
    )


# Both administrator assignments have separate immutable provider handles.
def grants(user):
    return (
        ChildAccessReceipt(
            kind="group",
            subject=user,
            targets=TARGETS,
            provider_id="ocid1.groupmembership.oc1..synthetic" + user.scim_id,
        ),
        ChildAccessReceipt(
            kind="role",
            subject=user,
            targets=TARGETS,
            provider_id=user.scim_id,
        ),
    )


# A modified or incomplete root policy cannot prove full tenancy resource administration.
@pytest.mark.parametrize("damage", [None, "conditional", "paging", "foreign"])
def test_root_policy_requires_unconditional_exact_tenancy_grant(damage):
    client, guard = Mock(), Mock()
    statements = ["Allow group Administrators to manage all-resources in tenancy"]
    if damage == "conditional":
        statements[0] += " where request.region = 'iad'"
    client.list_policies.return_value = NS(
        headers={"opc-next-page": "next"} if damage == "paging" else {},
        data=[
            NS(
                id=POLICY,
                compartment_id=PARENT if damage == "foreign" else CHILD,
                lifecycle_state="ACTIVE",
                name="Tenant Admin Policy",
                statements=statements,
            )
        ],
    )
    if damage:
        with pytest.raises(ValueError, match="ROOT_POLICY_UNVERIFIED"):
            provider.verify_root_administration_policy(client, SCOPE, guard)
    else:
        assert provider.verify_root_administration_policy(client, SCOPE, guard) == POLICY
    guard.assert_called_once()


# Distinct retained assignment receipts must both prove the same recipient.
def test_administrator_access_needs_both_exact_grants():
    writer = Mock()
    recipient = subject("member", 2)
    group, role = grants(recipient)
    provider.prove_owner_access(writer, recipient, group, role, acknowledged_create=True)
    assert [c.args[0].kind for c in writer._read_direct_assignment.call_args_list] == [
        "group",
        "role",
    ]
    with pytest.raises(ValueError, match="PROOF_CHANGED"):
        provider.prove_owner_access(writer, recipient, group, grants(subject("owner", 1))[1])


# The transfer accepts only the original active, nonfederated SCIM recipient bound by enrollment.
@pytest.mark.parametrize("inactive", [False, True])
def test_verify_recipient_uses_retained_identity(inactive):
    active = subject("member", 2)
    users, guard = Mock(), Mock()
    users.scope = SCOPE
    users.client.get_user.return_value = NS(
        data=NS(
            id=active.scim_id,
            ocid=active.user_ocid,
            domain_ocid=SCOPE.domain_ocid,
            tenancy_ocid=CHILD,
            user_name=active.user_name,
            external_id=active.external_id,
            active=not inactive,
            delete_in_progress=False,
            urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=NS(
                is_federated_user=False
            ),
        )
    )
    if inactive:
        with pytest.raises(ValueError, match="SUBJECT_CHANGED"):
            provider.verify_owner_subject(users, active, guard)
    else:
        provider.verify_owner_subject(users, active, guard)
    assert users.client.get_user.call_args.args == (active.scim_id,)


# The exact direct native and SCIM references are revoked using single-shot transport.
@pytest.mark.parametrize("kind", ["group", "role", "role_with_etag"])
def test_retire_exact_owner_assignment(kind):
    retired = subject("owner", 1)
    group, role = grants(retired)
    receipt = group if kind == "group" else role
    writer, guard, fence, capture = Mock(), Mock(), Mock(), Mock()
    writer.scope = SCOPE
    writer.identity.get_user_group_membership.return_value = NS(
        headers={},
        data=NS(
            id=group.provider_id,
            user_id=retired.user_ocid,
            group_id=TARGETS.group_ocid,
            compartment_id=CHILD,
            lifecycle_state="ACTIVE",
        ),
    )
    role_headers = {"etag": '"provider-etag"'} if kind == "role_with_etag" else {}
    writer.client.get_grant.return_value = NS(
        headers=role_headers, data=NS(meta=NS(version="version-1"))
    )
    provider.revoke_owner_assignment(writer, receipt, guard, fence, capture)
    if kind == "group":
        mutation = writer.identity.remove_user_from_group
        assert "if_match" not in mutation.call_args.kwargs
        writer.client.delete_grant.assert_not_called()
    else:
        mutation = writer.client.delete_grant
        assert mutation.call_args.kwargs.get("if_match") == role_headers.get("etag")
        assert mutation.call_args.kwargs["force_delete"] is False
        writer.identity.remove_user_from_group.assert_not_called()
    assert mutation.call_args.args == (receipt.provider_id,)
    assert isinstance(mutation.call_args.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
    fence.assert_called_once()
    capture.assert_called_once_with(receipt.provider_id)


# Complete positive empty inventories are necessary even after two accepted detachment receipts.
def test_owner_assignment_absence_requires_authorized_inventories():
    writer, guard = Mock(), Mock()
    writer.scope = SCOPE
    retired = subject("owner", 1)
    group, role = grants(retired)
    writer.identity.list_user_group_memberships.return_value = NS(data=[], headers={})
    writer.client.list_grants.return_value = NS(data=NS(total_results=0, resources=[]))
    provider.verify_owner_assignments_absent(writer, retired, group, role, guard)
    assert guard.call_count == 2
    writer.client.list_grants.return_value = NS(data=NS(total_results=2, resources=[]))
    with pytest.raises(ValueError, match="ASSIGNMENT_CHANGED"):
        provider.verify_owner_assignments_absent(writer, retired, group, role, guard)


# Independent administrator proof must precede both destructive dispositions and publication.
@pytest.mark.parametrize(
    "mode",
    [
        "keep_member",
        "remove",
        "proof_failure",
        "fresh",
        "retained",
        "replay",
        "foreign_domain",
        "missing_policy",
        "changed_binding",
        "wrong_policy_ack",
        "root_changed",
        "wrong_group_ack",
        "wrong_user_ack",
        "same_account",
        "activation",
    ],
)
def test_transfer_workflow_proves_recipient_before_any_former_owner_mutation(monkeypatch, mode):
    from otm.email_policy import MailPolicy

    replacement, former = subject("owner" if mode == "fresh" else "member", 2), subject("owner", 1)
    if mode == "activation":
        former = former.model_copy(update={"adopted": True, "external_id": None})
    if mode == "same_account":
        replacement = former
    child_id, identifier = uuid4(), uuid4()
    child = dict(id=child_id, tenancy_ocid=CHILD)
    plan = NS(
        recipient_domain_ocid="foreign" if mode == "foreign_domain" else SCOPE.domain_ocid,
        recipient_compartment_ocid=COMP,
        former_owner_disposition="remove"
        if mode
        in {"activation", "proof_failure", "remove", "replay", "wrong_group_ack", "wrong_user_ack"}
        else "keep_member",
        recipient_display_name="Synthetic Owner",
    )
    mail = MailPolicy(environment="local", email_override="capture@example.test")
    intent = NS(associations=(plan,), email_contacts=NS(owner=mail.route(replacement.user_name)))
    other = "ocid1.user.oc1..unrelatedmember"
    worker = Mock()
    worker.workspace = "synthetic"
    worker.engine.begin.return_value = nullcontext(Mock())
    worker._ack.side_effect = lambda receipts, phase: (receipts.get(phase) or {}).get("ack")
    old_grants = grants(former)
    if mode == "activation":
        old_grants = (old_grants[0], old_grants[1].model_copy(update={"via_administrators": True}))
    new_grants = grants(replacement)
    genesis = NS(
        signer=NS(group=old_grants[0], subject=subject("automation", 3)),
        recovery=NS(subject=subject("recovery", 4)),
    )
    worker.runtime.source.return_value = genesis, None
    identity, users, guard, writer = Mock(), Mock(), Mock(), Mock()

    # Compose the exact child clients and exercise the ongoing worker lock guard.
    def clients(_assignment, check, *, domain):
        assert domain
        check()
        return identity, users, guard

    worker.runtime.shared_member_clients.side_effect = clients
    monkeypatch.setattr(transfer, "current_owner_access", Mock(return_value=(former, *old_grants)))
    monkeypatch.setattr(transfer, "ChildAccessWriter", Mock(return_value=writer))
    monkeypatch.setattr(transfer, "verify_owner_subject", Mock())
    monkeypatch.setattr(
        transfer,
        "verify_root_administration_policy",
        Mock(side_effect=[POLICY, "ocid1.policy.oc1..unrelated"])
        if mode == "root_changed"
        else Mock(return_value=POLICY),
    )
    monkeypatch.setattr(transfer.policy, "preflight_policy", Mock(return_value="policy-version"))
    events = []
    if mode == "activation":
        writer.users.scope = SCOPE
        monkeypatch.setattr(
            transfer,
            "retire_adopted_member",
            Mock(side_effect=lambda *_, **__: events.append("adopted")),
        )

    # Model accepted grants without granting any access to the test process.
    def grant(kind, subject, _operation, _targets, *, before_send, capture_receipt):
        before_send()
        result = new_grants[0 if kind == "group" else 1]
        assert result.subject == subject
        capture_receipt(result)
        return result

    writer.grant_verified_administrator.side_effect = grant

    # A partial replacement proof stops the graph before policy or former-owner effects.
    def proof(_writer, _subject, _group, _role, **_kwargs):
        if mode == "proof_failure":
            raise ValueError("no domain role")
        events.append("proof")

    monkeypatch.setattr(transfer, "prove_owner_access", proof)
    monkeypatch.setattr(
        transfer.policy, "write_policy", Mock(side_effect=lambda *_: events.append("policy"))
    )
    monkeypatch.setattr(transfer.policy, "verify_policy", Mock())
    monkeypatch.setattr(
        transfer, "revoke_owner_assignment", Mock(side_effect=lambda *_: events.append("revoke"))
    )
    monkeypatch.setattr(transfer, "verify_owner_assignments_absent", Mock())
    monkeypatch.setattr(transfer, "require_member_identity", Mock(return_value="token"))
    monkeypatch.setattr(
        transfer,
        "delete_member_identity",
        Mock(side_effect=lambda *_, **__: events.append("delete")),
    )
    monkeypatch.setattr(transfer, "verify_member_absent", Mock())

    # Account creation uses the accepted owner purpose and captures one exact result.
    def create_owner(request, *, before_send, capture_receipt):
        assert (
            request.owner_profile == "email-1"
            and request.display_name == plan.recipient_display_name
        )
        before_send()
        capture_receipt(replacement)
        return replacement

    users.create.side_effect = create_owner
    receipts = (
        {
            "recipient": {"ack": replacement.model_dump()},
            "group": {"ack": new_grants[0]},
            "role": {"ack": new_grants[1]},
            "policy": {"sent": True},
            "former_group": {"ack": old_grants[0].provider_id},
            "former_role": {"ack": old_grants[1].provider_id},
            "outgoing": {"sent": True},
        }
        if mode in {"replay", "wrong_group_ack", "wrong_user_ack"}
        else {}
    )
    if mode == "changed_binding":
        receipts["recipient"] = {"ack": former.model_dump()}
    if mode == "wrong_policy_ack":
        receipts["policy"] = {"ack": "ocid1.policy.oc1..foreign"}
    if mode == "wrong_group_ack":
        receipts["former_group"] = {"ack": "unrelated"}
    if mode == "wrong_user_ack":
        receipts["outgoing"] = {"ack": "unrelated"}

    args = (
        worker,
        identifier,
        intent,
        child,
        {"id": uuid4()},
        None if mode == "fresh" else replacement,
        receipts,
        ((replacement.user_ocid, COMP), (other, COMP)),
        None if mode == "missing_policy" else POLICY,
    )
    if mode in {
        "foreign_domain",
        "missing_policy",
        "changed_binding",
        "wrong_policy_ack",
        "root_changed",
        "wrong_group_ack",
        "wrong_user_ack",
        "same_account",
    }:
        with pytest.raises(ValueError, match="OCI_OWNER_TRANSFER_"):
            transfer.run_owner_transfer(*args)
        assert "revoke" not in events and "delete" not in events
        worker._publish_transfer.assert_not_called()
    elif mode == "proof_failure":
        with pytest.raises(ValueError, match="no domain role"):
            transfer.run_owner_transfer(*args)
        assert not events
        worker._publish_transfer.assert_not_called()
    else:
        transfer.run_owner_transfer(
            *args, retained=(replacement, *new_grants) if mode == "retained" else None
        )
        expected = {
            "activation": ["proof", "policy", "proof", "proof", "adopted", "proof"],
            "remove": ["proof", "policy", "proof", "revoke", "revoke", "proof", "delete", "proof"],
            "keep_member": ["proof", "policy", "proof"],
            "fresh": ["proof", "proof"],
            "retained": ["proof", "proof"],
            "replay": ["proof", "proof", "proof"],
        }[mode]
        assert events == expected
        if mode == "fresh":
            users.create.assert_called_once()
            users.inspect.assert_called_once()
            transfer.policy.verify_policy.assert_not_called()
        elif mode == "retained":
            users.create.assert_not_called()
            writer.grant_verified_administrator.assert_not_called()
            transfer.policy.write_policy.assert_not_called()
            transfer.policy.verify_policy.assert_not_called()
        else:
            users.create.assert_not_called()
            assert transfer.policy.verify_policy.call_args.args[
                3
            ] == transfer.policy.member_statements(other, COMP)
        if mode == "replay":
            writer.grant_verified_administrator.assert_not_called()
            transfer.policy.write_policy.assert_not_called()
            transfer.delete_member_identity.assert_not_called()
        worker._publish_transfer.assert_called_once_with(identifier, replacement, POLICY)


# Pending acknowledged domain propagation retries the exact verified role without rereading a group.
def test_exact_owner_grant_retries_only_until_fulfilled(monkeypatch):
    from otm.providers import read_backoff_oci
    from otm.providers.onboarding_access_oci import ChildAccessWriter

    signer = subject("member", 2)
    _, role = grants(signer)
    users, guard = Mock(), Mock()
    users.scope = SCOPE
    evidence = dict(
        id=role.provider_id,
        tenancy_ocid=CHILD,
        domain_ocid=SCOPE.domain_ocid,
        delete_in_progress=False,
        grant_mechanism="ADMINISTRATOR_TO_USER",
        grantee=NS(type="User", value=signer.scim_id),
        app=NS(value="IDCSAppId"),
        entitlement=NS(attribute_name="appRoles", attribute_value=TARGETS.role_id),
    )
    users.client.get_grant.side_effect = [
        NS(data=NS(**evidence, is_fulfilled=False)),
        NS(data=NS(**evidence, is_fulfilled=True)),
    ]
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    ChildAccessWriter(users, read_guard=guard)._read_direct_assignment(
        role, acknowledged_create=True
    )
    assert guard.call_count == users.client.get_grant.call_count == 2
    users.identity.get_user_group_membership.assert_not_called()
    users.client.create_grant.assert_not_called()


# Replacements disabled while the policy propagates stop before former-owner grant revocation.
def test_active_replacement_is_rechecked_before_retiring_former_owner(monkeypatch):
    replacement, former = subject("member", 2), subject("owner", 1)
    child = dict(id=uuid4(), tenancy_ocid=CHILD)
    plan = NS(
        recipient_domain_ocid=SCOPE.domain_ocid,
        recipient_compartment_ocid=COMP,
        former_owner_disposition="remove",
    )
    worker = Mock()
    worker.engine.begin.return_value = nullcontext(Mock())
    worker._ack.return_value = None
    old_grants = grants(former)
    new_grants = grants(replacement)
    worker.runtime.source.return_value = (
        NS(
            signer=NS(group=old_grants[0], subject=subject("automation", 3)),
            recovery=NS(subject=subject("recovery", 4)),
        ),
        None,
    )
    worker.runtime.shared_member_clients.return_value = (Mock(), Mock(), Mock())
    writer = Mock()
    writer.grant_verified_administrator.side_effect = new_grants
    monkeypatch.setattr(transfer, "current_owner_access", Mock(return_value=(former, *old_grants)))
    monkeypatch.setattr(transfer, "ChildAccessWriter", Mock(return_value=writer))
    current = Mock(side_effect=[None, None, ValueError("OCI_OWNER_TRANSFER_SUBJECT_CHANGED")])
    monkeypatch.setattr(transfer, "verify_owner_subject", current)
    monkeypatch.setattr(transfer, "verify_root_administration_policy", Mock(return_value=POLICY))
    monkeypatch.setattr(transfer, "prove_owner_access", Mock())
    monkeypatch.setattr(transfer.policy, "preflight_policy", Mock(return_value="etag"))
    monkeypatch.setattr(transfer.policy, "write_policy", Mock())
    monkeypatch.setattr(transfer.policy, "verify_policy", Mock())
    revoked = Mock()
    monkeypatch.setattr(transfer, "revoke_owner_assignment", revoked)
    with pytest.raises(ValueError, match="SUBJECT_CHANGED"):
        transfer.run_owner_transfer(
            worker,
            uuid4(),
            NS(associations=(plan,)),
            child,
            {},
            replacement,
            {},
            ((replacement.user_ocid, COMP),),
            POLICY,
        )
    revoked.assert_not_called()
    worker._publish_transfer.assert_not_called()


# Original and successive owners each use immutable, worker-owned enrollment and grant evidence.
@pytest.mark.parametrize("mode", ["original", "changed_original", "successor", "foreign_successor"])
def test_current_owner_uses_verified_source_bound_to_registry(monkeypatch, mode):
    from otm.operations.contracts import canonical_hash
    from otm.tenancies import owner_transfer_source_oci as source

    former = subject("owner", 1)
    first, second = grants(former)
    child_id, op = uuid4(), uuid4()
    genesis = NS(
        operation_id=op,
        source_event_ids=(uuid4(), uuid4(), uuid4()),
        tenancy_id=child_id,
        required_users=NS(workspace_id="synthetic"),
        signer=NS(group=first, subject=subject("automation", 3)),
        recovery=NS(subject=subject("recovery", 4)),
    )
    link = dict(
        id=uuid4(), tenancy_id=child_id, user_ocid=former.user_ocid, status="active", role="owner"
    )
    connection = Mock()
    payloads = [
        (key, value)
        for key, value in zip(
            ("oci:user:owner", "oci:access:owner:group", "oci:access:owner:role"),
            (former, first, second),
            strict=True,
        )
    ]
    events, proofs = [], []
    for key, receipt in payloads:
        data = {"key": key}
        events.append(
            dict(
                data=data,
                data_hash=canonical_hash(data),
                actor_subject="otm-worker:oci-onboarding",
                actor_snapshot={"kind": "worker", "subject": "oci-onboarding"},
            )
        )
        proofs.append(
            NS(
                plan=NS(step_key=key),
                receipt=receipt,
                operation_id=op,
                safe_code="OCI_SETUP_VERIFIED",
            )
        )
    monkeypatch.setattr(
        source, "ChildSetupEvidence", Mock(model_validate_json=Mock(side_effect=proofs))
    )
    connection.execute.return_value.mappings.return_value = events
    connection.execute.return_value.scalar_one_or_none.return_value = None
    if mode == "changed_original":
        events[0]["data_hash"] = "foreign"
    if mode in {"successor", "foreign_successor"}:
        connection.execute.return_value.scalar_one_or_none.return_value = {
            "recipient": {"ack": former.model_dump()},
            "group": {"ack": first.model_dump()},
            "role": {"ack": second.model_dump()},
        }
        if mode == "foreign_successor":
            link["user_ocid"] = subject("member", 2).user_ocid
    if mode in {"original", "successor"}:
        assert source.current_owner_access(connection, genesis, link) == (former, first, second)
    else:
        with pytest.raises(ValueError, match="EVIDENCE_CHANGED"):
            source.current_owner_access(connection, genesis, link)


# Transfer's guarded grant path dispatches neither an API key nor an unbound cross-domain grant.
@pytest.mark.parametrize("kind", ["group", "role", "key"])
def test_guarded_transfer_grants_use_the_exact_verified_subject(kind):
    from otm.providers.onboarding_access_oci import ChildAccessWriter

    candidate = subject("member", 2)
    group, role = grants(candidate)
    users, guard, fence, capture = Mock(), Mock(), Mock(), Mock()
    users.scope = SCOPE
    users.identity.add_user_to_group.return_value = NS(data=NS(id=group.provider_id))
    users.client.create_grant.return_value = NS(data=NS(id=role.provider_id))
    writer = ChildAccessWriter(users, read_guard=guard)
    args = (kind, candidate, uuid4(), TARGETS)
    if kind == "key":
        with pytest.raises(ValueError, match="TARGET_CHANGED"):
            writer.grant_verified_administrator(*args, before_send=fence, capture_receipt=capture)
        fence.assert_not_called()
        users.identity.upload_api_key.assert_not_called()
    else:
        assert writer.grant_verified_administrator(
            *args, before_send=fence, capture_receipt=capture
        ) == (group if kind == "group" else role)
        fence.assert_called_once()
        capture.assert_called_once()


# Admission freezes the exact managed recipient and rejects unsafe former-owner or consent choices.
@pytest.mark.parametrize(
    "issue",
    [
        None,
        "self",
        "disposition",
        "individual",
        "consent",
        "adopted",
        "duplicate",
        "recipient_pending",
        "wrong_domain",
    ],
)
def test_freeze_owner_transfer_enforces_exact_scope(monkeypatch, issue):
    from otm.storage.organization import OrganizationConflict
    from otm.tenancies import owner_transfer_plan_oci as planner

    previous, following = uuid4(), uuid4()
    child = dict(
        id=uuid4(),
        kind="individual" if issue == "individual" else "shared",
        revision=1,
        tenancy_ocid=CHILD,
        parent_tenancy_ocid=PARENT,
    )
    former = dict(
        id=uuid4(),
        role="owner",
        status="active",
        user_ocid=subject("owner", 1).user_ocid,
        person_id=previous,
        compartment_ocid=CHILD,
        imported_access={"other": True} if issue == "adopted" else None,
    )
    candidate = subject("member", 2)
    member = dict(
        id=uuid4(),
        role="member",
        status="pending" if issue == "recipient_pending" else "active",
        user_ocid=former["user_ocid"] if issue == "duplicate" else candidate.user_ocid,
        person_id=following,
        compartment_ocid=COMP,
        compartment_name="Workloads",
        parent_compartment_ocid=CHILD,
    )
    person = NS(id=previous)
    state = NS(
        workspace="synthetic",
        people={following: NS(full_name="Replacement", email=candidate.user_name)},
        controls={following: {"pending_operation_id": None}},
        config=Mock(),
        eligible=Mock(return_value=True),
        associations=Mock(return_value=(former, member)),
    )
    command = NS(
        recipient_person_id=previous if issue == "self" else following,
        former_owner_disposition=None if issue == "disposition" else "keep_member",
        confirm_shared=issue != "consent",
    )
    monkeypatch.setattr(planner, "has_valid_accountability", Mock(return_value=True))
    monkeypatch.setattr(
        planner.owner_access,
        "domain",
        Mock(
            return_value="ocid1.domain.oc1..different"
            if issue == "wrong_domain"
            else SCOPE.domain_ocid
        ),
    )
    monkeypatch.setattr(planner, "member_enrollment", Mock(return_value=(uuid4(), candidate)))
    if issue:
        with pytest.raises(OrganizationConflict):
            planner.freeze_owner_transfer(Mock(), state, command, person, child, (former,))
    else:
        plan = planner.freeze_owner_transfer(Mock(), state, command, person, child, (former,))
        assert plan.recipient_association_id == member["id"]
        assert plan.recipient_domain_ocid == SCOPE.domain_ocid
        assert plan.recipient_scim_id == candidate.scim_id


# Retirement retries only the old acknowledged assignments and rejects unrelated references.
@pytest.mark.parametrize("foreign", [False, True])
def test_detached_owner_grants_distinguish_propagation_from_foreign_scope(monkeypatch, foreign):
    from otm.providers import read_backoff_oci

    former = subject("owner", 1)
    group, role = grants(former)
    writer, guard = Mock(), Mock()
    writer.scope = SCOPE
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    membership = NS(
        id=group.provider_id if not foreign else "unexpected",
        group_id=TARGETS.group_ocid,
        user_id=former.user_ocid,
        compartment_id=CHILD,
    )
    assignment = NS(
        id=role.provider_id,
        grantee=NS(value=former.scim_id),
        domain_ocid=SCOPE.domain_ocid,
        tenancy_ocid=CHILD,
    )
    writer.identity.list_user_group_memberships.side_effect = [
        NS(data=[membership], headers={}),
        NS(data=[], headers={}),
    ]
    writer.client.list_grants.side_effect = [
        NS(data=NS(total_results=1, resources=[assignment])),
        NS(data=NS(total_results=0, resources=[])),
    ]
    if foreign:
        with pytest.raises(ValueError, match="ASSIGNMENT_CHANGED"):
            provider.verify_owner_assignments_absent(writer, former, group, role, guard)
        writer.identity.list_user_group_memberships.assert_called_once()
        writer.client.list_grants.assert_not_called()
    else:
        provider.verify_owner_assignments_absent(writer, former, group, role, guard)
        assert writer.identity.list_user_group_memberships.call_count == 2
        assert writer.client.list_grants.call_count == 2


# A linked reference with missing conditional evidence cannot reach either OCI mutation.
@pytest.mark.parametrize("problem", ["foreign_group", "role_invalid_etag", "different_scope"])
def test_retiring_owner_access_rejects_missing_or_retargeted_evidence(problem):
    writer, guard, fence, capture = Mock(), Mock(), Mock(), Mock()
    writer.scope = SCOPE
    former = subject("owner", 1)
    group, role = grants(former)
    writer.identity.get_user_group_membership.return_value = NS(headers={}, data=NS(id="other"))
    writer.client.get_grant.return_value = NS(headers={"etag": " "}, data=NS(meta=None))
    if problem == "different_scope":
        writer.scope = SCOPE.model_copy(update={"tenancy_ocid": PARENT})
    with pytest.raises(ValueError, match="ASSIGNMENT_CHANGED"):
        provider.revoke_owner_assignment(
            writer, role if problem == "role_invalid_etag" else group, guard, fence, capture
        )
    fence.assert_not_called()
    writer.identity.remove_user_from_group.assert_not_called()
    writer.client.delete_grant.assert_not_called()


# Verified factories skip redundant domain discovery only while the current guard remains available.
def test_exact_admin_target_verification_requires_guard_for_reused_domain():
    from otm.providers.onboarding_access_oci import ChildAccessWriter

    users, guard = Mock(), Mock()
    users.scope = SCOPE
    with pytest.raises(ValueError, match="SCOPE_CHANGED"):
        ChildAccessWriter(users).verify_targets(TARGETS, scope_verified=True)
    guard.side_effect = ValueError("revoked")
    with pytest.raises(ValueError, match="revoked"):
        ChildAccessWriter(users, read_guard=guard).verify_targets(TARGETS, scope_verified=True)
    users.verify_scope.assert_not_called()
    users.client.get_group.assert_not_called()


# Only a formerly verified owner can reuse retained grants, through the bound signing genesis.
@pytest.mark.parametrize("case", ["kept", "missing", "inactive"])
def test_retained_owner_requires_completed_keep(monkeypatch, case):
    from otm.tenancies import management_oci
    from otm.tenancies import owner_transfer_source_oci as source

    user = subject("owner", 1)
    retained = user, *grants(user)
    child = dict(id=uuid4(), kind="shared")
    link = dict(
        id=uuid4(),
        person_id=uuid4(),
        user_ocid=user.user_ocid,
        role="member",
        status="removed" if case == "inactive" else "active",
    )
    connection, genesis = Mock(), Mock()
    connection.execute.return_value.scalar_one_or_none.return_value = (
        uuid4() if case == "kept" else None
    )
    head = {"source_operation_id": uuid4(), "source_evidence_event_id": uuid4()}
    connection.execute.return_value.mappings.return_value.one.return_value = head
    monkeypatch.setattr(management_oci, "read_management_genesis", Mock(return_value=genesis))
    lookup = Mock(return_value=retained)
    monkeypatch.setattr(source, "current_owner_access", lookup)
    value = source.retained_owner_access(connection, "synthetic", child, link)
    if case == "kept":
        assert value == retained
        lookup.assert_called_once_with(connection, genesis, {**link, "role": "owner"})
    else:
        assert value is None
        lookup.assert_not_called()


# Standalone retained-member removal protects the live owner before touching the former owner.
@pytest.mark.parametrize("scenario", ["success", "same", "unverified"])
def test_remove_retained_owner_never_changes_shared_policy(monkeypatch, scenario):
    current = subject("member", 2)
    previous = current if scenario == "same" else subject("owner", 1)
    worker = Mock()
    worker.engine.begin.return_value = nullcontext(Mock())
    worker.runtime.source.return_value = (Mock(), None)
    worker._ack.return_value = None
    identity, users, guard, writer = Mock(), Mock(), Mock(), Mock()
    writer.users = users

    # The hosted factory invokes the worker reservation check for this exact child operation.
    def clients(_assignment, check, *, domain):
        assert domain
        check()
        return identity, users, guard

    worker.runtime.shared_member_clients.side_effect = clients
    monkeypatch.setattr(transfer, "ChildAccessWriter", Mock(return_value=writer))
    monkeypatch.setattr(
        transfer, "current_owner_access", Mock(return_value=(current, *grants(current)))
    )
    monkeypatch.setattr(transfer, "verify_root_administration_policy", Mock(return_value=POLICY))
    monkeypatch.setattr(transfer, "verify_owner_subject", Mock())
    proof = Mock(side_effect=ValueError("unverified") if scenario == "unverified" else None)
    monkeypatch.setattr(transfer, "prove_owner_access", proof)
    delete = Mock()

    # Simulate acknowledged revocations while exercising the actual send and capture closures.
    def revoke(_writer, receipt, _guard, fence, capture):
        fence()
        capture(receipt.provider_id)

    monkeypatch.setattr(transfer, "revoke_owner_assignment", revoke)
    monkeypatch.setattr(transfer, "verify_owner_assignments_absent", Mock())
    monkeypatch.setattr(transfer, "require_member_identity", Mock(return_value="version"))

    # Exercise the account send fence after proof of the current owner's administration.
    def delete_user(_users, outgoing, _etag, fence, capture, *, purpose):
        assert purpose == "owner" and proof.call_count == 2
        fence()
        capture(outgoing.scim_id)
        delete(outgoing)

    monkeypatch.setattr(transfer, "delete_member_identity", delete_user)
    monkeypatch.setattr(transfer, "verify_member_absent", Mock())
    identifier = uuid4()
    args = (worker, identifier, {"id": uuid4()}, {}, (previous, *grants(previous)), {})
    if scenario == "success":
        transfer.run_retained_member_removal(*args)
        delete.assert_called_once_with(previous)
        worker._publish_removal.assert_called_once_with(identifier, previous, None)
        assert proof.call_count == 3
    else:
        with pytest.raises(ValueError, match="SUBJECT_CHANGED|unverified"):
            transfer.run_retained_member_removal(*args)
        delete.assert_not_called()
        worker._publish_removal.assert_not_called()
    identity.update_policy.assert_not_called()


# The adopted admin lookup accepts only positively scoped native or inherited relationships.
@pytest.mark.parametrize(
    "mode", ["native", "direct", "inherited", "absent", "ambiguous", "bad_scope", "incomplete"]
)
def test_adopted_administrator_assignment_lookup(mode):
    from otm.providers.owner_transfer_oci import existing_adopted_administrator_grant

    member = subject("member", 2).model_copy(update={"adopted": True, "external_id": None})
    targets = grants(member)[0].targets
    writer, guard = Mock(scope=SCOPE), Mock()
    group = NS(id="ocid1.groupmembership.oc1..synthetic")
    writer.identity.list_user_group_memberships.return_value = NS(
        headers={"opc-next-page": "more"} if mode == "ambiguous" else {},
        data=[] if mode == "absent" else [group],
    )
    grant = NS(id="e" * 32)
    populated = NS(data=NS(total_results=1, resources=[grant]))
    empty = NS(data=NS(total_results=0, resources=[]))
    writer.client.list_grants.side_effect = (
        [populated]
        if mode == "direct"
        else [empty, populated]
        if mode == "inherited"
        else [NS(data=NS(total_results=2, resources=[grant]))]
    )
    if mode == "bad_scope":
        member = member.model_copy(update={"adopted": None})
    args = (
        writer,
        member,
        targets,
        "role" if mode in {"direct", "inherited", "incomplete"} else "group",
        guard,
    )
    if mode in {"ambiguous", "bad_scope", "incomplete"}:
        with pytest.raises(ValueError, match="OCI_OWNER_TRANSFER_"):
            existing_adopted_administrator_grant(*args)
    else:
        result = existing_adopted_administrator_grant(*args)
        if mode == "absent":
            assert result is None
        else:
            assert result.subject == member
            assert bool(result.via_administrators) == (mode == "inherited")


# Adopted transfers prove the recipient and retire only the old user, preserving policies.
@pytest.mark.parametrize("mode", ["keep", "remove", "new_grants", "failed_proof"])
def test_adopted_transfer_checks_both_grants_before_retirement(monkeypatch, mode):
    former, destination = (
        subject("owner", 1),
        subject("member", 2).model_copy(update={"adopted": True}),
    )
    plan = NS(
        recipient_domain_ocid=SCOPE.domain_ocid,
        imported_access=NS(identity=former),
        recipient_imported_access=NS(),
        former_owner_disposition="keep_member" if mode == "keep" else "remove",
    )
    access = grants(destination)
    genesis = NS(
        signer=NS(group=access[0], subject=subject("automation", 3)),
        recovery=NS(subject=subject("recovery", 4)),
    )
    worker = Mock()
    worker.runtime.source.return_value = (genesis, None)
    worker.runtime.shared_member_clients.return_value = (Mock(), Mock(), Mock())
    worker._ack.return_value = None
    writer = Mock()
    monkeypatch.setattr(transfer, "ChildAccessWriter", Mock(return_value=writer))
    monkeypatch.setattr(transfer, "verify_root_administration_policy", Mock(return_value=POLICY))
    monkeypatch.setattr(transfer, "verify_owner_subject", Mock())
    monkeypatch.setattr(transfer, "adopted_member_identity", Mock(return_value=destination))
    monkeypatch.setattr(transfer.policy, "write_policy", Mock())
    current = Mock()
    current_before_retirement = Mock()
    monkeypatch.setattr(transfer, "prove_owner_access", current)
    monkeypatch.setattr(transfer, "retire_adopted_member", current_before_retirement)
    existing = Mock(
        side_effect=lambda _w, _s, _t, kind, _g: (
            None if mode == "new_grants" else access[kind == "role"]
        )
    )
    monkeypatch.setattr(transfer, "existing_adopted_administrator_grant", existing)
    writer.grant_verified_administrator.side_effect = lambda kind, *a, **kw: access[kind == "role"]
    args = (
        worker,
        uuid4(),
        NS(associations=(plan,)),
        dict(id=uuid4(), tenancy_ocid=CHILD),
        {},
        None,
        {},
        (),
        None,
    )
    if mode == "failed_proof":
        current.side_effect = ValueError("no administrator")
        with pytest.raises(ValueError, match="no administrator"):
            transfer.run_owner_transfer(*args)
        worker._publish_transfer.assert_not_called()
    else:
        # Observe the order at the deletion boundary, not just the final call counts.
        def retire(*args, **kwargs):
            assert current.call_count >= 2
            assert args[1].identity.user_ocid == former.user_ocid

        current_before_retirement.side_effect = retire
        transfer.run_owner_transfer(*args)
        worker._publish_transfer.assert_called_once()
    assert current_before_retirement.call_count == int(mode in {"remove", "new_grants"})
    assert writer.grant_verified_administrator.call_count == 2 * int(mode == "new_grants")
    transfer.policy.write_policy.assert_not_called()


# The current owner proof accepts both enrollment and import provenance and rejects missing grants.
@pytest.mark.parametrize("mode", ["enrolled", "adopted", "missing", "wrong_user"])
def test_adopted_member_removal_reproves_current_owner(monkeypatch, mode):
    owner = subject("owner", 1).model_copy(update={"adopted": True if mode != "enrolled" else None})
    group, role = grants(owner)
    worker = Mock()
    worker.engine.begin.return_value = nullcontext(Mock())
    data = NS(
        signer=NS(group=group, subject=subject("automation", 2)),
        recovery=NS(subject=subject("recovery", 3)),
    )
    monkeypatch.setattr(transfer, "verify_root_administration_policy", Mock(return_value=POLICY))
    monkeypatch.setattr(transfer, "ChildAccessWriter", Mock())
    monkeypatch.setattr(transfer, "verify_owner_subject", Mock())
    monkeypatch.setattr(transfer, "stored_import", Mock(return_value=NS()))
    monkeypatch.setattr(transfer, "current_owner_access", Mock(return_value=(owner, group, role)))
    monkeypatch.setattr(transfer, "adopted_member_identity", Mock(return_value=owner))
    monkeypatch.setattr(
        transfer,
        "existing_adopted_administrator_grant",
        Mock(side_effect=[group, None if mode == "missing" else role]),
    )
    proof = Mock()
    monkeypatch.setattr(transfer, "prove_owner_access", proof)
    row = dict(
        user_ocid=owner.user_ocid if mode != "wrong_user" else "foreign",
        imported_access=None if mode == "enrolled" else {},
    )
    if mode in {"missing", "wrong_user"}:
        with pytest.raises(ValueError, match="OCI_OWNER_TRANSFER_"):
            transfer.prove_current_oci_owner(worker, row, data, Mock(), Mock(), Mock())
        proof.assert_not_called()
    else:
        assert transfer.prove_current_oci_owner(worker, row, data, Mock(), Mock(), Mock()) == owner
        proof.assert_called_once()
