"""Explicit environment-owned parent, Vault and write controls for OCI creation."""

from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from otm.contracts import Contract, Text
from otm.secrets.contracts import VaultReadScope


# Absence leaves creation unmounted; credentials continue to use the configured platform identity.
class OciCreationSettings(Contract):
    # False blocks new creation/setup/finalization writes. Existing registered credential
    # maintenance continues under its independent frozen authority; receipts remain readable.
    enabled: bool = False
    # Resource naming target: development for a local runtime, otherwise the hosted environment.
    resource_environment: Literal["development", "staging", "production"] = "development"
    # Operator-confirmed uppercase three-letter subscription currency; must match the authored
    # budget. Absence blocks new creation; the loader validates shape, not billing truth.
    billing_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    # Laptop-only immutable approved service-account OCID; absent blocks laptop creation wiring.
    # Hosted Workload Identity does not use this API-key binding.
    local_signer_user_ocid: str | None = Field(
        default=None, max_length=256, pattern=r"^ocid1\.user\.oc1\.[a-z0-9.]+$"
    )
    # Laptop-only approved API-key fingerprint; changing it requires updating private config.
    local_signer_fingerprint: str | None = Field(
        default=None, pattern=r"^(?:[a-f0-9]{2}:){15}[a-f0-9]{2}$"
    )
    # Exact verified organization identifier, 1–256 characters; inventory must match before
    # dispatch.
    organization_id: Text
    # Operator-owned UUID fencing changed parent/profile assumptions across queued work.
    policy_revision: UUID
    # Exact application Vault/compartment/region; region must match the configured OCI signer.
    vault: VaultReadScope
    # Exact software key OCID, 1–256 characters, independently qualified in that application Vault.
    key_ocid: str = Field(max_length=256, pattern=r"^ocid1\.key\.oc[0-9]+\.[a-z0-9.-]{1,220}$")
    # False blocks creation and setup using the approved Oracle account contact/notice route.
    allow_oracle_security_notices: bool = False

    # TOML has no UUID scalar; accept only canonical text without relaxing other strict fields.
    @field_validator("policy_revision", mode="before")
    @classmethod
    def canonical_revision(cls, value):
        if isinstance(value, str):
            parsed = UUID(value)
            if str(parsed) != value:
                raise ValueError("CANONICAL_OCI_POLICY_REVISION_REQUIRED")
            return parsed
        return value
