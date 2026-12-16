"""Load explicit nonsecret application settings without environment or database fallbacks."""

import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, TypeAdapter, field_validator, model_validator

from otm.contracts import Contract, HttpsOrigin, Text, UtcInstant
from otm.email_policy import Environment, MailPolicy, mailbox
from otm.financial.contracts import CostPolicy
from otm.ingress_settings import CaddyIngressSettings, ingress_hostname
from otm.oci_creation_settings import OciCreationSettings
from otm.oci_settings import OciSettings
from otm.recovery_console import RecoveryConsoleSettings, canonical_cidrs

PositiveSeconds = Annotated[int, Field(ge=1, le=2_147_483_647)]


# Keep configuration diagnostics fixed; TOML or validation errors may contain accidental secrets.
class ConfigurationError(ValueError):
    pass


# Bound housekeeping transactions and define a daily UTC schedule from this same source.
class SessionCleanupSettings(Contract):
    # UTC hour 0–23 for daily cleanup; schedule changes require updating the CronJob.
    hour_utc: Annotated[int, Field(ge=0, le=23)]
    # UTC minute 0–59 for daily cleanup; independent of running Jobs.
    minute_utc: Annotated[int, Field(ge=0, le=59)]
    # Rows per cleanup transaction, integer 1–10000; bounds lock/write work.
    batch_size: Annotated[int, Field(ge=1, le=10_000)]
    # Maximum batches per invocation, integer 1–1000; reaching it defers remaining work.
    max_batches: Annotated[int, Field(ge=1, le=1_000)]


# Pin these authentication limits into newly issued sessions instead of reviving old rows on reload.
class SessionSettings(Contract):
    # Idle seconds, integer 1–2147483647; pinned into each newly issued session.
    idle_timeout_seconds: PositiveSeconds
    # Absolute seconds, integer 1–2147483647; cannot be shorter than idle timeout.
    absolute_timeout_seconds: PositiveSeconds
    # Validated bounded cleanup policy; no live scheduler is created by parsing it.
    cleanup: SessionCleanupSettings

    # Reject a contradictory policy instead of silently truncating the configured idle limit.
    @model_validator(mode="after")
    def require_coherent_limits(self):
        if self.idle_timeout_seconds > self.absolute_timeout_seconds:
            raise ValueError("Idle timeout must not exceed absolute lifetime")
        return self


# Bound recovery-login work without embedding credentials or disabling MFA in development.
class LocalAuthSettings(Contract):
    # Exact deployment workspace, 1–256 nonblank characters; never accepted from the login form.
    workspace_id: Text
    # Stable installation-local issuer, 1–256 nonblank characters; changing it invalidates bindings.
    issuer: Text
    # Failures per window before a temporary cooldown, integer 1–20; shared through PostgreSQL.
    max_failures: Annotated[int, Field(ge=1, le=20)]
    # Failed-attempt counting window in seconds, integer 30–3600.
    failure_window_seconds: Annotated[int, Field(ge=30, le=3600)]
    # Temporary cooldown in seconds, integer 1–300; rejected cooldown attempts do not extend it.
    cooldown_seconds: Annotated[int, Field(ge=1, le=300)]
    # Maximum simultaneous expensive password checks per process, integer 1–4; excess fails closed.
    max_password_workers: Annotated[int, Field(ge=1, le=4)]


# Keep laptop serving explicitly separate from production ingress/proxy configuration.
class LocalServerSettings(Contract):
    # Canonical HTTPS origin, at most256 characters; laptop launcher additionally requires loopback.
    public_origin: HttpsOrigin
    # False by default; laptop-only operator reset and UI instructions, never a reset API.
    organization_reset_enabled: bool = False
    # One approved mailbox (maximum254 characters) for external OCI child activation on the laptop.
    # It never changes ordinary email routing; omitted disables this purpose-specific exception.
    oci_activation_email_override: Annotated[str, Field(max_length=254)] | None = Field(
        default=None, repr=False
    )

    # False by default; true enables approved manual rotation for otherwise eligible OCI children.
    # Reload the local API to apply; existing schedules and held operations retain their guards.
    oci_signing_manual_rotation_enabled: bool = False

    # Optional UUID of one existing scheduled rotation for local OCI qualification when broad
    # manual rotation is disabled. The approved operation's successor has a different UUID.
    oci_signing_qualification_operation: UUID | None = None

    # TOML stores UUIDs as strings; only their canonical representation can select a pilot.
    @field_validator("oci_signing_qualification_operation", mode="before")
    @classmethod
    def canonical_qualification_operation(cls, value):
        if isinstance(value, str):
            parsed = UUID(value)
            if str(parsed) != value:
                raise ValueError("CANONICAL_OCI_SIGNING_QUALIFICATION_OPERATION_REQUIRED")
            return parsed
        return value

    # Reuse single-mailbox validation; names, lists and header injection are never destinations.
    _activation_mailbox = field_validator("oci_activation_email_override")(mailbox)


