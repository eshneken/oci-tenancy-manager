"""Explicit hosted composition seams and migration CLI; no local or simulated provider fallback."""

import os
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from threading import Event
from uuid import uuid4

import procrastinate
import uvicorn
from psycopg.conninfo import make_conninfo
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from otm.admin_cli import PrivateParser
from otm.app import create_app
from otm.auth.corporate_browser import CorporateSignIn, HostedOidcAttempts
from otm.auth.corporate_enrollment import EnrollmentTarget
from otm.auth.corporate_entitlements import CorporateEntitlements
from otm.auth.corporate_exchange import OracleCodeExchange
from otm.auth.corporate_oidc import OracleOidcBinding
from otm.auth.http import BrowserSettings
from otm.auth.local import LocalLogin
from otm.auth.private_ingress import PrivateIngress
from otm.auth.service import SessionService
from otm.contracts import Contract
from otm.database_job import DIRECTORY, workload_api_engine, workload_worker_engine
from otm.hosted_database import (
    database_ready,
    hosted_connection_options,
    hosted_engine,
    hosted_settings,
    migrate_database,
)
from otm.local_enrollment import hosted_enrollment
from otm.notifications.runtime import compose_notifications
from otm.notifications.worker import NOTIFICATION_TASK
from otm.oci_discovery_http import discovery_router, registered_children
from otm.organization.contracts import Configuration, SourcePolicy
from otm.organization.web import OrganizationWeb
from otm.platform_auth import platform_identity
from otm.providers.discovery_oci import discovery_from_identity
from otm.secrets.contracts import SecretOcid, VaultReadScope
from otm.secrets.hosted_mfa import HostedMfaReader
from otm.secrets.vault_oci import configured_vault_reader
from otm.settings import BrandingSettings, load_settings
from otm.storage.administrators import SqlAdministratorStore
from otm.storage.audit_directory import SqlAuditDirectory
from otm.storage.audit_export import SqlAuditExport
from otm.storage.corporate_sessions import SqlCorporateSessions
from otm.storage.enqueue import (
    CONFIGURATION_CHECK_TASK,
    CONFIGURATION_TASK,
    COST_TASK,
    ORGANIZATION_TASK,
    PRESENCE_TASK,
    RECOVERY_NETWORK_TASK,
    RECOVERY_PASSWORD_TASK,
    SIGNING_KEY_TASK,
    InspectionEnqueuer,
    workspace_queue,
)
from otm.storage.local_auth import SqlLocalAuth
from otm.storage.operation_directory import SqlOperationDirectory
from otm.storage.organization import SqlOrganizationStore
from otm.storage.sessions import SqlSessionRepository
from otm.tenancies.workflows import OrganizationWorkflows

FORGE_HAMMER_URL = "/branding-assets/forge-hammer.png"
HOSTED_FORGE_BRANDING = BrandingSettings(
    display_name="Alchemy Forge",
    logo_url=FORGE_HAMMER_URL,
    icon_url=FORGE_HAMMER_URL,
)

REQUIRED_OPERATION_TASKS = frozenset(
    {
        CONFIGURATION_CHECK_TASK,
        CONFIGURATION_TASK,
        COST_TASK,
        ORGANIZATION_TASK,
        PRESENCE_TASK,
        RECOVERY_NETWORK_TASK,
        RECOVERY_PASSWORD_TASK,
        SIGNING_KEY_TASK,
        NOTIFICATION_TASK,
    }
)


# UTC is server-owned; client clocks never determine session or job authority.
def utc_now():
    return datetime.now(UTC)


# Supply trusted source settings for first Apply; the UI supplies the real root and segments.
def organization_template(settings):
    source = settings.hosted.organization_source
    if source is None:
        return None
    recipient = settings.mail_policy().email_override or source.administrator_alert_email
    return Configuration(
        id=uuid4(),
        policy=SourcePolicy(
            source_id=source.source_id,
            population_id=source.population_id,
            root_email="organization-root@example.test",
            allow_metadata=True,
            authoritative=source.census_contract_confirmed,
            census_contract_confirmed=source.census_contract_confirmed,
            manual_receipt_census=source.manual_receipt_census,
            connector_receipt_census=source.connector_receipt_census,
            max_age_seconds=source.max_age_seconds,
            administrator_recipients=(recipient,),
        ),
    )


