"""Exercise shared grants, exact resume receipts and worker publication without network I/O."""

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import oci
import pytest

from otm.email_policy import EmailContacts, MailPolicy
from otm.operations.contracts import ActorIdentity
from otm.providers import shared_member_policy_oci as policy
from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
from otm.tenancies import shared_member_oci as shared

CHILD = "ocid1.tenancy.oc1..syntheticchild"
PARENT = "ocid1.tenancy.oc1..syntheticparent"
COMP = "ocid1.compartment.oc1..syntheticworkload"
USER = "ocid1.user.oc1..syntheticmember"
POLICY = "ocid1.policy.oc1..syntheticaccess"
NOW = datetime(2026, 12, 4, 16, tzinfo=UTC)


# Mock the SQL connection only; exercise the real guarded worker's mutation and receipt callbacks.
def worker_case(monkeypatch, *, new=False, profile="workload-1"):
    identifier, tenancy_id, person_id, admin_id, revision = [uuid4() for _ in range(5)]
    actor = ActorIdentity(issuer="local", subject="admin")
    mailbox = MailPolicy(environment="local", email_override="capture@example.test")
    contact = mailbox.route("member@example.test")
    intent = NS(
        action="join_shared",
        oci_shared_member=profile,
        policy_revision=revision,
        organization_id="synthetic-org",
        parent_tenancy_ocid=PARENT,
        home_region="us-ashburn-1",
        pending_tenancy_id=tenancy_id,
        pending_association_id=uuid4(),
        target=NS(
            person_id=person_id,
            tenancy_ocid=CHILD,
            display_name="Synthetic Member",
        ),
        email_contacts=EmailContacts(activation=contact, owner=contact),
        existing_compartment_ocid=None if new else COMP,
        parent_compartment_ocid=CHILD if new else None,
        compartment_name="workload" if new else None,
    )
    row = dict(
        state="queued",
        id=identifier,
        current_intent_revision=1,
        current_intent_event_id=uuid4(),
        accepted_at=NOW,
        revision=1,
    )
    child = dict(
        id=tenancy_id,
        operation_id=identifier,
        status="active",
        kind="shared",
        provider_mode="oci",
        tenancy_ocid=CHILD,
        parent_tenancy_ocid=PARENT,
        organization_id=intent.organization_id,
        home_region=intent.home_region,
        name="child",
    )
    person = NS(
        id=person_id,
        email=contact.original_email,
        profile="employee",
        absence_review=False,
    )
    state = NS(
        people={person_id: person},
        tenancies={tenancy_id: child},
        supplied={person.email},
        controls={person_id: {"pending_operation_id": identifier, "directory_status": "included"}},
        associations=Mock(return_value=()),
        config=Mock(),
    )
    engine = Mock()
    engine.begin.return_value = engine.connect.return_value = nullcontext(engine)
    outcomes = []
    steps = {}
    active = []

    # Reflect only the logical rows the worker writes, including the protected checkpoint.
    def execute(statement):
        table = getattr(statement, "table", None)
        values = statement.compile().params if table is not None else {}
        name = getattr(table, "name", "")
        if name == "otm_operation_step":
            steps.update(
                {
                    key: value
                    for key, value in values.items()
                    if key
                    in {
                        "inputs",
                        "state",
                        "last_outcome",
                        "effect_knowledge",
                    }
                }
            )
        elif name == "otm_operation":
            row.update(
                {
                    key: value
                    for key, value in values.items()
                    if key
                    in {
                        "state",
                        "stage",
                        "effect_knowledge",
                    }
                }
            )
        elif name == "audit_event":
            outcomes.append(values["data"])
        elif name == "otm_tenancy_membership":
            active.append(values)
        return Mock()

    engine.execute.side_effect = execute
    engine.scalar.side_effect = execute
    authority = NS(engine=engine, workspace="synthetic", clock=lambda: NOW, _locked=lambda *_: row)
    identity, users = Mock(), Mock()
    identity.list_compartments.return_value = NS(
        data=[]
        if new
        else [
            NS(
                id=COMP,
                compartment_id=CHILD,
                lifecycle_state="ACTIVE",
                name="workload",
            )
        ],
        headers={},
    )
    identity.create_compartment.return_value = NS(data=NS(id=COMP))
    identity.create_policy.return_value = NS(data=NS(id=POLICY))
    identity.update_policy.return_value = NS(data=NS(id=POLICY))
    monkeypatch.setattr("otm.providers.shared_compartments_oci.require_write_transport", Mock())
    monkeypatch.setattr("otm.providers.shared_compartments_oci.verify_member_compartment", Mock())
    monkeypatch.setattr(shared, "verify_member_compartment", Mock())
    monkeypatch.setattr(policy, "require_write_transport", Mock())
    prior = []
    confirmed = []

    # Simulate an active OCI policy by independently returning the last acknowledged body.
    def cloud_policy(*_, **__):
        args = identity.create_policy.call_args
        details = args.args[0] if args else None
        return NS(
            data=NS(
                id=POLICY,
                name=details.name if details else policy.NAME,
                description=details.description if details else policy.DESCRIPTION,
                compartment_id=CHILD,
                lifecycle_state="ACTIVE",
                statements=confirmed
                or (
                    policy.consolidated_statements(prior)
                    if profile == "consolidated-admin-3"
                    else policy.workload_statements(prior)
                ),
            ),
            headers={"etag": "current-policy-revision"},
        )

    identity.get_policy.side_effect = cloud_policy

    # Persist the proposed create policy body so independent readback can check exact content.
    def create_policy(details, **_):
        confirmed[:] = details.statements
        return NS(data=NS(id=POLICY))

    # Persist the conditional update body only if the exact previous ETag and OCID were supplied.
    def update_policy(ocid, details, *, if_match, **_):
        assert (ocid, if_match) == (POLICY, "current-policy-revision")
        confirmed[:] = details.statements
        return NS(data=NS(id=POLICY))

    identity.create_policy.side_effect = create_policy
    identity.update_policy.side_effect = update_policy

    # Capture the SCIM create acknowledgement before any independent inspect call.
    def create_user(request, *, before_send, capture_receipt, scope_verified):
        before_send()
        binding = ChildUserBinding(
            scope=ChildIdentityScope(
                tenancy_ocid=CHILD,
                parent_tenancy_ocid=PARENT,
                domain_ocid="ocid1.domain.oc1..syntheticdefault",
            ),
            purpose="member",
            user_ocid=USER,
            scim_id="b" * 32,
            user_name=request.user_name,
            external_id=request.marker,
        )
        assert scope_verified and request.welcome
        assert bool(request.member_full_capabilities) is (profile != "workload-1")
        capture_receipt(binding)
        return binding

    users.create.side_effect = create_user

    # Model the single verified client factory and check the guard before returning both clients.
    def clients(assignment, guard, *, domain):
        assert assignment.tenancy_ocid == CHILD and domain
        guard()
        return identity, users, guard

    runtime = NS(
        policy=Mock(
            return_value=NS(
                execution_paused=False,
                policy=NS(
                    policy_revision=revision,
                    organization_id=intent.organization_id,
                    parent_tenancy_ocid=PARENT,
                ),
            )
        ),
        oracle_mail=lambda: mailbox,
        settings_loader=lambda: NS(oci_creation=NS(allow_oracle_security_notices=True)),
        shared_member_clients=clients,
    )
    worker = shared.OciSharedMemberWorker(authority, runtime)
    monkeypatch.setattr(shared, "load_intent", Mock(return_value=NS(intent=intent, actor=actor)))
    monkeypatch.setattr(
        shared, "execution_authority", Mock(return_value=(admin_id, revision, actor))
    )
    monkeypatch.setattr(shared, "registry_state", Mock(return_value=state))
    monkeypatch.setattr(shared, "require_published_baseline", Mock())
    monkeypatch.setattr(shared, "has_valid_accountability", Mock(return_value=True))
    monkeypatch.setattr(shared, "signing_dispatch_allowed", Mock(return_value=True))
    grant = dict(
        status="active",
        authorization_revision=revision,
        issuer=actor.issuer,
        subject=actor.subject,
    )
    engine.execute.side_effect = lambda stmt: (
        Mock(mappings=Mock(return_value=Mock(one=Mock(return_value=grant))))
        if "otm_administrator" in str(stmt)
        else execute(stmt)
    )
    worker._step = Mock(side_effect=lambda *_: steps or None)
    worker._previous = Mock(side_effect=lambda *_, **__: (tuple(prior), POLICY if prior else None))
    return NS(
        worker=worker,
        identifier=identifier,
        identity=identity,
        users=users,
        prior=prior,
        row=row,
        grant=grant,
        child=child,
        active=active,
        outcomes=outcomes,
        steps=steps,
        intent=intent,
        state=state,
    )