# Define the deployment-owned CSV source before an administrator saves the first mapping.
class HostedOrganizationSource(Contract):
    # Source identifier, 1–256 nonblank characters, persisted with subsequent manual CSV imports.
    source_id: Text
    # Population identifier, 1–256 nonblank characters, scoped by the deployment operator.
    population_id: Text
    # Observation limit, 1–2147483647 seconds from receipt or historical capture. UI uses 48 hours.
    max_age_seconds: PositiveSeconds = 86400
    # True only for an approved authoritative census; qualified complete feeds may flag absences.
    census_contract_confirmed: bool = False
    # True only after qualifying manual delivery time for absence evidence at initial setup.
    manual_receipt_census: bool = False
    # True only after qualifying automatic delivery time for absence evidence at initial setup.
    connector_receipt_census: bool = False
    # Approved single production operations mailbox, up to 254 characters. Required in
    # production and omitted in staging, where the configured testing override applies.
    administrator_alert_email: str | None = None

    # Validate a single mailbox and reject address lists and header content at release validation.
    _alert_mailbox = field_validator("administrator_alert_email")(mailbox)


# Explicit hosted serving/connection budgets; this never selects an OCI provider or creates pods.
class HostedSettings(Contract):
    # Exact public HTTPS origin, up to256 characters; shared with host/origin and email-link guards.
    public_origin: HttpsOrigin
    # Trusted proxy networks:1-64 bounded non-universal CIDRs; never implicitly trust headers.
    trusted_proxy_cidrs: tuple[str, ...]
    # Per API, worker or feed pool, 1–16 connections plus up to two native worker connections.
    database_pool_size: Annotated[int, Field(ge=1, le=16)] = 2
    # Worker graceful-drain seconds:1-240, below the pod worker grace of300 seconds.
    worker_shutdown_seconds: Annotated[int, Field(ge=1, le=240)] = 120

    # Optional first-mapping source policy; absence leaves existing database policies usable.
    organization_source: HostedOrganizationSource | None = None

    # Optional HTTP-01 edge; no ingress resources are emitted when absent.
    ingress: CaddyIngressSettings | None = None

    # Use the existing strict CIDR-union validator rather than permitting trust-all proxy headers.
    @field_validator("trusted_proxy_cidrs", mode="before")
    @classmethod
    def explicit_proxy_boundary(cls, value):
        return canonical_cidrs(value)


# Public raster paths stay under a packaged same-origin directory, never remote URLs or traversal.
BrandingAsset = Annotated[
    str,
    Field(pattern=r"^/branding-assets/[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(png|webp|ico|jpg|jpeg)$"),
]


# Instance identity is public presentation only; it never changes internal OTM identifiers.
class BrandingSettings(Contract):
    # Public display name, 1–80 nonblank characters; plain text, not markup or an identifier.
    display_name: Annotated[Text, Field(max_length=80)] = "OCI Tenancy Manager"
    # Optional same-origin packaged raster logo URL; omit for a text-only instance identity.
    logo_url: BrandingAsset | None = None
    # Optional same-origin packaged raster browser icon URL; omit for no custom favicon.
    icon_url: BrandingAsset | None = None


# Serialize only the three public presentation fields, never the complete application configuration.
class BrandingView(Contract):
    display_name: Text
    logo_url: BrandingAsset | None
    icon_url: BrandingAsset | None


# Optional environment-owned redirection applies to both SMTP and OCI-triggered contact fields.
class TestingSettings(Contract):
    # Single testing mailbox, validated as an address; production forbids any testing section.
    email_override: str | None = None


