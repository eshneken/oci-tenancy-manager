"""OCI admission rejects stale context and queues exact intent without registry writes."""

import json
from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_creation_dispatch import creation_case
from test_tenancy_workflow_units import NOW, attach, command, person, principal, registry

from otm.email_policy import EmailContacts, MailPolicy
from otm.providers.discovery_oci import DiscoverySnapshot
from otm.recovery_console import RecoveryConsoleSettings
from otm.storage.organization import OrganizationConflict
from otm.tenancies.contracts import OrganizationIntent
from otm.tenancies.directory import person_workflow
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


# Active OCI details use registered ownership, even when no provider supplies compartment choices.
def test_active_oci_detail_is_a_registry_read(registry, monkeypatch):
    c = workflow_case(registry, monkeypatch)
    child, owner_link = attach(registry, c.person, provider_mode="oci")
    monkeypatch.setattr("otm.tenancies.workflows.read_snapshot", lambda engine: engine.begin())
    monkeypatch.setattr("otm.tenancies.workflows.registry_state", Mock(return_value=registry))

    result = c.service.tenancy_detail(c.principal, child["id"])

    assert result.tenancy.id == child["id"] and result.tenancy.provider_mode == "oci"
    assert result.tenancy.status == "active" and result.tenancy.owner_person_id == c.person.id
    assert [link.id for link in result.memberships] == [owner_link["id"]]
    assert result.compartment_parents == ()
    c.provider.discover.assert_not_called()
    c.provider.compartments.assert_not_called()
    c.queue.enqueue.assert_not_called()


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
        c.service._admit(c.connection, registry, c.command, c.person, None, c.principal, NOW)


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


# Admission freezes only exact options and reserved child/person state before any cloud write.
@pytest.mark.parametrize("damage", [None, "existing", "root", "parent", "busy", "disabled", "mail"])
def test_oci_shared_admission_is_scoped(registry, monkeypatch, damage):
    c = workflow_case(registry, monkeypatch)
    owner = next(p for p in registry.people.values() if p.id != c.person.id)
    child, _ = attach(
        registry,
        owner,
        kind="shared",
        provider_mode="oci",
        parent_tenancy_ocid=c.settings.oci.tenancy_ocid,
    )
    c.service.shared_member_clients = Mock()
    monkeypatch.setattr("otm.tenancies.workflows.registry_state", Mock(return_value=registry))
    monkeypatch.setattr("otm.tenancies.workflows_oci.require_signing_admission", Mock())
    args = {"parent_compartment_ocid": child["tenancy_ocid"], "compartment_name": "test"}
    compartment = "ocid1.compartment.oc1..syntheticworkload"
    if damage in {"existing", "root"}:
        args = {
            "existing_compartment_ocid": (
                compartment if damage == "existing" else child["tenancy_ocid"]
            )
        }
    if damage == "parent":
        args["parent_compartment_ocid"] = c.settings.oci.tenancy_ocid
    if damage == "busy":
        child["operation_id"] = uuid4()
    if damage == "disabled":
        c.settings.oci_creation.allow_oracle_security_notices = False
    if damage == "mail":
        c.settings.activation_mail_policy = lambda: MailPolicy(environment="local")
    accepted = command(registry, c.person, "join_shared", tenancy_id=child["id"], **args)
    if damage not in {None, "existing"}:
        with pytest.raises(OrganizationConflict):
            c.service.act(c.principal, accepted)
        c.queue.enqueue.assert_not_called()
    else:
        receipt = c.service.act(c.principal, accepted)
        assert receipt.state == "queued" and receipt.provider_mode == "oci"
        c.queue.enqueue.assert_called_once_with(c.connection, receipt.operation_id)
    c.service.shared_member_clients.assert_not_called()