# Existing and new scopes publish the same workload profile, and a successor keeps prior grants.
@pytest.mark.parametrize("new, later", [(False, False), (True, False), (False, True)])
def test_shared_member_worker_success(monkeypatch, new, later):
    case = worker_case(monkeypatch, new=new)
    other = "ocid1.user.oc1..syntheticprevious"
    if later:
        case.prior.append((other, COMP))
    case.worker.run(case.identifier)
    case.worker.run(case.identifier)
    assert case.row["state"] == "succeeded"
    assert case.active[0]["user_ocid"] == USER
    assert case.outcomes[0]["safe_code"] == "OCI_SHARED_MEMBER_VERIFIED"
    assert case.steps["inputs"]["policy"] == {"ack": POLICY}
    case.users.create.assert_called_once()
    assert case.identity.create_compartment.call_count == int(new)
    assert case.identity.create_policy.call_count == int(not later)
    assert case.identity.update_policy.call_count == int(later)
    if later:
        assert all(
            other in value for value in case.identity.update_policy.call_args.args[1].statements
        )


# A new grant neither inventories nor alters the consolidated workload policy already in use.
@pytest.mark.parametrize("new", [False, True])
def test_new_shared_member_worker_creates_only_one_isolated_statement(monkeypatch, new):
    case = worker_case(monkeypatch, new=new, profile="compartment-admin-2")
    case.prior.append(("ocid1.user.oc1..syntheticlegacy", COMP))
    case.worker.run(case.identifier)
    case.worker.run(case.identifier)
    assert case.row["state"] == "succeeded"
    case.worker._previous.assert_not_called()
    case.identity.create_policy.assert_called_once()
    case.identity.get_policy.assert_called_once()
    case.identity.update_policy.assert_not_called()
    case.identity.delete_policy.assert_not_called()
    request = case.identity.create_policy.call_args.args[0]
    name = policy.member_policy_name(case.active[0]["id"])
    assert (request.name, request.compartment_id) == (name, CHILD)
    assert tuple(request.statements) == policy.member_statements(USER, COMP)