# Mount public installation metadata separately from credentials held in Vault.
class HostedLogin(Contract):
    # Approved installation workspace, Default domain OCID, client and group GUIDs.
    target: EnrollmentTarget
    # Verified provider, issuer, corporate source and public gateway origin.
    oidc: OracleOidcBinding
    # Only the API workload may retrieve this application's OAuth secret at exchange.
    client_secret_id: SecretOcid


# Compose real auth/directory/audit services using an explicit secret reader and verified API pool.
# Provider mutations stay unavailable until the OCI composition is supplied in a subsequent slice.
def create_hosted_application(
    settings,
    environment,
    engine,
    mfa_secrets,
    *,
    frontend,
    notifier=None,
    identity=None,
    corporate=None,
    settings_loader=None,
    vault=None,
    clock=utc_now,
):
    try:
        settings = hosted_settings(settings, environment)
        if settings.local_auth is None or not callable(getattr(mfa_secrets, "get", None)):
            raise ValueError("HOSTED_IDENTITY_AND_SECRET_PROVIDER_REQUIRED")
        if engine.get_execution_options().get("otm_hosted_role") != "api" or not database_ready(
            engine
        ):
            raise ValueError("HOSTED_RUNTIME_DATABASE_NOT_READY")
        if not frontend.is_dir():
            raise ValueError("HOSTED_FRONTEND_REQUIRED")
        # Existing mounted settings may omit branding. Use the release's Forge lockup when
        # present, while honoring every explicit branding block, including a text-only one.
        branding = settings.branding
        if "branding" not in settings.model_fields_set and (
            frontend / FORGE_HAMMER_URL.lstrip("/")
        ).is_file():
            branding = HOSTED_FORGE_BRANDING
        mail = settings.mail_policy()
        if settings.notifications.enabled and getattr(notifier, "policy", None) != mail:
            raise ValueError("HOSTED_NOTIFICATION_COMPOSITION_REQUIRED")
        policy = settings.local_auth
        draining = Event()
        issuers = {policy.issuer}
        authority = sign_in = None
        if corporate is not None:
            corporate = HostedLogin.model_validate(corporate)
            target = corporate.target
            if (
                corporate.target.environment != environment
                or settings.provider_mode != "oci"
                or target.workspace != policy.workspace_id
                or corporate.oidc.installation_origin != settings.hosted.public_origin
                or vault is None
                or corporate.client_secret_id == mfa_secrets.secret_ocid
            ):
                raise ValueError("HOSTED_LOGIN_SCOPE")
            issuers.add(target.issuer)
        grants = SqlAdministratorStore(
            engine, clock, local_issuer=policy.issuer, trusted_issuers=frozenset(issuers)
        )
        if corporate is not None:
            authority = CorporateEntitlements(grants, policy.issuer, target)

            # No Vault lookup before callback state and provider metadata are verified.
            def client_secret():
                secret_id = corporate.client_secret_id

                # The immutable release binding is authoritative only while serving callbacks.
                def guard():
                    if (
                        draining.is_set()
                        or corporate.client_secret_id != secret_id
                        or target != authority.target
                    ):
                        raise ValueError("HOSTED_LOGIN_CONTEXT_CHANGED")

                return vault.current(secret_id, guard=guard).value.get_secret_value()

            sign_in = CorporateSignIn(
                HostedOidcAttempts(engine, target, corporate.oidc),
                OracleCodeExchange(corporate.oidc, client_secret),
                SqlCorporateSessions(authority, settings.sessions, clock),
            )
        sessions = SessionService(
            SqlSessionRepository(engine), grants, policy.issuer, clock, corporate=authority
        )
        login = LocalLogin(settings, SqlLocalAuth(engine, settings, clock), mfa_secrets)
        store = SqlOrganizationStore(engine, sessions, clock)
        workflow = OrganizationWorkflows(
            store,
            notifications=notifier if settings.notifications.enabled else None,
            mail_policy=mail,
        )

        # Return503 during drain; DB/schema/role failures never disclose their cause.
        def readiness():
            return not draining.is_set() and database_ready(engine)

        if settings.provider_mode == "oci":
            platform = platform_identity(settings) if identity is None else identity
        operations = SqlOperationDirectory(engine)
        lifecycle = settings.oci_creation is not None
        if lifecycle:
            if corporate is None or settings_loader is None or settings_loader() != settings:
                raise ValueError("HOSTED_LIFECYCLE_BINDING_REQUIRED")
            workflow = hosted_workflows(
                store, settings, settings_loader, platform, notifier, clock
            ).workflows
            operations.finalization_review = (
                workflow.onboarding_service.finalization_review_operations
            )
        # The organization router owns baseline routes. A second router cannot override
        # the first match, so bind OCI validation here even before creation is enabled.
        from otm.providers.baseline_oci import OciBaselineQualifier

        app = create_app(
            sessions,
            BrowserSettings(public_origin=settings.hosted.public_origin),
            login,
            grants,
            frontend,
            corporate_sign_in=sign_in,
            corporate_administrators=hosted_enrollment(platform, corporate, settings, grants)
            if corporate
            else None,
            operations=operations,
            baseline_qualifier=OciBaselineQualifier() if lifecycle else None,
            baseline_publication_mode="oci" if lifecycle else "simulated",
            audit_history=SqlAuditDirectory(engine),
            audit_export=SqlAuditExport(engine, clock) if corporate is None else None,
            delivery_enabled=settings.notifications.enabled,
            environment=settings.environment,
            branding=branding,
            email_policy=mail,
            readiness=readiness,
            # A sign-in-only deployment has no worker and must not admit lifecycle work.
            organization=OrganizationWeb(
                store, clock, organization_template(settings), workflows=workflow
            )
            if corporate is None or lifecycle
            else None,
        )
        if lifecycle:
            mount_lifecycle_routes(app, workflow)
        if settings.provider_mode == "oci":
            parent = discovery_from_identity(platform, settings.oci.tenancy_ocid, clock)
            app.include_router(
                discovery_router(
                    sessions,
                    policy.workspace_id,
                    parent,
                    registry=lambda identifier: registered_children(
                        engine, policy.workspace_id, identifier
                    ),
                    compartment_reads=lifecycle,
                    fence_reads=True,
                )
            )
        if corporate is not None:
            # The hosted Service preserves FLB peers. Never trust caller-supplied forwarding hints.
            app.add_middleware(
                PrivateIngress, address=os.environ["OTM_FLB_IP"], settings=settings.hosted
            )
        else:
            app.add_middleware(
                ProxyHeadersMiddleware, trusted_hosts=list(settings.hosted.trusted_proxy_cidrs)
            )

        # Uvicorn stops admission/drains requests first; then the factory releases its own pool.
        @asynccontextmanager
        async def lifespan(application):
            try:
                yield
            finally:
                draining.set()
                engine.dispose()

        app.router.lifespan_context = lifespan
        return app
    except Exception:
        engine.dispose()
        raise RuntimeError("HOSTED_API_STARTUP_FAILED") from None


