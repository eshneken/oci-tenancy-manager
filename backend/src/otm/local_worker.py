"""Run local inspection and lifecycle simulations with native jobs and restricted roles."""

import os
from datetime import UTC, datetime
from pathlib import Path

import procrastinate
from psycopg.conninfo import make_conninfo

from otm.admin_cli import PrivateParser
from otm.configuration.drift_worker import ConfigurationCheckWorker
from otm.configuration.rollout_worker import ConfigurationUpdateWorker
from otm.maintenance import maintenance_engine, require_runtime_role
from otm.notifications.runtime import compose_notifications
from otm.notifications.worker import NotificationDeliveryWorker, register_notification_task
from otm.operations.execution import SimulatedInspectionWorker
from otm.operations.runner import (
    register_configuration_check_task,
    register_configuration_task,
    register_cost_task,
    register_inspection_task,
    register_organization_task,
)
from otm.operations.sandbox import SandboxAuthority, SandboxProvider, load_sandbox
from otm.providers.configuration_simulator import SimulatedConfigurationFacade
from otm.providers.inspection import TenancyInspection
from otm.providers.lifecycle_simulator import SimulatedLifecycleFacade
from otm.settings import load_settings
from otm.storage.administrators import SqlAdministratorStore
from otm.storage.enqueue import ORGANIZATION_TASK, InspectionEnqueuer, workspace_queue
from otm.storage.execution import SqlExecutionStore
from otm.tenancies.worker import OrganizationLifecycleWorker