# Revoked authority releases before egress while an unknown policy send cannot be repeated.
@pytest.mark.parametrize("phase", ["authority", "scope", "policy", "uncertain"])
def test_shared_member_worker_failure_is_scoped(monkeypatch, phase):
    case = worker_case(monkeypatch)
    if phase == "authority":
        case.grant["status"] = "revoked"
    if phase == "scope":
        case.identity.list_compartments.return_value = NS(data=[], headers={})
    if phase == "policy":
        case.identity.create_policy.side_effect = oci.exceptions.ServiceError(
            429, "Busy", {}, "test"
        )
    if phase == "uncertain":
        case.steps["inputs"] = {"user": {"sent": True}}
    case.worker.run(case.identifier)
    case.worker.run(case.identifier)
    assert case.row["state"] == (
        "needs_attention" if phase in {"policy", "uncertain"} else "failed"
    )
    assert not case.active
    assert case.identity.create_policy.call_count == int(phase == "policy")
    assert case.users.create.call_count == int(phase == "policy")


# A stale concurrent checkpoint with no RETURNING row cannot authorize the provider mutation.
def test_shared_member_worker_does_not_send_without_a_committed_claim(monkeypatch):
    case = worker_case(monkeypatch, new=True)
    case.worker.engine.scalar.side_effect = None
    case.worker.engine.scalar.return_value = None
    case.worker.run(case.identifier)
    assert case.row["state"] == "queued"
    assert not case.active and not case.outcomes
    case.identity.create_compartment.assert_not_called()
    case.users.create.assert_not_called()


# Scoped policy compilation cannot promote the tenancy root or increase access families.
def test_workload_policy_groups_only_valid_nonroot_user_grants():
    other_user = "ocid1.user.oc1..syntheticother"
    statements = policy.workload_statements([(USER, COMP), (other_user, COMP), (USER, COMP)])
    assert len(statements) == 4
    assert all(all(value in line for value in (USER, other_user, COMP)) for line in statements)
    assert not any("all-resources" in line or " in tenancy" in line for line in statements)
    with pytest.raises(ValueError):
        policy.workload_statements([(USER, CHILD)])
    with pytest.raises(ValueError, match="POLICY_LIMIT"):
        policy.workload_statements(
            [(USER, f"ocid1.compartment.oc1..synthetic{index}") for index in range(13)]
        )


# Zero remaining grants go to the bound policy as an explicit empty update, with exact readback.
def test_last_member_revocation_retains_policy_identity(monkeypatch):
    identity, fence, capture = Mock(), Mock(), Mock()
    monkeypatch.setattr(policy, "require_write_transport", Mock())
    identity.update_policy.return_value = NS(data=NS(id=POLICY))
    identity.get_policy.return_value = NS(
        data=NS(
            id=POLICY,
            compartment_id=CHILD,
            name=policy.NAME,
            description=policy.DESCRIPTION,
            statements=[],
            lifecycle_state="ACTIVE",
        ),
        headers={"etag": "after-revocation"},
    )
    empty = policy.workload_statements(())
    assert empty == ()
    with pytest.raises(ValueError, match="EMPTY_CREATE"):
        policy.write_policy(identity, CHILD, uuid4(), None, empty, None, fence, capture)
    fence.assert_not_called()
    assert (
        policy.write_policy(identity, CHILD, uuid4(), POLICY, empty, "prior-etag", fence, capture)
        == POLICY
    )
    identity.create_policy.assert_not_called()
    identity.delete_policy.assert_not_called()
    identifier, request = identity.update_policy.call_args.args
    assert (identifier, request.statements) == (POLICY, [])
    assert identity.update_policy.call_args.kwargs["if_match"] == "prior-etag"
    policy.verify_policy(
        identity, CHILD, POLICY, empty, policy.workload_statements([(USER, COMP)]), Mock()
    )
    assert policy.preflight_policy(identity, CHILD, POLICY, empty, Mock()) == "after-revocation"


# A provider that rejects empty statements leaves the policy bound and produces no grant receipt.
def test_last_member_empty_update_rejection_never_deletes_policy(monkeypatch):
    identity, fence, capture = Mock(), Mock(), Mock()
    monkeypatch.setattr(policy, "require_write_transport", Mock())
    identity.update_policy.side_effect = oci.exceptions.ServiceError(
        400, "InvalidParameter", {}, ""
    )
    with pytest.raises(oci.exceptions.ServiceError):
        policy.write_policy(identity, CHILD, uuid4(), POLICY, (), "prior-etag", fence, capture)
    identity.update_policy.assert_called_once()
    fence.assert_called_once()
    identity.delete_policy.assert_not_called()
    capture.assert_not_called()


# A member policy uses only its exact human and non-root compartment identities.
def test_per_member_policy_statement_is_exact():
    assert policy.member_statements(USER, COMP) == (
        f"Allow any-user to manage all-resources in compartment id {COMP} "
        f"where request.user.id = '{USER}'",
    )
    with pytest.raises(ValueError):
        policy.member_statements(USER, CHILD)
    with pytest.raises(ValueError):
        policy.member_statements(USER + " or true", COMP)


# Separate associations receive separate root policy names with matching exact OCI readback.
def test_member_policy_uses_its_own_immutable_binding(monkeypatch):
    identity, fence, capture = Mock(), Mock(), Mock()
    monkeypatch.setattr(policy, "require_write_transport", Mock())
    first, second = uuid4(), uuid4()
    name = policy.member_policy_name(first)
    assert name != policy.member_policy_name(second)
    statements = policy.member_statements(USER, COMP)
    identity.create_policy.return_value = NS(data=NS(id=POLICY))
    assert (
        policy.write_policy(
            identity, CHILD, first, None, statements, None, fence, capture, name=name
        )
        == POLICY
    )
    details = identity.create_policy.call_args.args[0]
    assert (details.name, details.compartment_id, details.statements) == (
        name,
        CHILD,
        list(statements),
    )
    data = NS(
        id=POLICY,
        compartment_id=CHILD,
        name=name,
        description=policy.DESCRIPTION,
        lifecycle_state="ACTIVE",
        statements=list(statements),
    )
    identity.get_policy.return_value = NS(data=data, headers={})
    policy.verify_policy(identity, CHILD, POLICY, statements, (), Mock(), name=name)
    data.name = policy.member_policy_name(second)
    with pytest.raises(ValueError, match="BINDING_CHANGED"):
        policy.verify_policy(identity, CHILD, POLICY, statements, (), Mock(), name=name)
    identity.create_policy.assert_called_once()
    identity.update_policy.assert_not_called()


