"""Child-only identity-domain provisioning; private material and root-domain access are excluded."""

import hashlib
import json
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import oci
from pydantic import Field, SecretStr, model_validator

from otm.contracts import Contract, Text
from otm.email_policy import EmailRoute
from otm.providers.inspection_contracts import TenancyOcid
from otm.providers.oci_write_transport import configure_write_transport, require_write_transport
from otm.providers.read_backoff_oci import preflight_read
from otm.providers.required_user_contracts import DomainOcid, UserOcid

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
USER_EXTENSION = "urn:ietf:params:scim:schemas:oracle:idcs:extension:user:User"
CAPABILITIES = "urn:ietf:params:scim:schemas:oracle:idcs:extension:capabilities:User"
USER_ATTRIBUTES = (
    "id,ocid,tenancyOcid,domainOcid,userName,externalId,active,deleteInProgress,"
    + USER_EXTENSION
    + ","
    + CAPABILITIES
)
ALL_CAPABILITIES = (
    "canUseApiKeys",
    "canUseAuthTokens",
    "canUseConsolePassword",
    "canUseCustomerSecretKeys",
    "canUseOAuth2ClientCredentials",
    "canUseSmtpCredentials",
    "canUseDbCredentials",
    "canUseConsole",
)


# Scope comes from verified child/domain discovery, never from browser endpoint or account input.
class ChildIdentityScope(Contract):
    parent_tenancy_ocid: TenancyOcid
    tenancy_ocid: TenancyOcid
    domain_ocid: DomainOcid

    # Parent tenancy administration is never a child-onboarding fallback.
    @model_validator(mode="after")
    def child_only(self):
        if self.parent_tenancy_ocid == self.tenancy_ocid:
            raise ValueError("CHILD_IDENTITY_SCOPE_REQUIRED")
        return self


