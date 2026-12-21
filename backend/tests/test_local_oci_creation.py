"""Concrete laptop composition never infers simulator authority or sends an OCI mutation."""

from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_creation_dispatch import creation_case
from test_onboarding_bootstrap_oci import handoff_case
from test_vault_writer_oci import writer_case

from otm import local_oci_creation as module
from otm.oci_creation_settings import OciCreationSettings
from otm.recovery_console import RecoveryConsoleSettings
from otm.settings import load_settings

CONFIG = Path(__file__).resolve().parents[1] / "config/development-oci.application.toml"


# Use the real settings model and a real frozen intent, replacing only SDK and database boundaries.
def composition_case(monkeypatch):
    c = creation_case()
    c.clock = c.worker.clock
    settings = load_settings(CONFIG)
    c.settings = settings.model_copy(
        update={
            "oci": settings.oci.model_copy(update={"tenancy_ocid": c.intent.parent_tenancy_ocid}),
            "local_auth": settings.local_auth.model_copy(
                update={"workspace_id": c.intent.workspace_id}
            ),
            "oci_creation": OciCreationSettings(
                enabled=True,
                local_signer_user_ocid="ocid1.user.oc1..syntheticlocalapp",
                local_signer_fingerprint=":".join(["ab"] * 16),
                organization_id=c.intent.organization_id,
                policy_revision=c.intent.policy_revision,
                billing_currency=c.intent.oci_billing_currency,
                vault={
                    "compartment_ocid": "ocid1.compartment.oc1..synthetic",
                    "vault_ocid": "ocid1.vault.oc1.iad.synthetic",
                    "region": settings.oci.region,
                },
                key_ocid=writer_case().scope.key_ocid,
                allow_oracle_security_notices=True,
            ),
            "recovery_console": RecoveryConsoleSettings(allowed_cidrs=["192.0.2.0/24"]),
        }
    )
    c.intent = c.intent.model_copy(
        update={
            "recovery_console_fingerprint": c.settings.recovery_console.fingerprint,
        }
    )
    # Ordinary mail stays captured; the immutable activation route is separately selected.
    c.intent = c.intent.model_copy(
        update={
            "email_contacts": c.intent.email_contacts.model_copy(
                update={
                    "activation": c.settings.activation_mail_policy().route(
                        "operator@example.test"
                    ),
                    "owner": c.settings.mail_policy().route("owner@example.test"),
                }
            )
        }
    )
    c.loader = Mock(return_value=c.settings)
    c.identity = NS(
        client_config={"region": c.settings.oci.region},
        signer=NS(
            api_key="/".join(
                (
                    c.settings.oci.tenancy_ocid,
                    c.settings.oci_creation.local_signer_user_ocid,
                    c.settings.oci_creation.local_signer_fingerprint,
                )
            )
        ),
    )
    monkeypatch.setattr(module, "platform_identity", Mock(return_value=c.identity))
    c.discovery, c.vault = Mock(), Mock()
    monkeypatch.setattr(module, "configured_discovery", Mock(return_value=c.discovery))
    monkeypatch.setattr(module, "configured_vault_writer", Mock(return_value=c.vault))
    monkeypatch.setattr(module, "configure_write_transport", lambda client: client)
    c.org, c.work_requests = Mock(), Mock()
    monkeypatch.setattr(
        module.oci.tenant_manager_control_plane, "OrganizationClient", Mock(return_value=c.org)
    )
    monkeypatch.setattr(
        module.oci.tenant_manager_control_plane,
        "WorkRequestClient",
        Mock(return_value=c.work_requests),
    )
    c.invitations = Mock()
    c.invitation_client = Mock(return_value=c.invitations)
    monkeypatch.setattr(
        module.oci.tenant_manager_control_plane, "SenderInvitationClient", c.invitation_client
    )
    c.store, c.queue = NS(engine=c.engine), Mock()
    return c


