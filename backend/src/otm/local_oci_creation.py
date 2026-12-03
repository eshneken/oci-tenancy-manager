"""Explicit laptop OCI creation composition, with no simulator or administrator-profile fallback."""

from dataclasses import dataclass

import oci

from otm.local_oci import configured_discovery, validate_local_oci
from otm.platform_auth import OciAuthenticationUnavailable, platform_identity
from otm.providers.creation_oci import OciChildCreation
from otm.providers.name_availability_oci import OracleSignupNameAvailability
from otm.providers.oci_write_transport import configure_write_transport
from otm.providers.onboarding_baseline_oci import ChildBaselineWriter
from otm.secrets.vault_writer_oci import VaultWriteScope, configured_vault_writer
from otm.tenancies.bootstrap_oci import OciBootstrapPreparation
from otm.tenancies.creation_dispatch import OciCreationDispatch
from otm.tenancies.creation_worker_oci import OciCreationWorker
from otm.tenancies.credential_runtime_oci import OciCredentialRuntime
from otm.tenancies.onboarding_oci import OciOnboarding
from otm.tenancies.registry_oci import OciPendingRegistry
from otm.tenancies.setup_oci import OciChildSetupSteps
from otm.tenancies.setup_runner_oci import establish_child_setup
from otm.tenancies.workflows_oci import OciOrganizationWorkflows


# API and worker receive the same explicit authority graph; construction performs no mutations.
@dataclass(frozen=True)
class LaptopOciCreation:
    workflows: OciOrganizationWorkflows
    worker: OciCreationWorker
    management: OciCredentialRuntime | None = None


# Revalidate trusted controls on dispatch; disabling writes still permits receipt reads.
def creation_policy(settings_loader, original):
    # SQL callers read only local configuration; OCI discovery stays outside their transaction.
    def require(connection, intent, *, writing=True):
        current = settings_loader()
        validate_local_oci(current)
        profile = current.oci_creation
        if (
            profile is None
            or current.oci != original.oci
            or profile.model_dump(exclude={"enabled"})
            != original.oci_creation.model_dump(exclude={"enabled"})
            or current.local_auth != original.local_auth
            or intent.workspace_id != current.local_auth.workspace_id
            or intent.parent_tenancy_ocid != current.oci.tenancy_ocid
            or intent.organization_id != profile.organization_id
            or intent.policy_revision != profile.policy_revision
            or intent.oci_resource_environment != profile.resource_environment
            or intent.oci_billing_currency != profile.billing_currency
            or current.recovery_console is None
            or current.recovery_console.fingerprint != intent.recovery_console_fingerprint
            or writing
            and (not profile.enabled or not profile.allow_oracle_security_notices)
        ):
            raise ValueError("OCI_CREATION_CONFIGURATION_CHANGED")
        current.activation_mail_policy().guard(intent.email_contacts.activation)
        current.mail_policy().guard(intent.email_contacts.owner)

    return require


# Reuse the verified child setup or permanent signer and home region for all baseline services.
def configured_child_baseline(users, scope, baseline, discovery, organization_id):
    config = dict(users.identity.base_client.config)
    signer = users.identity.base_client.signer
    expected = users.scope.tenancy_ocid
    if scope.tenancy_ocid != expected or signer.api_key.split("/")[0] != expected:
        raise ValueError("OCI_BASELINE_SIGNER_CHANGED")
    options = dict(
        signer=signer,
        timeout=(5, 10),
        retry_strategy=oci.retry.NoneRetryStrategy(),
        log_requests=False,
        circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
    )

    # Establish parent/child scope once per read pass; individual reads and mutations recheck it.
    def verify_child():
        snapshot = discovery.discover()
        children = [t for t in snapshot.tenancies if t.tenancy_ocid == expected]
        if (
            snapshot.parent_tenancy_ocid != scope.parent_tenancy_ocid
            or snapshot.organization_id != organization_id
            or len(children) != 1
            or children[0].lifecycle_state != "ACTIVE"
            or users.identity.get_tenancy(
                expected, retry_strategy=oci.retry.NoneRetryStrategy()
            ).data.id
            != expected
        ):
            raise ValueError("OCI_BASELINE_CHILD_CHANGED")

    return ChildBaselineWriter(
        scope,
        baseline,
        users.identity,
        configure_write_transport(oci.limits.QuotasClient(config, **options)),
        configure_write_transport(oci.budget.BudgetClient(config, **options)),
        verify_child,
    )