# Run one API process per pod; only the application's explicit proxy boundary may trust headers.
def serve_hosted_api(app):
    uvicorn.run(
        app,
        # Container port only; ingress/ClusterIP, network policy and OCI NSGs bound reachability.
        host="0.0.0.0",  # nosec B104
        port=8080,
        workers=1,
        proxy_headers=False,
        access_log=False,
        timeout_graceful_shutdown=90,
    )


# The real OCI host supplies a trusted registration function; no dynamic imports/plugin registry.
# Check all existing capabilities before fetching jobs so absent adapters cannot fail queued work.
def run_hosted_worker(settings, environment, engine, ca_file, register_tasks, *, once=False):
    try:
        settings = hosted_settings(settings, environment)
        if settings.local_auth is None or not callable(register_tasks):
            raise ValueError("HOSTED_WORKER_COMPOSITION_REQUIRED")
        if engine.get_execution_options().get("otm_hosted_role") != "worker" or not database_ready(
            engine
        ):
            raise ValueError("HOSTED_RUNTIME_DATABASE_NOT_READY")
        url, options = hosted_connection_options(
            engine.url.render_as_string(hide_password=False), ca_file, role="worker"
        )
        # SQLAlchemy translates credential fields in memory; no password enters argv or a log.
        conninfo = make_conninfo(
            **url.translate_connect_args(username="user", database="dbname"), **options
        )
        native = procrastinate.App(
            connector=procrastinate.PsycopgConnector(conninfo=conninfo, min_size=1, max_size=2)
        )
        queue = workspace_queue(settings.local_auth.workspace_id)
        register_tasks(native, engine, queue)
        required = REQUIRED_OPERATION_TASKS
        if any(
            name not in native.tasks
            or native.tasks[name].queue != queue
            or native.tasks[name].retry_strategy is not None
            for name in required
        ):
            raise ValueError("HOSTED_WORKER_HANDLERS_REQUIRED")
        native.run_worker(
            queues=[queue],
            concurrency=1,
            wait=not once,
            listen_notify=False,
            fetch_job_polling_interval=1,
            shutdown_graceful_timeout=settings.hosted.worker_shutdown_seconds,
            install_signal_handlers=True,
            delete_jobs="never",
        )
    except Exception:
        raise RuntimeError("HOSTED_WORKER_FAILED") from None
    finally:
        engine.dispose()