# The concrete graph retains one authority and exact configured signer; construction never sends.
def test_laptop_creation_composes_only_explicit_oci_paths(monkeypatch):
    c = composition_case(monkeypatch)
    notifier = Mock()
    monkeypatch.setattr(module, "compose_notifications", Mock(return_value=(notifier, None, None)))
    result = module.compose_laptop_creation(c.store, c.loader, c.clock, c.queue)
    assert result.management.signing_worker.notifier is notifier
    assert result.presence_worker.notifications is notifier
    assert result.cost_worker.notifications is notifier
    worker, workflow = result.worker, result.workflows
    assert workflow.mode == "oci" and workflow.onboarding_service is worker.controller
    assert worker.pending_registry.authority is worker.authority
    assert worker.preparation.writer is c.vault
    assert worker.authority.facade.organizations is c.org
    assert worker.authority.work_requests is c.work_requests
    assert worker.authority.discovery is c.discovery
    assert workflow.import_invitations is c.invitations
    c.invitation_client.assert_called_once()
    assert c.invitation_client.call_args.args == (c.identity.client_config,)
    assert c.invitation_client.call_args.kwargs["signer"] is c.identity.signer
    c.invitations.create_sender_invitation.assert_not_called()
    assert worker.mail_policy() == c.settings.activation_mail_policy()
    worker.authority.verified_follow_up(c.connection, c.identifier)
    c.queue.enqueue.assert_called_once_with(c.connection, c.identifier, deduplicate=True)
    c.org.create_child_tenancy.assert_not_called()
    c.vault.create.assert_not_called()
    changed = c.settings.oci_creation.model_copy(update={"organization_id": "different"})
    c.loader.return_value = c.settings.model_copy(update={"oci_creation": changed})
    with pytest.raises(ValueError, match="OCI_CREATION_CONFIGURATION_CHANGED"):
        worker.mail_policy()


# An absent prerequisite never yields a partially functional lifecycle composition.
@pytest.mark.parametrize("field", ["oci_creation", "recovery_console", "billing_currency"])
def test_laptop_creation_requires_private_qualified_inputs(monkeypatch, field):
    c = composition_case(monkeypatch)
    c.loader.return_value = (
        c.settings.model_copy(update={field: None})
        if field != "billing_currency"
        else c.settings.model_copy(
            update={"oci_creation": c.settings.oci_creation.model_copy(update={field: None})}
        )
    )
    with pytest.raises(ValueError, match="OCI_CREATION_CONFIGURATION_REQUIRED"):
        module.compose_laptop_creation(c.store, c.loader, c.clock, c.queue)
    module.platform_identity.assert_not_called()


# Scope/configuration changes block before egress; disabling writes still permits receipt reads.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "disabled",
        "scope",
        "workspace",
        "organization",
        "revision",
        "currency",
        "environment",
        "policy",
        "profile",
    ],
)
def test_creation_policy_rechecks_frozen_scope_and_kill_switch(monkeypatch, damage):
    c = composition_case(monkeypatch)
    guard = module.creation_policy(c.loader, c.settings)
    if damage == "disabled":
        c.loader.return_value = c.settings.model_copy(
            update={"oci_creation": c.settings.oci_creation.model_copy(update={"enabled": False})}
        )
        guard(c.connection, c.intent, writing=False)
    elif damage == "policy":
        c.loader.return_value = c.settings.model_copy(update={"recovery_console": None})
    elif damage == "profile":
        c.loader.return_value = c.settings.model_copy(
            update={"oci": c.settings.oci.model_copy(update={"profile": "OTHER"})}
        )
    elif damage:
        field, value = {
            "scope": ("parent_tenancy_ocid", "ocid1.tenancy.oc1..other"),
            "workspace": ("workspace_id", "other"),
            "organization": ("organization_id", "other"),
            "revision": ("policy_revision", uuid4()),
            "currency": ("oci_billing_currency", "EUR"),
            "environment": ("oci_resource_environment", "production"),
        }[damage]
        c.intent = c.intent.model_copy(update={field: value})
    if damage:
        with pytest.raises(ValueError, match="OCI_CREATION_CONFIGURATION_CHANGED"):
            guard(c.connection, c.intent)
    else:
        guard(c.connection, c.intent)
    c.connection.execute.assert_not_called()