# The picker gets live choices only when requested and stops if the admin loses authorization.
@pytest.mark.parametrize("damage", [None, "revoked", "changed"])
def test_oci_shared_picker_reads_exact_current_child(registry, monkeypatch, damage):
    c = workflow_case(registry, monkeypatch)
    child, _ = attach(registry, c.person, kind="shared", provider_mode="oci")
    monkeypatch.setattr("otm.tenancies.workflows.read_snapshot", lambda engine: engine.begin())
    monkeypatch.setattr("otm.tenancies.workflows.registry_state", Mock(return_value=registry))
    rows = [child, {**child, "home_region": "us-phoenix-1"} if damage == "changed" else child]
    c.connection.execute.return_value.mappings.return_value.one.side_effect = rows
    identity = Mock()
    identity.list_compartments.return_value = NS(data=[], headers={})

    # Use the runtime's current-authority callback on every real inventory attempt.
    def clients(assignment, guard, *, domain):
        assert not domain and assignment.tenancy_ocid == child["tenancy_ocid"]
        if damage == "revoked":
            c.store._principal.side_effect = ValueError("authorization lost")
        return identity, None, guard

    c.service.shared_member_clients = clients
    if damage is not None:
        with pytest.raises(OrganizationConflict, match="COMPARTMENT_INVENTORY_UNAVAILABLE"):
            c.service.tenancy_detail(c.principal, child["id"], include_compartments=True)
        identity.list_compartments.assert_not_called()
    else:
        c.connection.execute.return_value.mappings.return_value.one.side_effect = None
        c.connection.execute.return_value.mappings.return_value.one.return_value = child
        snapshot = c.service.tenancy_detail(c.principal, child["id"], include_compartments=True)
        assert [path.ocid for path in snapshot.compartment_parents] == [child["tenancy_ocid"]]
        identity.list_compartments.assert_called_once()


# Require consent, a worker-owned enrollment and an exact existing member before reserving removal.
@pytest.mark.parametrize("issue", [None, "unconfirmed", "unowned", "adopted"])
def test_oci_removal_freezes_exact_existing_enrollment(registry, monkeypatch, issue):
    c = workflow_case(registry, monkeypatch)
    owner = next(p for p in registry.people.values() if p.id != c.person.id)
    child, owner_link = attach(
        registry,
        owner,
        kind="shared",
        provider_mode="oci",
        parent_tenancy_ocid=c.settings.oci.tenancy_ocid,
    )
    member = {
        **owner_link,
        "id": uuid4(),
        "person_id": c.person.id,
        "role": "member",
        "user_ocid": "ocid1.user.oc1..syntheticmember",
        "compartment_ocid": "ocid1.compartment.oc1..syntheticworkload",
    }
    if issue == "adopted":
        member["imported_access"] = {
            "contract_version": "import-adoption-1",
            "domain_ocid": "ocid1.domain.oc1..synthetic",
            "identity": {
                "user_ocid": member["user_ocid"],
                "scim_id": "a" * 32,
                "user_name": "member",
                "email": None,
                "administrator": False,
                "groups": [],
                "roles": [],
                "policy_hash": "a" * 64,
                "scopes": [
                    {"ocid": member["compartment_ocid"], "name": "Workload", "kind": "compartment"}
                ],
            },
            "known_user_ocids": [],
        }
    registry.links = (*registry.links, member)
    c.service.shared_member_clients = Mock()
    monkeypatch.setattr("otm.tenancies.workflows.registry_state", Mock(return_value=registry))
    monkeypatch.setattr("otm.tenancies.workflows_oci.require_signing_admission", Mock())
    enrollment = uuid4()
    source = Mock(return_value=(enrollment, None))
    if issue == "unowned":
        source.side_effect = OrganizationConflict("EXACT_PERSONAL_IDENTITY_REQUIRED")
    monkeypatch.setattr("otm.tenancies.workflows_oci.member_enrollment", source)
    request = command(
        registry,
        c.person,
        "remove_member",
        tenancy_id=child["id"],
        confirm_destructive=issue != "unconfirmed",
        confirm_shared=True,
    )
    assert "remove_member" in person_workflow(registry, c.person.id, mode="oci").actions
    if issue in {"unconfirmed", "unowned"}:
        with pytest.raises(
            OrganizationConflict, match="CONFIRMATION_REQUIRED|EXACT_PERSONAL_IDENTITY"
        ):
            c.service.act(c.principal, request)
        c.queue.enqueue.assert_not_called()
    else:
        receipt = c.service.act(c.principal, request)
        c.queue.enqueue.assert_called_once_with(c.connection, receipt.operation_id)
        intent = next(
            call.args[0].compile().params["data"]["intent"]
            for call in c.connection.execute.call_args_list
            if getattr(call.args[0], "is_insert", False)
            and call.args[0].table.name == "audit_event"
        )
        if issue == "adopted":
            assert intent["associations"][0]["imported_access"] == member["imported_access"]
            assert "oci_member_enrollment_operation" not in intent
            source.assert_not_called()
        else:
            assert intent["oci_member_enrollment_operation"] == str(enrollment)
        assert intent["associations"][0]["user_ocid"] == member["user_ocid"]
        assert intent["associations"][0]["compartment_ocid"] == member["compartment_ocid"]
    c.service.shared_member_clients.assert_not_called()