# Use the same configuration, drift and cost APIs as an OCI pilot with worker access.
def mount_lifecycle_routes(app, workflow):
    from otm.configuration.drift_http import drift_router
    from otm.configuration.rollout_http import rollout_router
    from otm.financial.http import cost_router

    app.include_router(drift_router(workflow.configuration_checks))
    app.include_router(rollout_router(workflow.configuration_rollouts, overrides_only=False))
    app.include_router(cost_router(workflow.cost_collections))


# Fail closed before obtaining credentials when a release mixes laptop and hosted settings.
def require_worker_profile(settings):
    profile = settings.oci_creation
    mail = settings.notifications
    if (
        settings.provider_mode != "oci"
        or settings.local_auth is None
        or settings.oci.region != "us-ashburn-1"
        or profile is None
        or profile.billing_currency != "USD"
        or profile.local_signer_user_ocid is not None
        or profile.local_signer_fingerprint is not None
        or not mail.enabled
        or mail.username
        or mail.password_secret_reference
        or "OTM_DATABASE_URL" in os.environ
    ):
        raise ValueError("HOSTED_WORKER_PROFILE_REQUIRED")


# Only the worker can submit mail. Both processes share the same application graph.
def hosted_workflows(store, settings, reload_settings, identity, notifier, clock):
    from otm.local_oci_creation import compose_oci_workflows

    require_worker_profile(settings)
    queue = workspace_queue(settings.local_auth.workspace_id)
    return compose_oci_workflows(
        store,
        reload_settings,
        clock,
        InspectionEnqueuer(queue=queue, task=ORGANIZATION_TASK),
        settings,
        identity,
        notifier,
    )


# Keep the mounted settings pinned during dispatch and through each Vault read retry.
def start_oci_worker(settings, environment, path):
    from otm.local_oci_worker import register_oci_tasks

    settings = hosted_settings(settings, environment)
    require_worker_profile(settings)

    # A changed release needs a fresh worker, including after a queued notification.
    def current():
        if load_settings(path) != settings:
            raise ValueError("HOSTED_WORKER_BINDING_CHANGED")
        return settings

    current()
    identity = platform_identity(settings)

    # The worker has no browser session and receives only the native deployment queue.
    def register(native, engine, queue):
        notifications = compose_notifications(
            settings,
            queue,
            compartment=os.environ["OTM_APPLICATION_VAULT_COMPARTMENT_OCID"],
            signer=identity.signer,
            guard=current,
        )
        store = SqlOrganizationStore(engine, None, utc_now)
        composed = hosted_workflows(store, settings, current, identity, notifications[0], utc_now)
        register_oci_tasks(
            native, composed, engine, settings, current, utc_now, queue, notifications
        )

    engine = workload_worker_engine(
        identity.signer, settings.hosted.database_pool_size, environment
    )
    run_hosted_worker(settings, environment, engine, str(DIRECTORY / "ca.pem"), register)


