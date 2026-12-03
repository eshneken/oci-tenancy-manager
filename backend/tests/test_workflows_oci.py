"""OCI admission rejects stale context and queues exact intent without registry writes."""

from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_creation_dispatch import creation_case
from test_tenancy_workflow_units import NOW, command, person, principal, registry

from otm.email_policy import EmailContacts, MailPolicy
from otm.providers.discovery_oci import DiscoverySnapshot
from otm.recovery_console import RecoveryConsoleSettings
from otm.storage.organization import OrganizationConflict
from otm.tenancies.views import CreationRegion
from otm.tenancies.workflows_oci import OciOrganizationWorkflows

__all__ = ["registry"]


# Real organization graph/contracts drive eligibility while SQL and provider calls stay inspectable.
def workflow_case(registry, monkeypatch):
    c = creation_case()
    c.state = registry
    c.person = person(registry)
    c.principal = principal()
    profile = NS(
        billing_currency="USD",
        resource_environment="development",
        enabled=True,
        allow_oracle_security_notices=True,
        policy_revision=uuid4(),
        organization_id="synthetic-org",
    )
    mail = MailPolicy(environment="local", email_override="capture@example.test")
    activation = MailPolicy(environment="local", email_override="activation@example.test")
    c.settings = NS(
        provider_mode="oci",
        oci_creation=profile,
        oci=NS(tenancy_ocid="ocid1.tenancy.oc1..syntheticparent"),
        recovery_console=RecoveryConsoleSettings(allowed_cidrs=["192.0.2.0/24"]),
        mail_policy=lambda: mail,
        activation_mail_policy=lambda: activation,
    )
    c.provider = Mock()
    c.provider.discover.return_value = DiscoverySnapshot(
        parent_tenancy_ocid=c.settings.oci.tenancy_ocid,
        organization_id=profile.organization_id,
        observed_at=NOW,
        regions=(CreationRegion(identifier="us-ashburn-1", name="Synthetic"),),
        tenancies=(),
    )
    c.store, c.queue, c.onboarding = Mock(), Mock(), Mock()
    c.store.engine = c.engine
    c.store._principal.return_value = registry.workspace

    # The store transaction is the same caller-owned connection used by all writes and enqueue.
    @contextmanager
    def write(user):
        with c.engine.begin() as connection:
            yield connection, registry.workspace, NOW

    c.store._write.side_effect = write
    c.connection.execute.return_value = Mock(
        scalars=Mock(return_value=Mock(all=Mock(return_value=[]))),
        mappings=Mock(
            return_value=Mock(
                one=Mock(return_value={"id": uuid4(), "authorization_revision": uuid4()})
            )
        ),
    )
    c.service = OciOrganizationWorkflows(
        c.store,
        lambda: c.settings,
        lambda: c.provider,
        c.queue,
        c.onboarding,
        name_check=Mock(return_value=True),
    )
    c.service._replay = Mock(return_value=None)
    c.service._email_contacts = Mock(
        return_value=EmailContacts(
            activation=activation.route("operator@example.test"), owner=mail.route(c.person.email)
        )
    )
    c.service._close_related = Mock()
    c.service._audit_decision = Mock()
    monkeypatch.setattr("otm.tenancies.workflows_oci.read_snapshot", lambda engine: engine.begin())
    monkeypatch.setattr("otm.tenancies.workflows_oci.registry_state", Mock(return_value=registry))
    monkeypatch.setattr("otm.tenancies.workflows_oci.require_published_baseline", Mock())
    monkeypatch.setattr(
        "otm.tenancies.workflows_oci.current_baseline", Mock(return_value=c.intent.baseline)
    )
    c.command = command(registry, c.person, "create_tenancy", name="syntheticpilot")
    return c


# Exact name, scope, baseline, grants and separate activation/owner routes are frozen together.
def test_oci_admission_frozen_source_and_no_registry_write(registry, monkeypatch):
    c = workflow_case(registry, monkeypatch)
    receipt = c.service.act(c.principal, c.command)
    assert receipt.provider_mode == "oci" and receipt.state == "queued"
    inserts = [
        x.args[0]
        for x in c.connection.execute.call_args_list
        if getattr(x.args[0], "is_insert", False)
    ]
    assert {x.table.name for x in inserts} == {"otm_operation", "audit_event"}
    event = next(x.compile().params for x in inserts if x.table.name == "audit_event")
    intent = event["data"]["intent"]
    assert intent["name"] == "syntheticpilot" and intent["onboarding_version"] == 5
    assert intent["target"]["tenancy_ocid"] is None
    assert intent["email_contacts"]["activation"]["effective_email"] == "activation@example.test"
    assert intent["email_contacts"]["owner"]["effective_email"] == "capture@example.test"
    assert intent["recovery_console_fingerprint"] == c.settings.recovery_console.fingerprint
    c.provider.discover.assert_called_once()
    c.queue.enqueue.assert_called_once_with(c.connection, receipt.operation_id)
    assert not c.in_transaction