# Immutable step identity selects account purpose; owner email logins remain protected data.
class ChildUserRequest(Contract):
    workspace_id: Text
    operation_id: UUID
    purpose: Literal["automation", "recovery", "owner"]
    user_name: Text
    display_name: Text
    contact: EmailRoute = Field(repr=False)
    # None retains historical console-only owner semantics. New server-frozen email-1 owners
    # use their original email login and all capabilities, and permit Oracle Welcome on creation.
    owner_profile: Literal["email-1"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # Reserved operational names cannot be selected for an owner or another purpose.
    @model_validator(mode="after")
    def purpose_name(self):
        if self.owner_profile is not None and (
            self.purpose != "owner"
            or not self.contact.original_email
            or self.user_name != self.contact.original_email
        ):
            raise ValueError("CHILD_OWNER_PROFILE_CHANGED")
        expected = {"automation": "otm-automation", "recovery": "otm-recovery"}
        if (self.purpose in expected and self.user_name != expected[self.purpose]) or (
            self.purpose == "owner"
            and self.user_name.casefold() in {"otm-automation", "otm-recovery", "otm-bootstrap"}
        ):
            raise ValueError("CHILD_USER_PURPOSE_CHANGED")
        return self

    # Use a request-derived ownership marker for reconciliation, not mutable email/name matching.
    @property
    def marker(self):
        return (
            "otm-"
            + hashlib.sha256(
                f"{self.workspace_id}:{self.operation_id}:{self.purpose}".encode()
            ).hexdigest()
        )


# Readback retains both immutable identity namespaces and the exact owning child/domain.
class ChildUserBinding(Contract):
    scope: ChildIdentityScope
    purpose: Literal["automation", "recovery", "owner"]
    scim_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    user_ocid: UserOcid
    user_name: Text
    external_id: Text


# Input/read failures are distinct from writes whose external effect still needs reconciliation.
class ChildIdentityBlocked(RuntimeError):
    pass


# OCI metadata and the actual client endpoint must identify one active child domain.
def verify_child_domain(scope, domain, endpoint_url):
    endpoint = urlsplit(domain.url)
    if (
        domain.id != scope.domain_ocid
        or domain.compartment_id != scope.tenancy_ocid
        or domain.lifecycle_state != "ACTIVE"
        or endpoint.scheme != "https"
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.port not in (None, 443)
        or endpoint.path not in ("", "/")
        or endpoint.query
        or endpoint.fragment
        or re.fullmatch(r"idcs-[a-f0-9]{32}\.identity\.oraclecloud\.com", endpoint.hostname or "")
        is None
        or endpoint_url.rstrip("/") != domain.url.rstrip("/")
    ):
        raise ValueError("CHILD_DOMAIN_SCOPE_CHANGED")


# Caller-owned durable steps fence all mutations; never retry or adopt accounts by name.
class ChildIdentityWriter:
    # Both clients must use the verified child bootstrap/permanent signer.
    def __init__(
        self, scope, identity, client, mail_policy, *, transport_guard=require_write_transport
    ):
        self.scope = ChildIdentityScope.model_validate(scope)
        self.identity, self.client, self.mail_policy = identity, client, mail_policy
        self.transport_guard = transport_guard

    # Independently prove domain ownership and endpoint before any directory read or write.
    def verify_scope(self):
        domain = self.identity.get_domain(
            self.scope.domain_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
        ).data
        verify_child_domain(self.scope, domain, self.client.base_client.endpoint)

    # Capabilities follow purpose and never give the automation account a console password.
    def capabilities(self, purpose, *, owner_profile=None):
        return {
            name: (
                True
                if purpose == "owner" and owner_profile == "email-1"
                else name == "canUseApiKeys"
                if purpose == "automation"
                else name in {"canUseConsolePassword", "canUseConsole"}
            )
            for name in ALL_CAPABILITIES
        }

    # Independently normalize actual directory fields; a requested name is not identity evidence.
    def _binding(self, user, request):
        capabilities = user.urn_ietf_params_scim_schemas_oracle_idcs_extension_capabilities_user
        expected = self.capabilities(request.purpose, owner_profile=request.owner_profile)
        actual = oci.util.to_dict(capabilities) if capabilities is not None else {}
        field_names = {
            "canUseApiKeys": "can_use_api_keys",
            "canUseAuthTokens": "can_use_auth_tokens",
            "canUseConsolePassword": "can_use_console_password",
            "canUseCustomerSecretKeys": "can_use_customer_secret_keys",
            "canUseOAuth2ClientCredentials": "can_use_o_auth2_client_credentials",
            "canUseSmtpCredentials": "can_use_smtp_credentials",
            "canUseDbCredentials": "can_use_db_credentials",
            "canUseConsole": "can_use_console",
        }
        extension = user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
        if (
            user.tenancy_ocid != self.scope.tenancy_ocid
            or user.domain_ocid != self.scope.domain_ocid
            or user.active is not True
            or user.delete_in_progress not in (None, False)
            or user.external_id != request.marker
            or user.user_name != request.user_name
            or extension is None
            or extension.is_federated_user is not False
            or any(actual.get(field_names[name]) is not value for name, value in expected.items())
        ):
            raise ValueError("CHILD_USER_READBACK_CHANGED")
        if request.owner_profile == "email-1":
            primary = [email for email in user.emails or [] if email.primary is True]
            if (
                len(primary) != 1
                or primary[0].type != "work"
                or primary[0].value != request.contact.effective_email
            ):
                raise ValueError("CHILD_OWNER_CONTACT_CHANGED")
        return ChildUserBinding(
            scope=self.scope,
            purpose=request.purpose,
            scim_id=user.id,
            user_ocid=user.ocid,
            user_name=user.user_name,
            external_id=user.external_id,
        )

    # Markers can be edited in OCI; only a previously retained exact ID pair permits adoption.
    def find(self, request, *, binding=None):
        try:
            request = ChildUserRequest.model_validate(request)
            self.verify_scope()
            response = self.client.list_users(
                filter=f"externalId eq {json.dumps(request.marker)}",
                count=2,
                attributes=USER_ATTRIBUTES + (",emails" if request.owner_profile else ""),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            )
            data = response.data
            if (
                type(data.total_results) is not int
                or data.total_results != len(data.resources or [])
                or data.total_results > 1
            ):
                raise ValueError("CHILD_USER_INVENTORY_INCOMPLETE")
            if not data.resources:
                return None
            actual = self._binding(data.resources[0], request)
            if binding is None or ChildUserBinding.model_validate(binding) != actual:
                raise ValueError("EXACT_USER_SETTLEMENT_REQUIRED")
            return actual
        except Exception:
            raise ChildIdentityBlocked("CHILD_USER_UNVERIFIED") from None

    # Read one exact SCIM/OCI pair independently and preserve all unrelated accounts.
    def inspect(self, binding, request):
        try:
            binding = ChildUserBinding.model_validate(binding)
            request = ChildUserRequest.model_validate(request)
            if binding.scope != self.scope:
                raise ValueError("CHILD_USER_SCOPE_CHANGED")
            self.verify_scope()
            user = self.client.get_user(
                binding.scim_id,
                attributes=USER_ATTRIBUTES + (",emails" if request.owner_profile else ""),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ).data
            if self._binding(user, request) != binding:
                raise ValueError("CHILD_USER_BINDING_CHANGED")
            return binding
        except Exception:
            raise ChildIdentityBlocked("CHILD_USER_UNVERIFIED") from None

    # Revalidate delivery at egress; only the new owner profile permits Oracle welcome mail.
    def create(
        self, request, *, password=None, before_send, capture_receipt=None, attempt_key=None
    ):
        try:
            request = ChildUserRequest.model_validate(request)
            # A separately approved operator successor uses its committed UUID; ordinary creation
            # retains the original stable token. Neither path gains an SDK retry loop.
            if attempt_key is not None and not isinstance(attempt_key, UUID):
                raise ValueError("CHILD_USER_ATTEMPT_UUID_REQUIRED")
            preflight_read(self.verify_scope, before_send)
            if request.purpose == "recovery" and password is not None:
                if (
                    not isinstance(password, SecretStr)
                    or not 32 <= len(password.get_secret_value()) <= 256
                    or any(c in password.get_secret_value() for c in "\0\r\n")
                ):
                    raise ValueError("RECOVERY_PASSWORD_REQUIRED")
            elif password is not None:
                raise ValueError("UNEXPECTED_ACCOUNT_PASSWORD")
            contact = self.mail_policy().guard(request.contact)
            # SCIM requires name.familyName separately from displayName. Operational labels
            # are fixed by purpose; owner parts derive from the frozen descriptive name only.
            labels = {
                "automation": ("OTM Application", "Automation"),
                "recovery": ("OTM Recovery", "Administrator"),
            }
            if request.purpose in labels:
                given, family = labels[request.purpose]
                name = {"formatted": given + " " + family, "givenName": given, "familyName": family}
            else:
                given, separator, family = request.display_name.strip().rpartition(" ")
                name = {"formatted": request.display_name, "familyName": family}
                if separator and given:
                    name["givenName"] = given
            if any(len(name.get(field, "")) > 150 for field in ("givenName", "familyName")):
                raise ValueError("CHILD_USER_NAME_TOO_LONG")
            payload = {
                "schemas": [USER_SCHEMA, USER_EXTENSION, CAPABILITIES],
                "userName": request.user_name,
                "displayName": name["formatted"],
                "name": name,
                "externalId": request.marker,
                "active": True,
                "emails": [{"value": contact, "type": "work", "primary": True}],
                USER_EXTENSION: {
                    "isFederatedUser": False,
                    "bypassNotification": request.owner_profile != "email-1",
                },
                CAPABILITIES: self.capabilities(
                    request.purpose, owner_profile=request.owner_profile
                ),
            }
            if password is not None:
                payload["password"] = password.get_secret_value()
            self.transport_guard(self.client)
            before_send()
            payload["emails"][0]["value"] = self.mail_policy().guard(request.contact)
        except Exception:
            raise ChildIdentityBlocked("CHILD_USER_PREFLIGHT_FAILED") from None
        try:
            created = self.client.create_user(
                user=payload,
                attributes=USER_ATTRIBUTES + (",emails" if request.owner_profile else ""),
                opc_retry_token=str(
                    attempt_key
                    if attempt_key is not None
                    else uuid5(request.operation_id, request.purpose + ":create-user")
                ),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ).data
            binding = ChildUserBinding(
                scope=self.scope,
                purpose=request.purpose,
                scim_id=created.id,
                user_ocid=created.ocid,
                user_name=request.user_name,
                external_id=request.marker,
            )
            if capture_receipt is not None:
                capture_receipt(binding)
                return binding
            return self.inspect(binding, request)
        except Exception:
            raise ChildIdentityBlocked("CHILD_USER_OUTCOME_UNKNOWN") from None


# Build password-bearing clients only from an explicit child API signer, with request logging off.
def configured_child_identity_writer(scope, signer, region, mail_policy, *, client_config):
    try:
        scope = ChildIdentityScope.model_validate(scope)
        if (
            not isinstance(signer, oci.signer.Signer)
            or signer.api_key.split("/")[0] != scope.tenancy_ocid
            or re.fullmatch(r"[a-z][a-z0-9-]{1,80}", region) is None
        ):
            raise ValueError("CHILD_SIGNER_REQUIRED")
        config = {key: client_config[key] for key in ("region", "tenancy", "user", "fingerprint")}
        for key in ("key_file", "key_content"):
            if key in client_config:
                config[key] = client_config[key]
        if (
            config["region"] != region
            or "/".join(config[key] for key in ("tenancy", "user", "fingerprint")) != signer.api_key
        ):
            raise ValueError("CHILD_SIGNER_CONFIG_CHANGED")
        oci.config.validate_config(config, signer=signer)
        options = {
            "signer": signer,
            "timeout": (5, 10),
            "retry_strategy": oci.retry.NoneRetryStrategy(),
            "log_requests": False,
            "circuit_breaker_strategy": oci.circuit_breaker.NoCircuitBreakerStrategy(),
        }
        identity = configure_write_transport(oci.identity.IdentityClient(config, **options))
        domain = identity.get_domain(
            scope.domain_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
        ).data
        # Validate the service endpoint before constructing any client that can send a password.
        verify_child_domain(scope, domain, domain.url)
        client = configure_write_transport(
            oci.identity_domains.IdentityDomainsClient(
                config, service_endpoint=domain.url, **options
            )
        )
        writer = ChildIdentityWriter(scope, identity, client, mail_policy)
        writer.verify_scope()
        return writer
    except Exception:
        raise ChildIdentityBlocked("CHILD_IDENTITY_STARTUP_FAILED") from None