# Prepare the hosted API with only OKE identity and the explicitly selected Vault and DB scope.
def compose_oci_api(settings, environment, *, settings_loader=None):
    settings = hosted_settings(settings, environment)
    if settings.provider_mode != "oci" or settings.local_auth is None:
        raise ValueError("HOSTED_OCI_API_PROFILE_REQUIRED")
    identity = platform_identity(settings)
    scope = VaultReadScope(
        region=settings.oci.region,
        vault_ocid=os.environ["OTM_APPLICATION_VAULT_OCID"],
        compartment_ocid=os.environ["OTM_APPLICATION_VAULT_COMPARTMENT_OCID"],
    )
    vault = configured_vault_reader(settings, scope, identity=identity)
    mfa = HostedMfaReader(vault, os.environ["OTM_MFA_SECRET_OCID"])

    notifier, _, _ = compose_notifications(
        settings,
        workspace_queue(settings.local_auth.workspace_id),
        compartment=scope.compartment_ocid,
    )
    corporate = None
    if os.environ.get("OTM_HOSTED_LOGIN_FILE"):
        corporate = HostedLogin.model_validate_json(
            Path(os.environ["OTM_HOSTED_LOGIN_FILE"]).read_bytes()
        )
        if (
            corporate.target.environment != environment
            or settings.oci.region != "us-ashburn-1"
            or "OTM_DATABASE_URL" in os.environ
        ):
            raise ValueError("HOSTED_DATABASE_SOURCE_CONFLICT")
        engine = workload_api_engine(
            identity.signer, settings.hosted.database_pool_size, environment
        )
    else:
        engine = hosted_engine(
            os.environ["OTM_DATABASE_URL"],
            os.environ["OTM_DATABASE_CA_FILE"],
            role="api",
            pool_size=settings.hosted.database_pool_size,
        )
    return create_hosted_application(
        settings,
        environment,
        engine,
        mfa,
        frontend=Path(os.environ.get("OTM_FRONTEND_DIST", "/opt/otm/public")),
        notifier=notifier,
        identity=identity,
        corporate=corporate,
        settings_loader=settings_loader,
        vault=vault,
    )


# Parse an explicit hosted role and validate the trusted target before any OCI or database calls.
def main(argv=None):
    engine = None
    failure = "HOSTED_MIGRATION_FAILED"
    try:
        parser = PrivateParser(description=__doc__)
        parser.add_argument("command", choices=["migrate", "api", "worker", "org-feed"])
        parser.add_argument("--config", type=Path, required=True)
        parser.add_argument(
            "--expected-environment", choices=["staging", "production"], required=True
        )
        args = parser.parse_args(argv)
        if args.command == "api":
            failure = "HOSTED_API_STARTUP_FAILED"
        if args.command == "worker":
            failure = "HOSTED_WORKER_FAILED"
        settings = hosted_settings(load_settings(args.config), args.expected_environment)
        if args.command == "worker":
            start_oci_worker(settings, args.expected_environment, args.config)
            return 0
        if args.command == "org-feed":
            from otm.organization.listener import feed_application

            failure = "HOSTED_FEED_STARTUP_FAILED"
            # Bind only the address assigned by Kubernetes. Never fall back to a wildcard.
            address = ip_address(os.environ["OTM_FEED_POD_IP"])
            if (
                address.is_unspecified
                or address.is_loopback
                or address.is_multicast
                or (address.version == 6 and address.ipv4_mapped is not None)
            ):
                raise ValueError("HOSTED_FEED_POD_IP_REQUIRED")
            source = settings.hosted.organization_source
            if source is None or settings.local_auth is None:
                raise ValueError("HOSTED_FEED_BINDING_REQUIRED")
            binding = (settings.local_auth.workspace_id, source.source_id, source.population_id)
            engine = hosted_engine(
                os.environ["OTM_DATABASE_URL"],
                os.environ["OTM_DATABASE_CA_FILE"],
                role="org_feed",
                pool_size=settings.hosted.database_pool_size,
            )
            if not database_ready(engine):
                raise ValueError("HOSTED_RUNTIME_DATABASE_NOT_READY")
            store = SqlOrganizationStore(engine, None, utc_now)
            uvicorn.run(
                feed_application(store, binding),
                host=str(address),
                port=8443,
                ssl_certfile="/etc/otm-feed/tls.crt",
                ssl_keyfile="/etc/otm-feed/tls.key",
                # Trust only the dedicated environment client CA, even on a direct pod IP.
                ssl_ca_certs="/etc/otm-feed/client-ca.crt",
                ssl_cert_reqs=ssl.CERT_REQUIRED,
                proxy_headers=False,
                access_log=False,
                server_header=False,
            )
            return 0
        if args.command == "api":
            serve_hosted_api(
                compose_oci_api(
                    settings,
                    args.expected_environment,
                    settings_loader=lambda: load_settings(args.config),
                )
            )
            return 0
        engine = hosted_engine(
            os.environ["OTM_DATABASE_URL"], os.environ["OTM_DATABASE_CA_FILE"], role="migration"
        )
        revision = migrate_database(engine)
        print("HOSTED_MIGRATION_COMPLETE:" + revision)
        return 0
    except Exception:
        print(failure)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