# Any disabled prerequisite refuses creation before cloud discovery or enqueue.
@pytest.mark.parametrize(
    "damage", ["disabled", "notices", "network", "profile", "provider", "signer"]
)
def test_oci_creation_profile_fail_closed(registry, monkeypatch, damage):
    c = workflow_case(registry, monkeypatch)
    if damage == "disabled":
        c.settings.oci_creation.enabled = False
    elif damage == "notices":
        c.settings.oci_creation.allow_oracle_security_notices = False
    elif damage == "network":
        c.settings.recovery_console = None
    elif damage == "profile":
        c.settings.oci_creation = None
    elif damage == "provider":
        c.settings.provider_mode = "simulated"
    else:
        c.settings.oci = None
    with pytest.raises(OrganizationConflict):
        c.service.act(c.principal, c.command)
    c.provider.discover.assert_not_called()
    c.queue.enqueue.assert_not_called()


# Parent, subscribed region, naming and workspace revisions are not supplied by browser assertions.
@pytest.mark.parametrize(
    "damage", ["parent", "organization", "region", "name", "context", "reserved"]
)
def test_oci_creation_rechecks_actual_context(registry, monkeypatch, damage):
    c = workflow_case(registry, monkeypatch)
    if damage in {"parent", "organization"}:
        field = "parent_tenancy_ocid" if damage == "parent" else "organization_id"
        c.provider.discover.return_value = c.provider.discover.return_value.model_copy(
            update={field: "ocid1.tenancy.oc1..other" if damage == "parent" else "other"}
        )
    elif damage == "region":
        c.command = c.command.model_copy(update={"home_region": "us-phoenix-1"})
    elif damage == "name":
        c.command = c.command.model_copy(update={"name": "invalid name"})
    elif damage == "context":
        c.command = c.command.model_copy(
            update={"context": c.command.context.model_copy(update={"registry_revision": 99})}
        )
    else:
        c.connection.execute.return_value.scalars.return_value.all.return_value = ["syntheticpilot"]
    with pytest.raises(OrganizationConflict):
        c.service.act(c.principal, c.command)
    c.queue.enqueue.assert_not_called()


# Accepted retries need no working provider and return the exact prior admission receipt.
def test_oci_replay_precedes_discovery_and_handoff_routes_delegate(registry, monkeypatch):
    c = workflow_case(registry, monkeypatch)
    prior = Mock()
    c.service._replay.return_value = prior
    assert c.service.act(c.principal, c.command) is prior
    c.provider.discover.assert_not_called()
    assert c.service.onboarding(c.principal, c.identifier) is c.onboarding.get.return_value
    assert (
        c.service.onboarding_action(c.principal, c.identifier, Mock())
        is c.onboarding.act.return_value
    )
    with pytest.raises(OrganizationConflict):
        c.service._admit()


# Unverified billing or a baseline in another currency cannot authorize an OCI create request.
@pytest.mark.parametrize("currency", [None, "EUR"])
def test_oci_creation_requires_qualified_matching_billing_currency(registry, monkeypatch, currency):
    c = workflow_case(registry, monkeypatch)
    c.settings.oci_creation.billing_currency = currency
    with pytest.raises(OrganizationConflict):
        c.service.act(c.principal, c.command)
    c.queue.enqueue.assert_not_called()
    assert not any(
        getattr(call.args[0], "is_insert", False) for call in c.connection.execute.call_args_list
    )


# Historical publications must pass today's OCI validation before a new intent or queue write.
def test_oci_admission_rejects_unsupported_published_recipe_before_enqueue(registry, monkeypatch):
    c = workflow_case(registry, monkeypatch)
    monkeypatch.setattr(
        "otm.tenancies.workflows_oci.OciBaselineQualifier.qualify",
        Mock(side_effect=ValueError("unsupported")),
    )
    with pytest.raises(OrganizationConflict, match="BASELINE_OCI_UNSUPPORTED"):
        c.service.act(c.principal, c.command)
    c.queue.enqueue.assert_not_called()
    assert not any(
        getattr(call.args[0], "is_insert", False) for call in c.connection.execute.call_args_list
    )


