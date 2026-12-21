"""
Concrete frozen setup inputs; SDK callbacks receive these same values rather than opaque closures.
"""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field, model_validator

from otm.configuration.contracts import BaselineVersion
from otm.contracts import Contract
from otm.providers.onboarding_access_oci import ChildAdministratorTargets, canonical_public
from otm.providers.onboarding_baseline_oci import BaselineObjectBinding, ChildBaselineScope
from otm.providers.onboarding_console_oci import (
    ChildConsoleObject,
    ChildConsolePolicy,
    ConsoleKey,
)
from otm.providers.onboarding_identity_oci import ChildUserBinding, ChildUserRequest
from otm.secrets.vault_writer_oci import SecretReference


# User credentials stay out of the plan; generated passwords are resolved from Vault at egress only.
class ChildUserInput(Contract):
    kind: Literal["user"] = "user"
    request: ChildUserRequest
    # Observation-only plans pin the activation identity. Omit for historical create hashes.
    activation: ChildUserBinding | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    credential: SecretReference | None = None
    material_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # Replacement changes the user marker but keeps the original registration-owned secret.
    recovery_registration_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # Both the original and a replacement use the stable credential UUID from registration.
    @property
    def recovery_credential_id(self):
        return uuid5(
            self.recovery_registration_id or self.request.operation_id, "recovery-credential"
        )

    # The recovery password must be the exact operation-owned version; other users have no password.
    @model_validator(mode="after")
    def exact_password(self):
        if self.request.purpose == "recovery":
            if (
                self.credential is None
                or self.material_digest is None
                or self.credential.binding.purpose != "recovery-password"
                or self.credential.binding.workspace_id != self.request.workspace_id
                or self.credential.binding.credential_id != self.recovery_credential_id
                or self.recovery_registration_id == self.request.operation_id
            ):
                raise ValueError("OCI_RECOVERY_CUSTODY_REQUIRED")
        elif (
            self.credential is not None
            or self.material_digest is not None
            or self.recovery_registration_id is not None
        ):
            raise ValueError("OCI_UNEXPECTED_USER_PASSWORD")
        return self


# An assignment targets the exact already-created user and approved built-in group/role or public
# key.
class ChildAccessInput(Contract):
    kind: Literal["access"] = "access"
    request: ChildUserRequest
    subject: ChildUserBinding
    targets: ChildAdministratorTargets
    access_kind: Literal["group", "role", "key"]
    public_key: str | None = Field(default=None, max_length=4096)

    # Public upload bytes and account purposes are fixed at plan admission, never in the SDK
    # closure.
    @model_validator(mode="after")
    def exact_access(self):
        if (self.access_kind == "key") != (self.public_key is not None):
            raise ValueError("OCI_SETUP_PUBLIC_KEY_REQUIRED")
        if self.public_key is not None:
            canonical_public(self.public_key)
            if self.subject.purpose != "automation":
                raise ValueError("AUTOMATION_KEY_ONLY")
        if self.request.purpose != self.subject.purpose or self.subject.scope != self.targets.scope:
            raise ValueError("OCI_SETUP_SUBJECT_CHANGED")
        return self


# Pin the entire reviewed recipe and exact ancestor receipts for one baseline create.
class ChildBaselineInput(Contract):
    kind: Literal["baseline"] = "baseline"
    scope: ChildBaselineScope
    baseline: BaselineVersion
    logical_key: str = Field(min_length=1, max_length=256)
    parent: BaselineObjectBinding | None = None


# The private CIDRs stay in settings; the frozen plan retains their digest and exact prior objects.
class ChildConsoleInput(Contract):
    kind: Literal["console"] = "console"
    logical_key: ConsoleKey | Literal["policy"]
    # New recipes explicitly clear creator ownership; omission preserves historical receipt hashes.
    ownerless: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    recovery: ChildUserBinding
    policy_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    payload_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot: ChildConsolePolicy
    prior: tuple[ChildConsoleObject, ...] = ()


# One password gets one claimed authentication; a retained result permits read-only resume.
class ChildPasswordCheckInput(Contract):
    kind: Literal["password_check", "password_install"] = "password_check"
    user: ChildUserInput
    subject: ChildUserBinding

    # Only the already-created recovery subject can be checked with its operation-owned credential.
    @model_validator(mode="after")
    def recovery_subject(self):
        if (
            self.user.request.purpose != "recovery"
            or self.subject.purpose != "recovery"
            or self.subject.user_name != self.user.request.user_name
            or self.subject.external_id != self.user.request.marker
        ):
            raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")
        return self