# No child account or Vault secret is created until an authenticated human command is queued.
def compose_laptop_creation(store, settings_loader, clock, enqueuer, *, expected_settings=None):
    settings = settings_loader()
    if expected_settings is not None and settings != expected_settings:
        raise ValueError("OCI_CREATION_CONFIGURATION_CHANGED")
    validate_local_oci(settings)
    profile = settings.oci_creation
    if (
        profile is None
        or settings.recovery_console is None
        or profile.billing_currency is None
        or profile.local_signer_user_ocid is None
        or profile.local_signer_fingerprint is None
        or settings.local_server.public_origin != "https://127.0.0.1:8445"
    ):
        raise ValueError("OCI_CREATION_CONFIGURATION_REQUIRED")
    workspace = settings.local_auth.workspace_id
    identity = platform_identity(settings)
    expected_signer = "/".join(
        (
            settings.oci.tenancy_ocid,
            profile.local_signer_user_ocid,
            profile.local_signer_fingerprint,
        )
    )
    if identity.signer.api_key != expected_signer:
        raise OciAuthenticationUnavailable("OCI_CREATION_SIGNER_CHANGED")
    options = dict(
        signer=identity.signer,
        timeout=(5, 10),
        retry_strategy=oci.retry.NoneRetryStrategy(),
        log_requests=False,
        circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
    )
    organizations = configure_write_transport(
        oci.tenant_manager_control_plane.OrganizationClient(dict(identity.client_config), **options)
    )
    work_requests = oci.tenant_manager_control_plane.WorkRequestClient(
        dict(identity.client_config), **options
    )
    discovery = configured_discovery(settings, clock, identity=identity)

    # Reload the approved Oracle-only mailbox; normal application notifications remain disabled.
    def oracle_mail():
        current = settings_loader()
        if (
            current.oci != settings.oci
            or current.oci_creation is None
            or current.oci_creation.model_dump(exclude={"enabled"})
            != profile.model_dump(exclude={"enabled"})
        ):
            raise ValueError("OCI_CREATION_CONFIGURATION_CHANGED")
        return current.activation_mail_policy()

    scope = VaultWriteScope(**profile.vault.model_dump(), key_ocid=profile.key_ocid)
    vault = configured_vault_writer(settings, scope, identity=identity)
    authority = OciCreationDispatch(
        store.engine,
        workspace,
        clock,
        creation_policy(settings_loader, settings),
        OciChildCreation(discovery, organizations, oracle_mail),
        discovery,
        work_requests,
        verified_follow_up=lambda connection, identifier: enqueuer.enqueue(
            connection, identifier, deduplicate=True
        ),
    )
    preparation = OciBootstrapPreparation(authority, vault)
    # Each verified child needs its own fresh handoff and explicit setup approval.
    # Construction never queues work or authorizes a child from another operation.
    controller = OciOnboarding(
        store,
        authority,
        preparation,
        enqueuer,
        settings_loader,
    )

    # Reload only trusted network policy; the setup kernel checks its frozen fingerprint.
    def recovery_policy():
        return settings_loader().recovery_console

    steps = OciChildSetupSteps(
        authority, recovery_policy=recovery_policy, bootstrap_preparation=preparation
    )
    from otm.storage.enqueue import (
        RECOVERY_PASSWORD_TASK,
        SIGNING_KEY_TASK,
        InspectionEnqueuer,
        workspace_queue,
    )
    from otm.tenancies.finalization_oci import OciChildFinalization

    queue = workspace_queue(workspace)
    signing_enqueuer = InspectionEnqueuer(queue, task=SIGNING_KEY_TASK)
    management = OciCredentialRuntime(
        steps,
        vault,
        settings_loader,
        oracle_mail,
        clock,
        signing_enqueuer,
        InspectionEnqueuer(queue, task=RECOVERY_PASSWORD_TASK),
        enqueuer,
    )
    finalizer = OciChildFinalization(
        management,
        lambda users, scope, baseline: configured_child_baseline(
            users, scope, baseline, discovery, profile.organization_id
        ),
        signing_enqueuer,
    )
    steps.retirement_authorizer = finalizer.authorize_retirement
    controller.finalization_enabled = True

    # Each phase keeps its own committed receipt; successful setup does not activate the registry.
    def setup(identifier, handoff):
        return establish_child_setup(
            steps,
            identifier,
            handoff,
            vault,
            oracle_mail,
            discovery,
            lambda users, scope, baseline: configured_child_baseline(
                users, scope, baseline, discovery, handoff.child.organization_id
            ),
        )

    return LaptopOciCreation(
        OciOrganizationWorkflows(
            store,
            settings_loader,
            lambda: discovery,
            enqueuer,
            controller,
            name_check=OracleSignupNameAvailability().available,
        ),
        OciCreationWorker(
            authority,
            preparation,
            vault,
            controller,
            enqueuer,
            oracle_mail,
            setup,
            pending_registry=OciPendingRegistry(authority),
            finalizer=finalizer,
        ),
        management,
    )