# OCI previews retain existing actions but hide create when a required external control is absent.
@pytest.mark.parametrize("damage", [None, "enabled", "notices", "recovery", "currency"])
def test_oci_preview_regions_and_creation_controls(registry, monkeypatch, damage):
    c = workflow_case(registry, monkeypatch)
    original = NS(actions=("create_tenancy", "view"), model_copy=Mock(return_value=Mock()))
    parent = Mock(return_value=original)
    monkeypatch.setattr("otm.tenancies.workflows.OrganizationWorkflows.preview", parent)
    if damage == "enabled":
        c.settings.oci_creation.enabled = False
    elif damage == "notices":
        c.settings.oci_creation.allow_oracle_security_notices = False
    elif damage == "recovery":
        c.settings.recovery_console = None
    elif damage == "currency":
        c.settings.oci_creation.billing_currency = None
    assert c.service.preview(c.principal, c.person.id) is original.model_copy.return_value
    assert original.model_copy.call_args.kwargs["update"] == (
        {"actions": ("view",)} if damage else {"creation_regions": c.provider.discover().regions}
    )
    c.queue.enqueue.assert_not_called()


# A capture mailbox cannot substitute for a missing owner login during durable creation admission.
def test_oci_new_owner_requires_original_email_before_any_intent_write(registry, monkeypatch):
    c = workflow_case(registry, monkeypatch)
    contacts = c.service._email_contacts.return_value
    c.service._email_contacts.return_value = contacts.model_copy(
        update={"owner": c.settings.mail_policy().route(None)}
    )
    with pytest.raises(OrganizationConflict, match="OCI_OWNER_EMAIL_REQUIRED"):
        c.service.act(c.principal, c.command)
    c.queue.enqueue.assert_not_called()
    assert not any(
        getattr(x.args[0], "is_insert", False) for x in c.connection.execute.call_args_list
    )


# A taken/unavailable public hint leaves every operation, reservation, key and queue unallocated.
@pytest.mark.parametrize("outcome", [False, None, "timeout", "missing"])
def test_name_preflight_rejects_before_any_provider_or_database_write(
    registry, monkeypatch, outcome
):
    c = workflow_case(registry, monkeypatch)

    # The probe cannot run inside either the read snapshot or the admission write transaction.
    def probe(name):
        assert not c.in_transaction and name == c.command.name
        if outcome == "timeout":
            raise TimeoutError()
        return outcome

    c.service.name_check = None if outcome == "missing" else probe
    with pytest.raises(
        OrganizationConflict,
        match="DISTINCT_TENANCY_NAME_REQUIRED"
        if outcome is False
        else "OCI_NAME_CHECK_UNAVAILABLE",
    ):
        c.service.act(c.principal, c.command)
    c.provider.discover.assert_not_called()
    c.store._write.assert_not_called()
    c.queue.enqueue.assert_not_called()
    assert not any(
        getattr(call.args[0], "is_insert", False) or getattr(call.args[0], "is_update", False)
        for call in c.connection.execute.call_args_list
    )


# Idempotency returns the existing receipt before probing or when the identical request wins a race.
@pytest.mark.parametrize("concurrent", [False, True])
def test_name_preflight_preserves_durable_replay(registry, monkeypatch, concurrent):
    c = workflow_case(registry, monkeypatch)
    receipt = Mock()
    c.service.name_check = Mock(return_value=False)
    c.service._replay.side_effect = [None, receipt] if concurrent else [receipt]
    assert c.service.act(c.principal, c.command) is receipt
    assert c.service.name_check.call_count == int(concurrent)
    c.provider.discover.assert_not_called()
    c.store._write.assert_not_called()
    c.queue.enqueue.assert_not_called()


# A positive preflight receipt is explicit and durable; it does not assert child creation success.
def test_available_name_records_preflight_in_admission_and_receipt(registry, monkeypatch):
    c = workflow_case(registry, monkeypatch)
    receipt = c.service.act(c.principal, c.command)
    assert receipt.name_availability_checked is True
    c.service.name_check.assert_called_once_with(c.command.name)
    event = next(
        call.args[0].compile().params
        for call in c.connection.execute.call_args_list
        if getattr(call.args[0], "is_insert", False) and call.args[0].table.name == "audit_event"
    )
    assert event["data"]["intent"]["name_availability_checked"] is True