# Policy creation may be acknowledged before the independent policy GET can see the object.
def test_new_member_policy_readback_retries_its_acknowledged_id(monkeypatch):
    from otm.providers import read_backoff_oci

    case = worker_case(monkeypatch, profile="compartment-admin-2")
    visible = case.identity.get_policy.side_effect
    reads = iter([None, True])

    # Reproduce a brief exact-ID visibility failure while preserving the successful write.
    def get_policy(identifier, **kwargs):
        assert identifier == POLICY
        if next(reads) is None:
            raise oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic")
        return visible(identifier, **kwargs)

    case.identity.get_policy.side_effect = get_policy
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    case.worker._run(case.identifier)
    assert case.row["state"] == "succeeded"
    assert case.identity.get_policy.call_count == 2
    case.identity.create_policy.assert_called_once()


# Two members in the same compartment retain one statement each in the same policy.
def test_consolidated_member_worker_updates_verified_shared_policy(monkeypatch):
    case = worker_case(monkeypatch, profile="consolidated-admin-3")
    previous = ("ocid1.user.oc1..syntheticprevious", COMP)
    case.prior.append(previous)
    case.worker.run(case.identifier)
    assert case.row["state"] == "succeeded"
    case.identity.create_policy.assert_not_called()
    case.identity.update_policy.assert_called_once()
    assert case.identity.get_policy.call_count == 2
    identifier, request = case.identity.update_policy.call_args.args
    assert identifier == POLICY
    assert tuple(request.statements) == policy.consolidated_statements([previous, (USER, COMP)])
    assert len(request.statements) == 2
    assert all("manage all-resources" in statement for statement in request.statements)


# The common policy limit prevents a 51st statement before any provider write.
def test_consolidated_member_worker_capacity_stops_before_egress(monkeypatch):
    case = worker_case(monkeypatch, profile="consolidated-admin-3")
    case.prior.extend((f"ocid1.user.oc1..synthetic{index}", COMP) for index in range(50))
    case.worker.run(case.identifier)
    assert case.row["state"] == "failed"
    case.users.create.assert_not_called()
    case.identity.update_policy.assert_not_called()
    with pytest.raises(ValueError, match="POLICY_LIMIT"):
        policy.consolidated_statements([*case.prior, (USER, COMP)])


# Consolidation requires exact worker evidence for every active member in the registry.
@pytest.mark.parametrize("consolidated, allowed", [(True, True), (True, False), (False, False)])
def test_previous_shared_grants_require_complete_authority(consolidated, allowed):
    worker = shared.OciSharedMemberWorker(
        NS(engine=Mock(), workspace="synthetic", clock=lambda: NOW),
        Mock(),
    )
    connection = Mock()
    bindings = Mock()
    bindings.all.return_value = [(USER, COMP, allowed)]
    predecessor = Mock()
    predecessor.scalar_one_or_none.return_value = POLICY
    connection.execute.side_effect = [bindings, predecessor]
    if consolidated and not allowed:
        with pytest.raises(ValueError, match="MEMBER_BINDING_UNVERIFIED"):
            worker._previous(connection, uuid4(), consolidated=consolidated)
        assert connection.execute.call_count == 1
    else:
        grants, prior = worker._previous(connection, uuid4(), consolidated=consolidated)
        assert grants == (((USER, COMP),) if allowed else ())
        assert prior == POLICY


# Freeze a selected member and seed the two exact provider representations.
def retirement_case():
    binding = ChildUserBinding(
        purpose="member",
        scope=ChildIdentityScope(
            parent_tenancy_ocid=PARENT,
            tenancy_ocid=CHILD,
            domain_ocid="ocid1.domain.oc1..synthetic",
        ),
        scim_id="1" * 32,
        user_ocid=USER,
        user_name="member@example.test",
        external_id="synthetic-marker",
    )
    users, guard = Mock(), Mock()
    users.scope = binding.scope
    entry = NS(
        id=binding.scim_id,
        ocid=USER,
        tenancy_ocid=CHILD,
        domain_ocid=binding.scope.domain_ocid,
        user_name=binding.user_name,
        external_id=binding.external_id,
        delete_in_progress=False,
        groups=[],
        meta=NS(version="weak-version"),
        urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=NS(
            is_federated_user=False,
            accounts=[],
            synced_from_app=None,
            delegated_authentication_target_app=None,
            app_roles=[],
            grants=[],
        ),
    )
    users.client.get_user.return_value = NS(data=entry, headers={})
    return binding, users, guard, entry


# A guarded delete targets the immutable SCIM ID with its exact version and no forced references.
def test_shared_retirement_uses_exact_conditional_nonforce_request():
    from otm.providers import shared_member_retirement_oci as retire

    binding, users, guard, _ = retirement_case()
    fence, capture = Mock(), Mock()
    etag = retire.require_member_identity(users, binding, guard)
    retire.delete_member_identity(users, binding, etag, fence, capture)
    assert users.client.delete_user.call_args.args == (binding.scim_id,)
    assert users.client.delete_user.call_args.kwargs["if_match"] == "weak-version"
    assert users.client.delete_user.call_args.kwargs["force_delete"] is False
    fence.assert_called_once_with()
    capture.assert_called_once_with(binding.scim_id)
    guard.assert_called_once_with()


