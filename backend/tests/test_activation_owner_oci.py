"""An activating administrator can own their own tenancy without a duplicate creation."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from test_onboarding_retirement_oci import retirement_case
from test_setup_oci import setup_case
from test_setup_runner_oci import establish_child_setup, runner_case

from otm.email_policy import EmailContacts, MailPolicy
from otm.operations.contracts import canonical_hash
from otm.providers.activation_owner_oci import observe_activation_owner
from otm.providers.onboarding_retirement_oci import ChildRetirementInput, retirement_keys
from otm.tenancies.activation_owner_oci import adopt_activation_owner, owner_plans
from otm.tenancies.setup_oci import ChildSetupBlocked
from otm.tenancies.setup_oci_policy import require_fixed_plan, user_input


# Only the exact employee matches, even when staging redirects all activation messages.
def with_owner(intent, environment="staging", same=True):
    mail = MailPolicy(
        environment=environment,
        email_override="owner@example.test" if environment == "staging" else None,
    )
    contacts = EmailContacts(
        activation=mail.route("owner@example.test"),
        owner=mail.route("owner@example.test" if same else "other@example.test"),
    )
    return intent.model_copy(
        update={
            "email_contacts": contacts,
            "oci_owner_profile": "email-1",
            "oci_resource_environment": environment,
        }
    )


# Mirror the seeded role inventory, which includes service and derived user records.
def owner_case(monkeypatch):
    c = setup_case()
    h = retirement_case(monkeypatch)
    c.intent = with_owner(c.intent)
    c.authority._intent.return_value = c.intent
    c.h = h
    c.frozen = user_input(c.intent, c.identifier, "owner")
    c.users = Mock(scope=h.scope)
    t = h.proof.administrator_targets
    c.user = NS(
        id=h.proof.activation_scim_id,
        ocid=h.proof.activation_user_ocid,
        external_id=None,
        user_name=c.frozen.request.user_name,
        active=True,
        delete_in_progress=False,
        tenancy_ocid=h.scope.tenancy_ocid,
        domain_ocid=h.scope.domain_ocid,
        urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=NS(is_federated_user=False),
        emails=[NS(primary=True, value=c.frozen.request.user_name)],
    )
    c.users.client.get_user.return_value = NS(data=c.user)
    c.membership = NS(
        id="ocid1.groupmembership.oc1..synthetic",
        group_id=t.group_ocid,
        user_id=c.user.ocid,
        compartment_id=h.scope.tenancy_ocid,
        lifecycle_state="ACTIVE",
    )
    c.users.identity.list_user_group_memberships.return_value = NS(data=[c.membership], headers={})
    c.grant = NS(
        id="f" * 32,
        domain_ocid=h.scope.domain_ocid,
        tenancy_ocid=h.scope.tenancy_ocid,
        delete_in_progress=False,
        grant_mechanism="ADMINISTRATOR_TO_GROUP",
        grantee=NS(type="Group", value=t.group_id),
        app=NS(value="IDCSAppId"),
        entitlement=NS(attribute_name="appRoles", attribute_value=t.role_id),
        is_fulfilled=True,
    )
    c.grants = NS(
        start_index=1,
        total_results=3,
        resources=[
            NS(grant_mechanism="SERVICE_MANAGER_TO_USER"),
            NS(grant_mechanism="GROUP_MEMBERSHIP"),
            c.grant,
        ],
    )
    c.users.client.list_grants.return_value = NS(data=c.grants)
    monkeypatch.setattr(
        "otm.tenancies.activation_owner_oci.approved_context", Mock(return_value=(None, h.proof))
    )
    c.args = (c.kernel, c.identifier, c.intent, c.users, h.proof)
    return c


# Both environments skip all three mutations only for the intended activation owner.
@pytest.mark.parametrize("environment", ["production", "staging"])
@pytest.mark.parametrize("same", [True, False])
def test_self_setup_route(monkeypatch, environment, same):
    c = runner_case(monkeypatch)
    c.authority._intent.return_value = with_owner(c.intent, environment, same)
    adopt = Mock(return_value=c.subjects["owner"])
    monkeypatch.setattr("otm.tenancies.activation_owner_oci.adopt_activation_owner", adopt)
    establish_child_setup(
        c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory
    )
    assert adopt.call_count == int(same)
    assert ("user:owner" in c.calls) is not same
    assert "baseline" in c.calls


# An existing conflict may reconcile from the frozen activation IDs. Other failures remain held.
@pytest.mark.parametrize("status", [None, 409, 500])
def test_activation_atomic_adoption(monkeypatch, status):
    c = owner_case(monkeypatch)
    if status:
        raw = next(owner_plans(c.frozen, c.h.protected[-1], c.h.proof.administrator_targets))
        plan = raw.model_copy(
            update={
                "inputs": c.frozen,
                "input_hash": canonical_hash(c.frozen.model_dump(mode="json")),
            }
        )
        proof, _ = c.kernel.claim(c.identifier, plan)
        c.kernel.failed(
            proof,
            not_sent=False,
            failure=oci.exceptions.ServiceError(
                status, "Conflict", {"opc-request-id": "synthetic"}, "synthetic"
            ),
        )
        c.row["state"] = "queued"
    if status == 500:
        with pytest.raises(ValueError, match="ATTEMPT_CHANGED"):
            adopt_activation_owner(*c.args)
        assert c.steps["oci:user:owner"]["state"] == "needs_attention"
        return
    owner = adopt_activation_owner(*c.args)
    assert owner.adopted and owner.user_ocid == c.h.proof.activation_user_ocid
    assert adopt_activation_owner(*c.args) == owner
    assert c.users.client.list_grants.call_count == 1
    assert len(c.steps) == 3 and all(step["state"] == "verified" for step in c.steps.values())
    assert c.steps["oci:access:owner:role"]["last_outcome"]["receipt"]["via_administrators"]
    if status:
        assert any(e["data"].get("http_status") == 409 for e in c.events.values())
    for plan in owner_plans(c.frozen, owner, c.h.proof.administrator_targets):
        require_fixed_plan(
            plan, c.intent, c.identifier, c.h.proof, lambda _: owner, automation_public=Mock()
        )
        with pytest.raises(ChildSetupBlocked):
            c.kernel.claim(c.identifier, plan)
    protected = (*c.h.protected[:2], owner)
    assert retirement_keys(c.h.proof, protected) == (
        "bootstrap_key",
        "bootstrap_user",
        "bootstrap_secret",
    )
    ChildRetirementInput(logical_key="bootstrap_user", handoff=c.h.proof, protected=protected)
    with pytest.raises(ValueError):
        ChildRetirementInput(logical_key="activation_user", handoff=c.h.proof, protected=protected)
    c.users.create.assert_not_called()


# Partial or foreign evidence must stop before any owner or baseline writes.
@pytest.mark.parametrize(
    "damage", ["mail", "scim", "group", "page", "role", "pending", "cancel", "foreign"]
)
def test_activation_requires_exact_scope_and_grants(monkeypatch, damage):
    c = owner_case(monkeypatch)
    if damage == "mail":
        c.user.emails[0].value = "other@example.test"
    elif damage == "scim":
        c.user.id = "a" * 32
    elif damage == "group":
        c.membership.lifecycle_state = "INACTIVE"
    elif damage == "page":
        c.users.identity.list_user_group_memberships.return_value.headers["opc-next-page"] = "next"
    elif damage == "role":
        c.grant.grant_mechanism = "GROUP_MEMBERSHIP"
    elif damage == "pending":
        c.grant.is_fulfilled = False
    elif damage == "cancel":
        c.row["state"] = "cancelled"
    else:
        c.grants.total_results = 4
    with pytest.raises(ValueError):
        adopt_activation_owner(*c.args)
    assert not c.steps
    c.users.create.assert_not_called()


# A rate-limited grant list reuses the successful user and membership reads.
def test_activation_throttle(monkeypatch):
    c = owner_case(monkeypatch)
    monkeypatch.setattr("time.sleep", Mock())
    c.users.client.list_grants.side_effect = [
        oci.exceptions.ServiceError(429, "Busy", {}, "busy"),
        NS(data=c.grants),
    ]
    observe_activation_owner(c.users, c.frozen.request, c.h.proof, Mock())
    assert (
        c.users.client.get_user.call_count
        == c.users.identity.list_user_group_memberships.call_count
        == 1
    )
    assert c.users.client.list_grants.call_count == 2


# An unknown insert count is harmless, but no returned attempt must roll back publication.
def test_activation_requires_returned_attempt(monkeypatch):
    from sqlalchemy.sql.dml import Insert

    c = owner_case(monkeypatch)
    execute = c.connection.execute.side_effect

    # Simulate a lost match without treating the driver's optimistic row count as evidence.
    def missing_attempt(statement):
        if isinstance(statement, Insert):
            result = Mock(rowcount=1)
            result.scalar_one_or_none.return_value = None
            return result
        return execute(statement)

    c.connection.execute.side_effect = missing_attempt
    with pytest.raises(ValueError, match="OCI_SETUP_ATTEMPT_CHANGED"):
        adopt_activation_owner(*c.args)
    assert not c.steps