# Baseline clients preserve the exact selected child signer and home region for setup/retirement.
@pytest.mark.parametrize(
    "damage",
    [None, "scope", "signer", "parent", "missing", "inactive", "child_get", "organization"],
)
@pytest.mark.parametrize("region", ["us-chicago-1", "us-ashburn-1"])
def test_child_baseline_factory_binds_child_and_probes_fresh_inventory(monkeypatch, damage, region):
    c = handoff_case(monkeypatch)
    from otm.providers.onboarding_baseline_oci import ChildBaselineScope

    scope = ChildBaselineScope(
        parent_tenancy_ocid=c.child.parent_tenancy_ocid,
        tenancy_ocid=c.child.tenancy_ocid,
        environment="development",
        billing_currency="USD",
    )
    users = c.writer
    config = {"region": region}
    signer = NS(api_key=scope.tenancy_ocid + "/user/fingerprint")
    users.identity.base_client = NS(config=config, signer=signer)
    snapshot = c.discovery.discover()
    if damage == "scope":
        scope = scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..different"})
    elif damage == "signer":
        signer.api_key = scope.parent_tenancy_ocid + "/user/fingerprint"
    elif damage == "parent":
        snapshot = NS(**{**vars(snapshot), "parent_tenancy_ocid": "ocid1.tenancy.oc1..other"})
    elif damage == "organization":
        snapshot = NS(**{**vars(snapshot), "organization_id": "other-organization"})
    elif damage == "missing":
        snapshot = NS(**{**vars(snapshot), "tenancies": ()})
    elif damage == "inactive":
        snapshot = NS(
            **{
                **vars(snapshot),
                "tenancies": (
                    NS(**{**vars(snapshot.tenancies[0]), "lifecycle_state": "INACTIVE"}),
                ),
            }
        )
    elif damage == "child_get":
        users.identity.get_tenancy.return_value.data.id = scope.parent_tenancy_ocid
    c.discovery.discover.return_value = snapshot
    factory = Mock()
    monkeypatch.setattr(module, "ChildBaselineWriter", factory)
    for service, attr in ((module.oci.limits, "QuotasClient"), (module.oci.budget, "BudgetClient")):
        monkeypatch.setattr(service, attr, Mock())
    monkeypatch.setattr(module, "configure_write_transport", lambda client: client)
    if damage in {"scope", "signer"}:
        with pytest.raises(ValueError, match="OCI_BASELINE_SIGNER_CHANGED"):
            module.configured_child_baseline(
                users, scope, Mock(), c.discovery, c.child.organization_id
            )
        factory.assert_not_called()
        return
    module.configured_child_baseline(users, scope, Mock(), c.discovery, c.child.organization_id)
    check = factory.call_args.args[-1]
    c.discovery.discover.reset_mock()
    if damage:
        with pytest.raises(ValueError, match="OCI_BASELINE_CHILD_CHANGED"):
            check()
    else:
        check()
        check()
        assert c.discovery.discover.call_count == 2
    for factory in (module.oci.limits.QuotasClient, module.oci.budget.BudgetClient):
        assert factory.call_args.kwargs["signer"] is signer
        assert factory.call_args.args[0]["region"] == region


# The concrete setup callback preserves the exact verified handoff and current network policy.
def test_composed_setup_callback_forwards_real_phase_dependencies(monkeypatch):
    c = composition_case(monkeypatch)
    setup = Mock(return_value=None)
    monkeypatch.setattr(module, "establish_child_setup", setup)
    composed = module.compose_laptop_creation(c.store, c.loader, c.clock, c.queue)
    handoff = Mock()
    assert composed.worker.setup_runner(c.identifier, handoff) is None
    args = setup.call_args.args
    assert args[1:4] == (c.identifier, handoff, c.vault)
    assert args[0].recovery_policy() == c.settings.recovery_console
    baseline = Mock()
    factory = Mock()
    monkeypatch.setattr(module, "configured_child_baseline", factory)
    args[-1]("verified-child-clients", "exact-scope", baseline)
    factory.assert_called_once_with(
        "verified-child-clients",
        "exact-scope",
        baseline,
        c.discovery,
        handoff.child.organization_id,
    )


# Profile edits cannot accidentally substitute an administrator or unrelated API key.
@pytest.mark.parametrize("damage", ["user", "fingerprint", "missing", "origin"])
def test_creation_rejects_unapproved_local_signer(monkeypatch, damage):
    c = composition_case(monkeypatch)
    if damage == "user":
        c.identity.signer.api_key = c.identity.signer.api_key.replace(
            "syntheticlocalapp", "administrator"
        )
    elif damage == "fingerprint":
        c.identity.signer.api_key = c.identity.signer.api_key.replace("ab:", "cd:")
    elif damage == "missing":
        c.loader.return_value = c.settings.model_copy(
            update={
                "oci_creation": c.settings.oci_creation.model_copy(
                    update={"local_signer_user_ocid": None}
                )
            }
        )
    elif damage == "origin":
        c.loader.return_value = c.settings.model_copy(
            update={
                "local_server": c.settings.local_server.model_copy(
                    update={"public_origin": "https://127.0.0.1:8446"}
                )
            }
        )
    with pytest.raises((ValueError, module.OciAuthenticationUnavailable)):
        module.compose_laptop_creation(c.store, c.loader, c.clock, c.queue)
    c.org.create_child_tenancy.assert_not_called()
    c.vault.create.assert_not_called()