# Bind both people and the exact registered child at admission, before any OCI request.
@pytest.mark.parametrize("disposition", ["keep_member", "remove", "unconfirmed"])
def test_oci_owner_transfer_admission_reserves_exact_people(registry, monkeypatch, disposition):
    c = workflow_case(registry, monkeypatch)
    candidate = next(
        p for p in registry.people.values() if p.id != c.person.id and registry.eligible(p.id)
    )
    child, _ = attach(
        registry,
        c.person,
        kind="shared",
        provider_mode="oci",
        parent_tenancy_ocid=c.settings.oci.tenancy_ocid,
    )
    c.service.shared_member_clients = Mock()
    monkeypatch.setattr("otm.tenancies.workflows.registry_state", Mock(return_value=registry))
    monkeypatch.setattr("otm.tenancies.workflows_oci.require_signing_admission", Mock())
    monkeypatch.setattr(
        "otm.tenancies.owner_transfer_plan_oci.has_valid_accountability", Mock(return_value=True)
    )
    monkeypatch.setattr(
        "otm.tenancies.owner_transfer_plan_oci.owner_access.domain",
        Mock(return_value="ocid1.domain.oc1..syntheticdefault"),
    )
    request = command(
        registry,
        c.person,
        "transfer_owner",
        tenancy_id=child["id"],
        recipient_person_id=candidate.id,
        former_owner_disposition="keep_member" if disposition == "keep_member" else "remove",
        confirm_destructive=disposition == "remove",
        confirm_shared=True,
    )
    if disposition == "unconfirmed":
        with pytest.raises(OrganizationConflict, match="DESTRUCTIVE_CONFIRMATION_REQUIRED"):
            c.service.act(c.principal, request)
        c.queue.enqueue.assert_not_called()
    else:
        receipt = c.service.act(c.principal, request)
        assert receipt.provider_mode == "oci"
        c.queue.enqueue.assert_called_once_with(c.connection, receipt.operation_id)
        inserts = [
            call.args[0].compile().params["data"]["intent"]
            for call in c.connection.execute.call_args_list
            if getattr(call.args[0], "is_insert", False)
            and call.args[0].table.name == "audit_event"
        ]
        plan = inserts[0]["associations"][0]
        assert inserts[0]["oci_owner_transfer"] == "owner-transfer-1"
        assert plan["recipient_person_id"] == str(candidate.id)
        assert plan["former_owner_disposition"] == disposition
        assert plan["user_ocid"] == "ocid1.user.oc1..otmsimuser"
        assert plan["owner_administration_required"]
    c.service.shared_member_clients.assert_not_called()