# Foreign relationships, reused identities, and omitted versions stop dispatch.
@pytest.mark.parametrize(
    "field, value",
    [("groups", ["other"]), ("external_id", "foreign"), ("meta", None), ("domain_ocid", PARENT)],
)
def test_shared_retirement_rejects_changed_identity(field, value):
    from otm.providers import shared_member_retirement_oci as retire

    binding, users, guard, entry = retirement_case()
    setattr(entry, field, value)
    with pytest.raises(ValueError, match="RETIREMENT_BINDING_CHANGED"):
        retire.require_member_identity(users, binding, guard)
    users.client.get_user.assert_called_once()
    users.client.delete_user.assert_not_called()


# The native 404 and positive SCIM empty inventory are both required.
def test_shared_retirement_proves_absence_without_resending(monkeypatch):
    from otm.providers import read_backoff_oci
    from otm.providers import shared_member_retirement_oci as retire

    binding, users, guard, entry = retirement_case()
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    users.identity.get_user.side_effect = [
        NS(data=NS(id=binding.user_ocid, compartment_id=CHILD)),
        oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic"),
    ]
    users.client.list_users.side_effect = [
        NS(data=NS(total_results=1, resources=[entry])),
        NS(data=NS(total_results=0, resources=[])),
    ]
    retire.verify_member_absent(users, binding, guard)
    assert all(call.args == (USER,) for call in users.identity.get_user.call_args_list)
    assert users.client.list_users.call_count == 2 and guard.call_count == 4
    users.client.delete_user.assert_not_called()


# A denied or incomplete SCIM inventory cannot turn a native 404 into deletion evidence.
@pytest.mark.parametrize(
    "response",
    [
        oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "synthetic"),
        NS(data=NS(total_results=1, resources=[])),
        NS(data=NS(total_results=1, resources=[NS(id="foreign")])),
    ],
)
def test_shared_retirement_rejects_unproven_absence(response):
    from otm.providers import shared_member_retirement_oci as retire

    binding, users, guard, _ = retirement_case()
    users.identity.get_user.side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    users.client.list_users.side_effect = [response]
    with pytest.raises(ValueError, match="UNVERIFIED"):
        retire.verify_member_absent(users, binding, guard)
    users.client.list_users.assert_called_once()


# After a send with unknown outcome the worker reads exact effects instead of sending again.
@pytest.mark.parametrize("prior", [None, {"sent": True}, {"ack": POLICY}])
def test_shared_worker_removal_reconciles_and_preserves_other_grants(monkeypatch, prior):
    binding, users, guard, _ = retirement_case()
    intent = NS(target=NS(tenancy_ocid=CHILD), associations=[NS(compartment_ocid=COMP)])
    identity = Mock()
    worker = NS(_checkpoint=Mock(), _publish_removal=Mock())
    other = "ocid1.user.oc1..syntheticother"
    identifier = uuid4()
    calls = []

    # Model OCI's independent ETag check and policy acknowledgement.
    def write(_identity, _child, _operation, _policy, _desired, _etag, fence, capture):
        fence()
        calls.append("policy-write")
        capture(POLICY)

    # Model the identity deletion boundary without making an SDK call.
    def delete(_users, _binding, _etag, fence, capture):
        fence()
        calls.append("user-delete")
        capture(binding.scim_id)

    monkeypatch.setattr(policy, "preflight_policy", Mock(return_value="etag"))
    monkeypatch.setattr(policy, "write_policy", Mock(side_effect=write))
    monkeypatch.setattr(
        policy, "verify_policy", Mock(side_effect=lambda *_: calls.append("policy-read"))
    )
    monkeypatch.setattr(shared, "require_member_identity", Mock(return_value="user-etag"))
    monkeypatch.setattr(shared, "delete_member_identity", Mock(side_effect=delete))
    monkeypatch.setattr(
        shared, "verify_member_absent", Mock(side_effect=lambda *_: calls.append("user-read"))
    )
    receipts = {"policy": prior, "user": prior if prior == {"sent": True} else None}
    shared.OciSharedMemberWorker._remove(
        worker,
        identifier,
        intent,
        binding,
        identity,
        users,
        ((USER, COMP), (other, COMP)),
        POLICY,
        receipts,
        guard,
    )
    assert policy.verify_policy.call_args.args[3] == policy.member_statements(other, COMP)
    expected = ["policy-read", "user-read"]
    if prior is None:
        expected.insert(0, "policy-write")
    if prior != {"sent": True}:
        expected.insert(-1, "user-delete")
    assert calls == expected
    worker._publish_removal.assert_called_once_with(identifier, binding, POLICY)