# Nonsecret SMTP connection policy; passwords are resolved from separately managed secret custody.
class NotificationSettings(Contract):
    # False preserves existing offline configurations; explicit enablement stages lifecycle email.
    enabled: bool = False
    # Operator-controlled SMTP DNS name or loopback IP; never accepted from an application request.
    smtp_host: Text = "127.0.0.1"
    # TCP port1–65535; local capture uses1025 by default.
    smtp_port: Annotated[int, Field(ge=1, le=65535)] = 1025
    # Envelope/header sender, one mailbox only; it never comes from employee data.
    sender_email: str = "no-reply@otm.test"
    # Cleartext is limited to explicit local loopback capture; hosted SMTP requires verified TLS.
    tls_mode: Literal["local", "starttls", "implicit"] = "local"
    # Trusted HTTPS origin for operation links; local serving supplies its own origin.
    application_origin: HttpsOrigin | None = None
    # Optional SMTP login name; absent for unauthenticated local capture.
    username: Text | None = None
    # Nonsecret credential reference; the actual password never belongs in TOML or the outbox.
    password_secret_reference: Text | None = None

    # Local cleartext requires loopback; credentials require paired secret references.
    @model_validator(mode="after")
    def safe_transport(self):
        mailbox(self.sender_email)
        if any(char in self.smtp_host for char in " /\\@\r\n\t"):
            raise ValueError("INVALID_SMTP_HOST")
        if self.tls_mode == "local" and self.smtp_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("LOCAL_SMTP_REQUIRES_LOOPBACK")
        if (self.username is None) != (self.password_secret_reference is None):
            raise ValueError("SMTP_CREDENTIAL_REFERENCE_REQUIRED")
        return self