# An authorized check returns exact attachment without creating records or enqueuing import.
def test_oci_import_connection_reads_only(registry, monkeypatch):
    from otm.tenancies.contracts import ImportConnectionRequest

    c = workflow_case(registry, monkeypatch)
    c.store.clock.return_value = NOW
    child = "ocid1.tenancy.oc1..syntheticexternal"
    organizations = c.service.import_organizations = Mock()
    organizations.list_organizations.return_value = NS(
        headers={},
        data=NS(
            items=[
                NS(
                    id=c.settings.oci_creation.organization_id,
                    compartment_id=c.settings.oci.tenancy_ocid,
                    lifecycle_state="ACTIVE",
                )
            ]
        ),
    )
    organizations.get_organization_tenancy.return_value = NS(
        data=NS(
            tenancy_id=child,
            role="CHILD",
            lifecycle_state="ACTIVE",
            time_left=None,
            name="External",
        ),
    )
    requested = ImportConnectionRequest(context=c.command.context, tenancy_ocid=child)
    result = c.service.check_import_connection(c.principal, c.person.id, requested)
    assert result.tenancy_ocid == child and result.observed_name == "External"
    organizations.list_organizations.assert_called_once()
    organizations.get_organization_tenancy.assert_called_once()
    c.store._write.assert_not_called()
    c.queue.enqueue.assert_not_called()
    assert c.store._principal.call_count == 4


# Stale or registered inputs stop before OCI, and direct standalone import submission cannot write.
@pytest.mark.parametrize(
    "reason", ["stale", "registered", "unconfigured", "submission", "unobserved"]
)
def test_oci_import_blocks_unverified_or_mutating_paths(registry, monkeypatch, reason):
    from otm.tenancies.contracts import ImportConnectionRequest

    c = workflow_case(registry, monkeypatch)
    child = "ocid1.tenancy.oc1..syntheticexternal"
    called = Mock(side_effect=ValueError("private provider failure"))
    monkeypatch.setattr("otm.tenancies.workflows_oci.observe_import_parent", called)
    context = c.command.context
    c.service.import_organizations = Mock()
    if reason == "registered":
        record, _ = attach(registry, c.person, provider_mode="oci")
        record["tenancy_ocid"] = child
    if reason == "stale":
        context = context.model_copy(update={"registry_revision": context.registry_revision + 1})
    if reason == "unconfigured":
        c.service.import_organizations = None
    request = ImportConnectionRequest(context=context, tenancy_ocid=child)
    with pytest.raises(OrganizationConflict) as caught:
        if reason == "submission":
            c.service.act(
                c.principal, command(registry, c.person, "import_tenancy", import_ocid=child)
            )
        else:
            c.service.check_import_connection(c.principal, c.person.id, request)
    if reason == "unobserved":
        assert str(caught.value) == "OCI_IMPORT_ATTACHMENT_UNVERIFIED"
        called.assert_called_once()
    else:
        called.assert_not_called()
    c.store._write.assert_not_called()
    c.queue.enqueue.assert_not_called()