# A protected reference added during policy verification stops the first identity write.
def test_shared_worker_rechecks_member_after_revoking_policy(monkeypatch):
    binding, users, guard, _ = retirement_case()
    intent = NS(target=NS(tenancy_ocid=CHILD), associations=[NS(compartment_ocid=COMP)])
    worker = NS(_checkpoint=Mock(), _publish_removal=Mock())
    monkeypatch.setattr(
        shared,
        "require_member_identity",
        Mock(side_effect=["initial-etag", ValueError("OCI_MEMBER_RETIREMENT_BINDING_CHANGED")]),
    )
    monkeypatch.setattr(policy, "preflight_policy", Mock(return_value="policy-etag"))
    monkeypatch.setattr(policy, "write_policy", Mock())
    monkeypatch.setattr(policy, "verify_policy", Mock())
    delete = Mock()
    monkeypatch.setattr(shared, "delete_member_identity", delete)
    with pytest.raises(ValueError, match="RETIREMENT_BINDING_CHANGED"):
        shared.OciSharedMemberWorker._remove(
            worker,
            uuid4(),
            intent,
            binding,
            Mock(),
            users,
            ((USER, COMP),),
            POLICY,
            {},
            guard,
        )
    assert policy.verify_policy.call_args.args[3] == policy.VACANT_STATEMENTS
    delete.assert_not_called()
    worker._publish_removal.assert_not_called()


# Exercise the accepted removal through the worker, including protected receipt publication.
@pytest.mark.parametrize("failure", [None, "reused", "source", "unverified"])
def test_shared_worker_publishes_only_a_verified_personal_removal(monkeypatch, failure):
    binding, _, _, _ = retirement_case()
    case = worker_case(monkeypatch, profile="consolidated-admin-3")
    intent = case.intent
    intent.action = "remove_member"
    intent.oci_shared_member = "consolidated-remove-1"
    intent.oci_member_enrollment_operation = uuid4()
    link = dict(
        id=intent.pending_association_id,
        person_id=intent.target.person_id,
        status="active",
        role="member",
        operation_id=None,
        user_ocid=USER,
        compartment_ocid=COMP,
    )
    case.child["revision"] = 4
    intent.associations = (
        NS(id=link["id"], tenancy_revision=4, compartment_ocid=COMP, user_ocid=USER),
    )
    case.state.associations.return_value = (
        (link, {**link, "id": uuid4()}) if failure == "reused" else (link,)
    )
    case.prior.append((USER, COMP))
    source = uuid4() if failure == "source" else intent.oci_member_enrollment_operation
    monkeypatch.setattr(shared, "member_enrollment", Mock(return_value=(source, binding)))
    case.users.scope = binding.scope

    # Both provider effects are represented by the same durable receipts used on redelivery.
    def remove(
        identifier, _intent, _binding, _identity, _users, _grants, _policy, _receipts, guard
    ):
        guard()
        case.worker._checkpoint(identifier, "policy", None, {"sent": True}, sending=True)
        case.worker._checkpoint(identifier, "policy", {"sent": True}, {"ack": POLICY})
        case.worker._checkpoint(identifier, "user", None, {"sent": True}, sending=True)
        if failure != "unverified":
            case.worker._checkpoint(identifier, "user", {"sent": True}, {"ack": binding.scim_id})
        case.worker._publish_removal(identifier, binding, POLICY)

    case.worker._remove = remove
    case.worker.run(case.identifier)
    if failure:
        assert case.row["state"] == ("needs_attention" if failure == "unverified" else "failed")
        assert not case.active
    else:
        assert case.row["state"] == "succeeded"
        assert case.active[0]["status"] == "removed"
        assert case.active[0]["cleanup_required"] is True
        assert case.steps["inputs"]["removed"] == str(link["id"])


# Only a matching originally enrolled account can establish removal authority.
@pytest.mark.parametrize("bad", [None, "missing", "foreign"])
def test_member_removal_source_requires_verified_enrollment(monkeypatch, bad):
    from otm.storage.organization import OrganizationConflict
    from otm.tenancies import member_enrollment_oci as enrollment

    binding, _, _, _ = retirement_case()
    operation_id, child_id, association_id, person_id = (uuid4() for _ in range(4))
    child = dict(id=child_id, tenancy_ocid=CHILD, parent_tenancy_ocid=PARENT)
    link = dict(
        id=association_id, person_id=person_id, role="member", user_ocid=USER, compartment_ocid=COMP
    )
    inputs = dict(user={"ack": binding.model_dump()}, binding={"compartment_ocid": COMP})
    connection = Mock()
    connection.execute.return_value.mappings.return_value.one_or_none.return_value = (
        None if bad == "missing" else dict(id=operation_id, inputs=inputs)
    )
    original = NS(
        action="join_shared",
        oci_shared_member="consolidated-admin-3",
        pending_tenancy_id=child_id,
        pending_association_id=association_id,
        target=NS(person_id=person_id, tenancy_ocid=CHILD),
    )
    monkeypatch.setattr(enrollment, "load_intent", Mock(return_value=NS(intent=original)))
    if bad == "foreign":
        original.pending_association_id = uuid4()
    if bad:
        with pytest.raises(OrganizationConflict, match="EXACT_PERSONAL_IDENTITY_REQUIRED"):
            enrollment.member_enrollment(connection, "fixture", child, link)
    else:
        assert enrollment.member_enrollment(connection, "fixture", child, link) == (
            operation_id,
            binding,
        )


# Retain successful reads when a later lookup throttles. A revoked guard stops the retry.
@pytest.mark.parametrize("phase", ["before", "after"])
def test_shared_retirement_limits_throttle_retries_to_the_affected_read(monkeypatch, phase):
    from otm.providers import read_backoff_oci
    from otm.providers import shared_member_retirement_oci as retire

    binding, users, guard, _ = retirement_case()
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    throttled = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")
    if phase == "before":
        users.client.get_user.side_effect = throttled
        guard.side_effect = [None, ValueError("OCI_SHARED_AUTHORITY_CHANGED")]
        with pytest.raises(ValueError, match="AUTHORITY_CHANGED"):
            retire.require_member_identity(users, binding, guard)
        users.client.get_user.assert_called_once()
    else:
        users.identity.get_user.side_effect = oci.exceptions.ServiceError(
            404, "NotAuthorizedOrNotFound", {}, "synthetic"
        )
        users.client.list_users.side_effect = throttled
        with pytest.raises(oci.exceptions.ServiceError) as rejected:
            retire.verify_member_absent(users, binding, guard)
        assert rejected.value.status == 429
        users.identity.get_user.assert_called_once()
        assert users.identity.get_user.call_args.args == (USER,)
        assert users.client.list_users.call_count == 4
    users.client.delete_user.assert_not_called()