# Strict versioned application configuration, separate from tenancy configuration and secrets.
class ApplicationSettings(Contract):
    # Deployment identity validated again against the trusted target by both release paths.
    environment: Environment = "local"
    # Explicit testing routing; staging requires its address and production forbids this section.
    testing: TestingSettings | None = None
    # Desired recovery-only console CIDRs; absence blocks recovery readiness, not unrelated work.
    recovery_console: RecoveryConsoleSettings | None = None
    # Qualified local financial source/freshness/retry policy; real OCI qualification is separate.
    costs: CostPolicy = CostPolicy()
    # Durable lifecycle notification connection policy; disabled until an operator enables it.
    notifications: NotificationSettings = NotificationSettings()
    # Supported schema version, exactly integer1; unknown keys/versions fail closed.
    schema_version: Annotated[int, Field(ge=1, le=1)]
    # Optional public instance branding; defaults preserve generic OCI Tenancy Manager identity.
    branding: BrandingSettings = BrandingSettings()
    # Validated session policy shared by issuance and maintenance.
    sessions: SessionSettings
    # Optional explicit local recovery policy; absence does not enable any login route.
    local_auth: LocalAuthSettings | None = None
    # Optional local HTTPS serving policy; absent does not expose a frontend or start a process.
    local_server: LocalServerSettings | None = None
    # Explicit provider effects; default preserves existing simulator installations.
    provider_mode: Literal["simulated", "oci"] = "simulated"
    # Nonsecret platform identity selector; required only for OCI and never an automatic fallback.
    oci: OciSettings | None = None
    # Optional explicit parent/Vault creation controls; absence keeps all real lifecycle writes
    # held.
    oci_creation: OciCreationSettings | None = None
    # Optional hosted policy; only explicit staging/production composition can consume it.
    hosted: HostedSettings | None = None

    # Cross-field release validation precedes all API/worker construction, including disabled email.
    @model_validator(mode="after")
    def environment_email_policy(self):
        if self.environment == "production" and self.testing is not None:
            raise ValueError("PRODUCTION_TESTING_SETTINGS_FORBIDDEN")
        self.mail_policy()
        if (self.provider_mode == "oci") != (self.oci is not None):
            raise ValueError("OCI_CONFIGURATION_MODE_MISMATCH")
        if (
            self.local_server is not None
            and self.local_server.oci_activation_email_override is not None
            and (self.environment != "local" or self.provider_mode != "oci")
        ):
            raise ValueError("LAPTOP_OCI_ACTIVATION_OVERRIDE_ONLY")
        if (
            self.local_server is not None
            and self.local_server.oci_signing_qualification_operation is not None
            and (self.environment != "local" or self.provider_mode != "oci")
        ):
            raise ValueError("LAPTOP_OCI_SIGNING_QUALIFICATION_ONLY")
        if self.oci_creation is not None and (
            self.provider_mode != "oci"
            or self.oci_creation.vault.region != self.oci.region
            or self.oci_creation.resource_environment
            != ("development" if self.environment == "local" else self.environment)
        ):
            raise ValueError("OCI_CREATION_PROFILE_MISMATCH")
        if self.oci is not None:
            expected = "api_key_profile" if self.environment == "local" else "oke_workload_identity"
            if self.oci.auth_method != expected:
                raise ValueError("OCI_AUTHENTICATION_ENVIRONMENT_MISMATCH")
            if self.environment == "local" and (
                self.testing is None or self.testing.email_override is None
            ):
                raise ValueError("DEVELOPMENT_OCI_EMAIL_OVERRIDE_REQUIRED")
        if self.hosted is not None and (
            self.environment == "local"
            or self.local_server is not None
            or self.notifications.application_origin not in {None, self.hosted.public_origin}
        ):
            raise ValueError("HOSTED_SERVING_SETTINGS_MISMATCH")
        source = self.hosted.organization_source if self.hosted else None
        if source and (source.administrator_alert_email is not None) != (
            self.environment == "production"
        ):
            raise ValueError("HOSTED_ORGANIZATION_ALERT_EMAIL_ENVIRONMENT_MISMATCH")
        if self.hosted is not None and self.hosted.ingress is not None:
            ingress_hostname(self.hosted.public_origin)
            if self.recovery_console is None or any(
                ":" in cidr for cidr in self.recovery_console.allowed_cidrs
            ):
                raise ValueError("INGRESS_IPV4_ALLOWLIST_REQUIRED")
        if (
            self.notifications.enabled
            and self.local_server is None
            and self.notifications.application_origin is None
        ):
            raise ValueError("NOTIFICATION_APPLICATION_ORIGIN_REQUIRED")
        if (
            self.local_server is not None
            and self.notifications.application_origin is not None
            and self.notifications.application_origin != self.local_server.public_origin
        ):
            raise ValueError("NOTIFICATION_APPLICATION_ORIGIN_MISMATCH")
        if (
            self.environment != "local"
            and self.notifications.enabled
            and self.notifications.tls_mode == "local"
        ):
            raise ValueError("HOSTED_SMTP_REQUIRES_TLS")
        return self

    # Ordinary Atlas messages share the environment's existing redirection policy.
    def mail_policy(self):
        return MailPolicy(
            environment=self.environment,
            email_override=self.testing.email_override if self.testing else None,
        )

    # OCI activation, account contacts and mandatory Oracle notices use this explicit route.
    # Staging redirects to its test mailbox; production retains direct delivery.
    def activation_mail_policy(self):
        if (
            self.environment == "local"
            and self.provider_mode == "oci"
            and self.local_server is not None
            and self.local_server.oci_activation_email_override is not None
        ):
            return MailPolicy(
                environment="local", email_override=self.local_server.oci_activation_email_override
            )
        return self.mail_policy()


# Capture server-selected lifetime values for the eventual local/SSO session issuance boundary.
class SessionLifetime(Contract):
    # UTC issuance time plus configured absolute seconds; activity cannot extend this deadline.
    expires_at: UtcInstant
    # Idle seconds, integer 1–2147483647; pinned into each newly issued session.
    idle_timeout_seconds: PositiveSeconds


# Bound the explicit config file and reject unknown settings without private diagnostics.
def load_settings(path: Path) -> ApplicationSettings:
    try:
        with path.open("rb") as stream:
            content = stream.read(65_537)
        if len(content) > 65_536:
            raise ValueError("Configuration too large")
        return ApplicationSettings.model_validate(tomllib.loads(content.decode("utf-8")))
    except (OSError, ValueError):
        raise ConfigurationError("INVALID_APPLICATION_SETTINGS") from None


# Derive immutable row lifetime from validated settings and a trusted UTC server clock.
def session_lifetime(at: datetime, policy: SessionSettings) -> SessionLifetime:
    at = TypeAdapter(UtcInstant).validate_python(at)
    policy = SessionSettings.model_validate(policy)
    return SessionLifetime(
        expires_at=at + timedelta(seconds=policy.absolute_timeout_seconds),
        idle_timeout_seconds=policy.idle_timeout_seconds,
    )