# Import admission pins exact attachment and never requests a child creation or a name search.
@pytest.mark.parametrize("kind", ["individual", "shared"])
@pytest.mark.parametrize("changed", [None, "scope", "context", "pending", "baseline", "currency"])
def test_import_admission_fences_and_freezes_exact_attachment(registry, monkeypatch, kind, changed):
    from otm.providers.import_parent_oci import ImportParentObservation

    c = workflow_case(registry, monkeypatch)
    child = "ocid1.tenancy.oc1..syntheticexternal"
    parent = c.settings.oci.tenancy_ocid
    c.service.import_organizations = Mock()
    c.settings.oci.region = "us-ashburn-1"
    c.connection.scalar.return_value = None
    c.service.check_import_connection = Mock(
        return_value=ImportParentObservation(
            parent_tenancy_ocid=parent,
            organization_id=c.settings.oci_creation.organization_id,
            tenancy_ocid=child if changed != "scope" else "ocid1.tenancy.oc1..another",
            observed_name="examplechild",
            observed_at=NOW,
        )
    )
    request = command(
        registry,
        c.person,
        "import_tenancy",
        import_ocid=child,
        home_region="us-phoenix-1",
        tenancy_kind=kind,
    )
    if changed == "context":
        request = request.model_copy(
            update={
                "context": request.context.model_copy(
                    update={"registry_revision": request.context.registry_revision + 1},
                )
            }
        )
    if changed == "pending":
        c.connection.scalar.return_value = uuid4()
    if changed == "baseline":
        monkeypatch.setattr(
            "otm.tenancies.workflows_oci.OciBaselineQualifier.qualify",
            Mock(side_effect=ValueError()),
        )
    if changed == "currency":
        c.settings.oci_creation.billing_currency = "EUR"
    if changed is not None:
        with pytest.raises(OrganizationConflict):
            c.service.act(c.principal, request)
        c.queue.enqueue.assert_not_called()
    else:
        received = c.service.act(c.principal, request)
        events = [
            call.args[0]
            for call in c.connection.execute.call_args_list
            if getattr(call.args[0], "is_insert", False)
            and call.args[0].table.name == "audit_event"
        ]
        frozen = events[0].compile().params["data"]["intent"]
        assert received.state == "queued" and frozen["action"] == "import_tenancy"
        assert frozen["oci_import_child"] == dict(
            request_key=str(received.operation_id),
            parent_tenancy_ocid=parent,
            organization_id=c.settings.oci_creation.organization_id,
            tenancy_ocid=child,
            observed_name="examplechild",
            requested_home_region="us-phoenix-1",
        )
        assert frozen["import_adoption_contract"] == "import-adoption-1"
        assert "oci_owner_profile" not in frozen
        if kind == "individual":
            legacy = {
                key: value for key, value in frozen.items() if key != "import_adoption_contract"
            }
            assert (
                OrganizationIntent.model_validate_json(json.dumps(legacy)).import_adoption_contract
                is None
            )
        assert "oci_creation_request" not in frozen
        c.queue.enqueue.assert_called_once()
    c.service.name_check.assert_not_called()
    c.provider.discover.assert_not_called()


# A configured OCI import preview displays only the authenticated destination details.
def test_oci_import_preview_has_destination(registry, monkeypatch):
    c = workflow_case(registry, monkeypatch)
    result = NS(actions=("import_tenancy",), model_copy=Mock())
    monkeypatch.setattr(
        "otm.tenancies.workflows.OrganizationWorkflows.preview", Mock(return_value=result)
    )
    c.service.import_organizations = Mock()
    c.settings.oci.region = "us-ashburn-1"
    c.service.preview(c.principal, c.person.id)
    destination = result.model_copy.call_args.kwargs["update"]["import_destination"]
    assert destination.parent_tenancy_ocid == c.settings.oci.tenancy_ocid
    assert destination.region == c.settings.oci.region


# A missing invitation grant blocks the send before an audit reservation or OCI mutation.
def test_import_invitation_permission_failure_stops_before_send(registry, monkeypatch):
    import oci

    from otm.tenancies.contracts import ImportInvitationRequest

    c = workflow_case(registry, monkeypatch)
    sender = c.service.import_invitations = Mock()
    sender.list_sender_invitations.side_effect = oci.exceptions.ServiceError(
        404, "NotAuthorizedOrNotFound", {}, "synthetic"
    )
    command = ImportInvitationRequest(
        context=c.command.context,
        tenancy_ocid="ocid1.tenancy.oc1..external",
    )
    with pytest.raises(OrganizationConflict, match="OCI_IMPORT_INVITATION_ACCESS_REQUIRED"):
        c.service.import_invitation(c.principal, c.person.id, command)
    c.store._write.assert_not_called()
    sender.create_sender_invitation.assert_not_called()