# Consume the scoped native queue; once drains currently available work, not just one job.
def run_worker(*, once=False):
    settings = load_settings(Path(os.environ["OTM_APPLICATION_CONFIG"]))
    if settings.provider_mode == "oci":
        from otm.local_oci_worker import run_laptop_oci_worker

        return run_laptop_oci_worker(settings, once=once)
    member_directory = Path(os.environ["OTM_APPLICATION_CONFIG"]).parent / "member-access-inventory"
    if settings.provider_mode != "simulated":
        raise ValueError("LOCAL_OCI_SERVICE_COMPOSITION_PENDING")
    member_directory.mkdir(mode=0o700, exist_ok=True)

    # Recheck the deployed desired revision before setup, cleanup and read publication.
    def recovery_console_policy():
        return load_settings(Path(os.environ["OTM_APPLICATION_CONFIG"])).recovery_console

    if settings.local_auth is None or settings.local_server is None:
        raise ValueError("EXPLICIT_LOCAL_CONFIGURATION_REQUIRED")
    path = Path(os.environ["OTM_SANDBOX_CONFIG"])
    policy = settings.local_auth
    load_sandbox(path, policy.workspace_id)
    engine = maintenance_engine(os.environ["OTM_DATABASE_URL"], None)
    try:
        if engine.url.host not in {"127.0.0.1", "localhost"}:
            raise ValueError("LOOPBACK_DATABASE_REQUIRED")
        require_runtime_role(engine)

        # Server UTC governs grants and observation freshness, independently of browser clocks.
        def clock():
            return datetime.now(UTC)

        grants = SqlAdministratorStore(
            engine, clock, local_issuer=policy.issuer, trusted_issuers=frozenset({policy.issuer})
        )
        worker = SimulatedInspectionWorker(
            SqlExecutionStore(engine, workspace=policy.workspace_id),
            SandboxAuthority(grants, path, policy.workspace_id),
            TenancyInspection(SandboxProvider(path, policy.workspace_id, clock), clock),
            clock,
        )
        url = engine.url
        conninfo = make_conninfo(
            host="127.0.0.1",
            hostaddr="127.0.0.1",
            port=url.port,
            user=url.username,
            password=url.password,
            dbname=url.database,
            connect_timeout=5,
            sslmode="disable",
            gssencmode="disable",
            options="-c timezone=UTC -c statement_timeout=10000 -c lock_timeout=5000",
        )
        native = procrastinate.App(
            connector=procrastinate.PsycopgConnector(conninfo=conninfo, min_size=1, max_size=2)
        )
        queue = workspace_queue(policy.workspace_id)
        register_inspection_task(native, worker, queue=queue)
        notifier, transport, email_enqueuer = compose_notifications(settings, queue)

        # Reload only trusted settings at dispatch; queued contacts cannot silently change mailbox.
        def mail_policy():
            from otm.email_policy import EmailPolicyBlocked

            current = load_settings(Path(os.environ["OTM_APPLICATION_CONFIG"]))
            if (
                current.notifications != settings.notifications
                or current.local_server != settings.local_server
            ):
                raise EmailPolicyBlocked("EMAIL_TRANSPORT_CHANGED")
            return current.mail_policy()

        if notifier is not None:
            register_notification_task(
                native,
                NotificationDeliveryWorker(
                    engine,
                    policy.workspace_id,
                    clock,
                    mail_policy,
                    transport,
                    email_enqueuer,
                    application_origin=settings.local_server.public_origin,
                    presence_context_loader=lambda: load_sandbox(path, policy.workspace_id),
                    cost_context_loader=lambda: (
                        load_sandbox(path, policy.workspace_id),
                        load_settings(Path(os.environ["OTM_APPLICATION_CONFIG"])).costs,
                    ),
                ),
                queue,
            )

        # The same explicit local policy gates lifecycle simulation; no real OCI adapter
        # is composed.
        def organization_policy():
            return load_sandbox(path, policy.workspace_id)

        password_setup = None
        if settings.recovery_console is not None:
            from otm.operations.runner import register_recovery_password_task
            from otm.providers.recovery_password_simulator import SimulatedRecoveryPasswords
            from otm.storage.enqueue import (
                RECOVERY_PASSWORD_TASK,
            )
            from otm.tenancies.recovery_password_setup import RecoveryPasswordSetup
            from otm.tenancies.recovery_password_worker import RecoveryPasswordWorker

            if settings.environment != "local":
                raise ValueError("LOCAL_PASSWORD_SIMULATOR_REQUIRES_LOCAL")
            passwords = SimulatedRecoveryPasswords(
                Path(os.environ["OTM_APPLICATION_CONFIG"]).parent / "recovery-passwords",
            )
            password_queue = InspectionEnqueuer(queue=queue, task=RECOVERY_PASSWORD_TASK)
            password_setup = RecoveryPasswordSetup(password_queue)
            register_recovery_password_task(
                native,
                RecoveryPasswordWorker(
                    engine,
                    policy.workspace_id,
                    clock,
                    organization_policy,
                    passwords,
                    passwords,
                    password_queue,
                    InspectionEnqueuer(queue=queue, task=ORGANIZATION_TASK),
                    notifier=notifier,
                ),
                queue,
            )

        from otm.providers.automation_keys_simulator import SimulatedAutomationKeys

        key_inventory = SimulatedAutomationKeys(
            Path(os.environ["OTM_APPLICATION_CONFIG"]).parent / "automation-key-inventory", clock
        )
        from otm.operations.runner import register_signing_key_task
        from otm.providers.signing_key_rotation_simulator import SimulatedSigningKeys
        from otm.secrets.directory import DirectorySecrets
        from otm.storage.enqueue import SIGNING_KEY_TASK
        from otm.tenancies.signing_key_records import SigningKeySetup
        from otm.tenancies.signing_key_worker import SigningKeyWorker
        from otm.tenancies.signing_keys import signing_dispatch_allowed

        signing_path = Path(os.environ["OTM_APPLICATION_CONFIG"]).parent / "signing-key-custody"
        if any(path.is_symlink() for path in (signing_path, *signing_path.parents)):
            raise ValueError("PRIVATE_SIGNING_DIRECTORY_REQUIRED")
        signing_path.mkdir(mode=0o700, exist_ok=True)
        DirectorySecrets(signing_path)
        signing_provider = SimulatedSigningKeys(signing_path, key_inventory, clock)
        signing_queue = InspectionEnqueuer(queue=queue, task=SIGNING_KEY_TASK)
        signing_setup = SigningKeySetup(signing_queue, organization_policy)
        register_signing_key_task(
            native,
            SigningKeyWorker(
                engine,
                policy.workspace_id,
                clock,
                organization_policy,
                signing_provider,
                signing_queue,
                InspectionEnqueuer(queue=queue, task=ORGANIZATION_TASK),
                notifier=notifier,
                promote_rotation=signing_provider.promote_rotation,
                pause_candidate_auth=True,
            ),
            queue,
        )
        from otm.providers.bootstrap_keys_local import LocalBootstrapKeys

        bootstrap_path = Path(os.environ["OTM_APPLICATION_CONFIG"]).parent / "bootstrap-key-custody"
        bootstrap_path.mkdir(mode=0o700, exist_ok=True)
        bootstrap_keys = LocalBootstrapKeys(bootstrap_path)
        lifecycle_facade = SimulatedLifecycleFacade(
            organization_policy().policy,
            member_inventory=member_directory,
            recovery_console=settings.recovery_console,
            recovery_console_loader=recovery_console_policy,
            automation_keys=key_inventory,
        )
        register_organization_task(
            native,
            OrganizationLifecycleWorker(
                engine,
                policy.workspace_id,
                clock,
                organization_policy,
                lifecycle_facade,
                mail_policy_loader=mail_policy,
                notifications=notifier,
                recovery_setup=password_setup,
                signing_setup=signing_setup,
                bootstrap_keys=bootstrap_keys,
                signing_dispatch=signing_dispatch_allowed,
            ),
            queue,
        )
        register_configuration_task(
            native,
            ConfigurationUpdateWorker(
                engine,
                policy.workspace_id,
                clock,
                organization_policy,
                SimulatedConfigurationFacade(organization_policy().policy),
                signing_dispatch=signing_dispatch_allowed,
            ),
            queue,
        )
        register_configuration_check_task(
            native,
            ConfigurationCheckWorker(
                engine,
                policy.workspace_id,
                clock,
                organization_policy,
                SimulatedConfigurationFacade(organization_policy().policy),
                signing_dispatch=signing_dispatch_allowed,
            ),
            queue,
        )
        from functools import partial

        from otm.operations.runner import register_presence_task
        from otm.providers.administrator_access_simulator import simulated_administrator_inspection
        from otm.providers.automation_keys_simulator import simulated_key_inspection
        from otm.providers.presence_simulator import simulated_presence_inspection
        from otm.providers.recovery_console_simulator import simulated_console_inspection
        from otm.tenancies.presence_worker import UserPresenceWorker

        register_presence_task(
            native,
            UserPresenceWorker(
                engine,
                policy.workspace_id,
                clock,
                organization_policy,
                organization_policy().policy,
                simulated_presence_inspection,
                import_inspector=lifecycle_facade.inspect_existing_access,
                notifications=notifier,
                recovery_console_loader=recovery_console_policy,
                recovery_inspection_factory=simulated_console_inspection,
                administrator_inspection_factory=simulated_administrator_inspection,
                key_inspection_factory=partial(simulated_key_inspection, key_inventory),
                signing_dispatch=signing_dispatch_allowed,
            ),
            queue,
        )
        from otm.operations.runner import register_recovery_network_task
        from otm.providers.recovery_network_simulator import simulated_network_repair
        from otm.tenancies.recovery_network_worker import RecoveryNetworkWorker

        register_recovery_network_task(
            native,
            RecoveryNetworkWorker(
                engine,
                policy.workspace_id,
                clock,
                organization_policy,
                recovery_console_policy,
                simulated_network_repair,
                signing_dispatch=signing_dispatch_allowed,
            ),
            queue,
        )
        from otm.financial.worker import CostCollectionWorker
        from otm.providers.budget_simulator import SimulatedBudgetFacade
        from otm.storage.enqueue import COST_TASK

        # Reload only operator settings; old work cannot silently adopt changed cost policy.
        def cost_policy():
            return load_settings(Path(os.environ["OTM_APPLICATION_CONFIG"])).costs

        register_cost_task(
            native,
            CostCollectionWorker(
                engine,
                policy.workspace_id,
                clock,
                organization_policy,
                SimulatedBudgetFacade(organization_policy().policy),
                InspectionEnqueuer(queue=queue, task=COST_TASK),
                profile=settings.costs,
                profile_loader=cost_policy,
                signing_dispatch=signing_dispatch_allowed,
                notifications=notifier,
            ),
            queue,
        )
        native.run_worker(
            queues=[queue],
            concurrency=1,
            wait=not once,
            listen_notify=False,
            fetch_job_polling_interval=1,
            shutdown_graceful_timeout=10,
            delete_jobs="never",
        )
    finally:
        engine.dispose()


# Operator process control accepts no passwords/DSNs/actor claims as arguments or printed errors.
def main(argv=None):
    try:
        parser = PrivateParser(description=__doc__)
        parser.add_argument("--once", action="store_true")
        options = parser.parse_args(argv)
        print("Starting local simulated inspection worker.", flush=True)
        run_worker(once=options.once)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        print("LOCAL_WORKER_UNAVAILABLE: verify setup, private settings and Docker.")
        return 1