# A write switch changes no immutable provider/mail binding, including when startup was paused.
@pytest.mark.parametrize("original_enabled", [False, True])
def test_creation_pause_resume_preserves_readback_and_scope(monkeypatch, original_enabled):
    c = composition_case(monkeypatch)
    original = c.settings.model_copy(
        update={
            "oci_creation": c.settings.oci_creation.model_copy(update={"enabled": original_enabled})
        }
    )
    c.loader.return_value = original
    composed = module.compose_laptop_creation(c.store, c.loader, c.clock, c.queue)
    c.loader.return_value = c.settings.model_copy(
        update={
            "oci_creation": c.settings.oci_creation.model_copy(
                update={"enabled": not original_enabled}
            )
        }
    )
    assert composed.worker.mail_policy() == c.settings.activation_mail_policy()
    composed.worker.authority.policy_check(c.connection, c.intent, writing=False)
    if original_enabled:
        with pytest.raises(ValueError):
            composed.worker.authority.policy_check(c.connection, c.intent)
    else:
        composed.worker.authority.policy_check(c.connection, c.intent)


# One validated platform identity is shared by every parent/Vault factory during composition.
def test_creation_graph_never_rereads_the_profile_for_custody(monkeypatch):
    c = composition_case(monkeypatch)
    composed = module.compose_laptop_creation(
        c.store, c.loader, c.clock, c.queue, expected_settings=c.settings
    )
    module.platform_identity.assert_called_once_with(c.settings)
    assert module.configured_discovery.call_args.kwargs["identity"] is c.identity
    assert module.configured_vault_writer.call_args.kwargs["identity"] is c.identity
    assert composed.workflows.discovery_factory() is c.discovery
    c.loader.return_value = c.settings.model_copy(
        update={"branding": c.settings.branding.model_copy(update={"display_name": "Changed"})}
    )
    with pytest.raises(ValueError, match="OCI_CREATION_CONFIGURATION_CHANGED"):
        module.compose_laptop_creation(
            c.store, c.loader, c.clock, c.queue, expected_settings=c.settings
        )


# TOML has no UUID scalar; accept canonical text without relaxing other strict types.
@pytest.mark.parametrize("damage", [None, "uppercase", "integer", "invalid"])
def test_creation_policy_revision_accepts_only_canonical_toml_text(monkeypatch, damage):
    c = composition_case(monkeypatch)
    data = c.settings.oci_creation.model_dump(mode="json")
    if damage == "uppercase":
        data["policy_revision"] = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa".upper()
    elif damage == "integer":
        data["policy_revision"] = 123
    elif damage == "invalid":
        data["policy_revision"] = "not-a-uuid"
    if damage:
        with pytest.raises(ValueError):
            OciCreationSettings.model_validate(data)
    else:
        assert OciCreationSettings.model_validate(data) == c.settings.oci_creation


# Every operation-bound verified child can proceed without a private laptop allowlist.
def test_setup_uses_each_creation_receipt_without_local_binding(monkeypatch):
    c = composition_case(monkeypatch)
    controller = module.compose_laptop_creation(
        c.store, c.loader, c.clock, c.queue
    ).worker.controller
    for identifier in (c.identifier, uuid4()):
        child = NS(
            request_key=identifier,
            tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
            parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        )
        assert controller.setup_eligible({**c.row, "id": identifier}, child)
        assert not controller.setup_eligible({**c.row, "id": uuid4()}, child)
        assert not controller.setup_eligible(
            {**c.row, "id": identifier},
            NS(
                request_key=identifier,
                tenancy_ocid=c.intent.parent_tenancy_ocid,
                parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
            ),
        )
    assert not controller.setup_eligible(c.row, None)
    c.queue.enqueue.assert_not_called()
    c.org.create_child_tenancy.assert_not_called()
    c.vault.create.assert_not_called()


# Removed test-only settings fail explicitly instead of silently restoring a hidden allowlist.
@pytest.mark.parametrize("field", ["setup_operation_id", "setup_tenancy_ocid"])
def test_removed_test_binding_is_not_an_application_setting(monkeypatch, field):
    c = composition_case(monkeypatch)
    value = c.settings.oci_creation.model_dump()
    value[field] = str(uuid4())
    with pytest.raises(ValueError):
        OciCreationSettings.model_validate(value)