# Validate target and provider configuration before using or reserving invitation authority.
@pytest.mark.parametrize(
    "failure,code",
    [
        ("unavailable", "LIFECYCLE_PROVIDER_UNAVAILABLE"),
        ("self", "OCI_IMPORT_TARGET_REQUIRED"),
        ("missing_name", "OCI_IMPORT_INVITATION_NAME_REQUIRED"),
        ("invalid_inventory", "OCI_IMPORT_INVITATION_UNVERIFIED"),
        ("service_error", "OCI_IMPORT_INVITATION_UNVERIFIED"),
        ("changed_context", "OCI_PARENT_CONTEXT_CHANGED"),
    ],
)
def test_import_invitation_before_dispatch_failures(registry, monkeypatch, failure, code):
    import oci

    from otm.tenancies.contracts import ImportInvitationRequest

    c = workflow_case(registry, monkeypatch)
    sender = c.service.import_invitations = Mock()
    child = "ocid1.tenancy.oc1..external"
    if failure == "unavailable":
        c.service.import_invitations = None
    elif failure == "self":
        child = c.settings.oci.tenancy_ocid
    elif failure == "changed_context":
        c.service.profile = Mock(side_effect=[(c.settings, c.settings.oci_creation), (None, None)])
    elif failure == "missing_name":
        sender.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[]))
    elif failure == "invalid_inventory":
        sender.list_sender_invitations.return_value = NS(headers={}, data=NS(items=[NS(id=None)]))
    else:
        sender.list_sender_invitations.side_effect = oci.exceptions.ServiceError(
            400, "InvalidParameter", {}, "synthetic"
        )
    command = ImportInvitationRequest(context=c.command.context, tenancy_ocid=child)
    with pytest.raises(OrganizationConflict, match=code):
        c.service.import_invitation(c.principal, c.person.id, command)
    c.store._write.assert_not_called()
    sender.create_sender_invitation.assert_not_called()


# A terminal row can release an earlier send only when Atlas acknowledged that exact sender ID.
@pytest.mark.parametrize("acknowledged", [False, True])
def test_import_invitation_terminal_retry_requires_exact_receipt(
    registry, monkeypatch, acknowledged
):
    from otm.operations.contracts import canonical_hash
    from otm.tenancies.contracts import ImportInvitationRequest

    c = workflow_case(registry, monkeypatch)
    c.service.import_invitations = Mock()
    command = ImportInvitationRequest(
        context=c.command.context,
        tenancy_ocid="ocid1.tenancy.oc1..external",
    )
    previous = uuid4()
    terminal_id = "synthetic-terminal-invitation"
    claim = {"request_key": str(previous)}
    receipt = {"action": "acknowledge_import_invitation"}
    queries = []

    # Inspect the receipt predicate and model the database result for terminal readback.
    def query(statement):
        queries.append(statement.compile().params)
        row = (
            {"data": claim, "data_hash": canonical_hash(claim), "at": NOW}
            if len(queries) == 1
            else {"data": receipt, "data_hash": canonical_hash(receipt)}
            if acknowledged
            else None
        )
        return Mock(mappings=Mock(return_value=Mock(one_or_none=Mock(return_value=row))))

    # Exercise the service reservation and acknowledgement hooks without making an OCI call.
    def provider(client, target, guard, reserve, acknowledge, *, tenancy_name):
        token = reserve(frozenset({terminal_id}))
        digest = canonical_hash(
            dict(
                workspace=registry.workspace,
                target=target.model_dump(mode="json"),
                key=str(previous),
                sender_id=terminal_id,
            )
        )
        assert [digest] in queries[1].values()
        if token is not None:
            assert token != previous
            acknowledge(token, "synthetic-new-sender")
        return token

    c.connection.execute.side_effect = query
    monkeypatch.setattr("otm.tenancies.workflows_oci.ensure_import_invitation", provider)
    result = c.service.import_invitation(c.principal, c.person.id, command)
    assert (result is not None) == acknowledged
    actions = [call.kwargs["action"] for call in c.store._audit.call_args_list]
    assert actions == (
        ["send_import_invitation", "acknowledge_import_invitation"] if acknowledged else []
    )