# Both retained and removed former owners publish only from the verified replacement checkpoint.
@pytest.mark.parametrize(
    "keep, invalid, enrolled, was_owner",
    [
        (True, False, True, False),
        (False, False, False, False),
        (False, True, False, False),
        (True, False, True, True),
    ],
)
def test_native_owner_handoff_publishes_the_exact_successor(
    monkeypatch, keep, invalid, enrolled, was_owner
):
    case = worker_case(monkeypatch, profile="consolidated-admin-3")
    binding, *_ = retirement_case()
    intent = case.intent
    intent.action = "transfer_owner"
    intent.oci_owner_transfer = "owner-transfer-1"
    intent.oci_shared_member = None
    recipient = uuid4()
    old_id, new_id = uuid4(), uuid4()
    plan = NS(
        id=old_id,
        tenancy_revision=1,
        person_id=intent.target.person_id,
        tenancy_id=case.child["id"],
        tenancy_ocid=CHILD,
        user_ocid="ocid1.user.oc1..former",
        recipient_person_id=recipient,
        recipient_association_id=uuid4() if enrolled else None,
        recipient_user_ocid=binding.user_ocid if enrolled else None,
        recipient_scim_id=binding.scim_id if enrolled else None,
        recipient_compartment_ocid=(CHILD if was_owner else COMP) if enrolled else None,
        recipient_retained_owner=was_owner,
        new_association_id=new_id,
        former_owner_disposition="keep_member" if keep else "remove",
        compartment_ocid=CHILD,
    )
    intent.associations = (plan,)
    case.child["revision"] = 1
    old = dict(
        id=old_id,
        role="owner",
        status="active",
        user_ocid=plan.user_ocid,
        operation_id=None,
        compartment_ocid=CHILD,
    )
    case.state.eligible = Mock(return_value=True)
    case.state.people[recipient] = NS(email=intent.email_contacts.owner.original_email)

    member = dict(
        id=plan.recipient_association_id,
        person_id=recipient,
        role="member",
        status="active",
        user_ocid=binding.user_ocid,
        compartment_ocid=plan.recipient_compartment_ocid,
        operation_id=None,
    )

    # Return the exact enrolled recipient when present, while retaining one active owner.
    def associations(*, person=None, tenant=None):
        assert tenant == plan.tenancy_id
        if person == recipient:
            return (member,) if enrolled else ()
        return (old, member) if enrolled and person is None else (old,)

    case.state.associations.side_effect = associations
    monkeypatch.setattr(shared, "member_enrollment", Mock(return_value=(uuid4(), binding)))

    monkeypatch.setattr(shared, "retained_owner_access", Mock(return_value=(binding, None, None)))

    # Supply the worker's durable ack boundary and finish through normal publication.
    def transfer(
        dispatcher,
        identifier,
        _intent,
        _child,
        _former,
        _recipient,
        _receipts,
        _grants,
        _policy_id,
        *,
        retained=None,
    ):
        for phase, value in (
            ("recipient", binding.model_dump(mode="json")),
            ("group", "g"),
            ("role", "r"),
            ("outgoing", "out"),
            ("policy", POLICY),
        ):
            if was_owner:
                assert retained[0] == binding
                if phase in {"recipient", "group", "role"}:
                    dispatcher._checkpoint(identifier, phase, None, {"ack": value})
                continue
            if invalid and phase == "outgoing":
                continue
            dispatcher._checkpoint(identifier, phase, None, {"sent": True}, sending=True)
            dispatcher._checkpoint(identifier, phase, {"sent": True}, {"ack": value})
        dispatcher._publish_transfer(identifier, binding, POLICY)

    monkeypatch.setattr(shared, "run_owner_transfer", transfer)
    case.worker.run(case.identifier)
    if invalid:
        assert case.row["state"] == "needs_attention" and not case.active
    else:
        assert case.row["state"] == "succeeded"
        previous, current = case.active[0], case.active[-1]
        assert previous["role"] == ("member" if keep else "owner")
        assert previous["status"] == ("active" if keep else "removed")
        assert current["id"] == new_id and current["person_id"] == recipient
        assert current["user_ocid"] == binding.user_ocid and current["compartment_ocid"] == CHILD
        assert case.steps["inputs"]["kept_owner"] == (str(old_id) if keep else None)


# Standalone retained removal checkpoints the old administrator and preserves the current owner.
def test_retained_member_removal_publishes_without_policy_receipt(monkeypatch):
    case = worker_case(monkeypatch, profile="consolidated-admin-3")
    binding, *_ = retirement_case()
    intent = case.intent
    intent.action = "remove_member"
    intent.oci_shared_member = "consolidated-remove-1"
    intent.oci_retained_member_removal = True
    member = dict(
        id=intent.pending_association_id,
        status="active",
        role="member",
        operation_id=None,
        user_ocid=binding.user_ocid,
        compartment_ocid=None,
    )
    owner = dict(id=uuid4(), status="active", role="owner", user_ocid="ocid1.user.oc1..current")
    case.child["revision"] = 4
    intent.associations = (
        NS(id=member["id"], tenancy_revision=4, compartment_ocid=None, user_ocid=binding.user_ocid),
    )
    case.state.associations.side_effect = lambda *, person=None, tenant: (
        (member,) if person else (member, owner)
    )
    monkeypatch.setattr(shared, "retained_owner_access", Mock(return_value=(binding, None, None)))

    # The tested publication path receives only the three separate exact retirement receipts.
    def retire(dispatcher, identifier, _child, current, proof, _receipts):
        assert current == owner and proof[0] == binding
        for phase, value in (
            ("outgoing", binding.scim_id),
            ("former_group", "group"),
            ("former_role", "role"),
        ):
            dispatcher._checkpoint(identifier, phase, None, {"sent": True}, sending=True)
            dispatcher._checkpoint(identifier, phase, {"sent": True}, {"ack": value})
        dispatcher._publish_removal(identifier, binding, None)

    monkeypatch.setattr(shared, "run_retained_member_removal", retire)
    case.worker.run(case.identifier)
    assert case.row["state"] == "succeeded" and case.active[0]["status"] == "removed"
    assert "policy" not in case.steps["inputs"]
    case.worker._previous.assert_not_called()


# Verify initial adopted-user deletion and read-only redelivery with exact scope and protected IDs.
@pytest.mark.parametrize(
    "mode", ["delete", "changed", "protected", "replay", "reconcile", "wrong_ack", "not_accepted"]
)
def test_adopted_member_retirement_preserves_shared_objects(monkeypatch, mode):
    from otm.providers import shared_member_retirement_oci as retire

    binding, users, guard, entry = retirement_case()
    target = NS(
        domain_ocid=binding.scope.domain_ocid,
        identity=NS(
            user_ocid=binding.user_ocid, scim_id=binding.scim_id, user_name=binding.user_name
        ),
    )
    entry.active = True
    entry.external_id = None
    if mode == "changed":
        entry.ocid = "ocid1.user.oc1..changed"
    users.client.delete_user.return_value = NS(status=400 if mode == "not_accepted" else 204)
    protected = (binding,) if mode == "protected" else ()
    receipt = (
        {"ack": binding.scim_id}
        if mode == "replay"
        else {"sent": True}
        if mode == "reconcile"
        else {"ack": "wrong"}
        if mode == "wrong_ack"
        else None
    )
    absent = Mock()
    monkeypatch.setattr(retire, "verify_member_absent", absent)
    fence, capture = Mock(), Mock()
    args = (users, target, protected, receipt, guard, fence, capture)
    if mode in {"changed", "protected", "wrong_ack", "not_accepted"}:
        with pytest.raises(ValueError, match="OCI_MEMBER_RETIREMENT_"):
            retire.retire_adopted_member(*args, purpose="member")
        absent.assert_not_called()
        if mode != "not_accepted":
            fence.assert_not_called()
            users.client.delete_user.assert_not_called()
    else:
        value = retire.retire_adopted_member(*args, purpose="member")
        assert value.user_ocid == binding.user_ocid and value.adopted and value.external_id is None
        absent.assert_called_once_with(users, value, guard, purpose="member")
        assert users.client.delete_user.call_count == int(mode == "delete")
        if mode != "replay":
            capture.assert_called_once_with(binding.scim_id)


# The native worker still proves a different current owner before publishing an adopted removal.
@pytest.mark.parametrize("fail_proof", [False, True])
def test_shared_worker_dispatches_only_verified_adopted_member(monkeypatch, fail_proof):
    case = worker_case(monkeypatch, profile="consolidated-remove-1")
    binding, _, _, _ = retirement_case()
    access = Mock()
    access.model_dump.return_value = {"approved": "binding"}
    case.intent.action = "remove_member"
    case.child["revision"] = 4
    association = NS(
        id=case.intent.pending_association_id,
        tenancy_revision=4,
        user_ocid=USER,
        compartment_ocid=COMP,
        imported_access=access,
    )
    case.intent.associations = (association,)
    member = dict(
        id=association.id,
        user_ocid=USER,
        compartment_ocid=COMP,
        role="member",
        status="active",
        operation_id=None,
        imported_access={"approved": "binding"},
    )
    owner = dict(
        id=uuid4(), user_ocid="ocid1.user.oc1..syntheticowner", role="owner", status="active"
    )
    case.state.associations.side_effect = lambda *, tenant, person=None: (
        (member,) if person else (member, owner)
    )
    genesis = NS(signer=NS(subject=Mock()), recovery=NS(subject=Mock()))
    case.worker.runtime.source = Mock(return_value=(genesis, None))
    case.worker.runtime._configuration_signer = Mock()
    proof = Mock(side_effect=ValueError("OCI_OWNER_TRANSFER_PROOF_CHANGED") if fail_proof else None)
    monkeypatch.setattr(shared, "prove_current_oci_owner", proof)

    # A successful cascade records its real send and acknowledgment boundaries in order.
    def retire(users, approved, protected, receipts, guard, fence, capture, *, purpose):
        assert proof.call_count == 1 and approved is access and purpose == "member"
        assert protected[-1] is proof.return_value and receipts is None
        fence()
        capture(binding.scim_id)
        return binding

    delete = Mock(side_effect=retire)
    monkeypatch.setattr(shared, "retire_adopted_member", delete)
    if fail_proof:
        with pytest.raises(ValueError, match="OCI_OWNER_TRANSFER_PROOF_CHANGED"):
            case.worker._run(case.identifier)
        delete.assert_not_called()
    else:
        case.worker._run(case.identifier)
        assert case.row["state"] == "succeeded"
        assert case.active[-1]["status"] == "removed"
        case.worker._previous.assert_not_called()
