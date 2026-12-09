"""One exact recovery-password authentication, separate from Console network/MFA qualification."""

import hashlib
import hmac
import json
from datetime import timedelta
from typing import Annotated

from pydantic import Field, TypeAdapter

from otm.contracts import Contract, UtcInstant
from otm.providers.onboarding_identity_oci import ChildUserBinding
from otm.providers.read_backoff_oci import preflight_read
from otm.secrets.vault_writer_oci import SecretReference

# Public Oracle SCIM extension URI; this constant contains no password or credential.
PASSWORD_STATE = "urn:ietf:params:scim:schemas:oracle:idcs:extension:passwordState:User"  # nosec B105
AUTH_SCHEMA = "urn:ietf:params:scim:schemas:oracle:idcs:PasswordAuthenticator"
# Bound the OCI-to-worker clock difference without extending the rest of the proof window.
INSTALLATION_CLOCK_SKEW = timedelta(milliseconds=250)


# Proof retains an exact Vault reference and digest, never raw passwords or contacts.
class ChildRecoveryPasswordProof(Contract):
    subject: ChildUserBinding
    reference: SecretReference
    material_digest: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    checked_at: UtcInstant
    password_set_at: UtcInstant


# A password-change acknowledgement is not an authentication proof; readback remains separate.
class ChildRecoveryPasswordInstalled(Contract):
    subject: ChildUserBinding
    reference: SecretReference
    material_digest: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    previous_version: str = Field(min_length=1, max_length=256)
    previous_password_set_at: UtcInstant
    checked_at: UtcInstant
    revision: str | None = None
    # Captured on independent installation readback; old receipts retain their original wire bytes.
    password_set_at: UtcInstant | None = Field(default=None, exclude_if=lambda value: value is None)


# A failed password check must never expose request material or a provider error body.
class ChildRecoveryPasswordBlocked(RuntimeError):
    pass


# Send one password POST after the durable claim and final guard; Console/MFA remain separate.
def authenticate_recovery_password(
    users,
    subject,
    frozen,
    vault,
    clock,
    *,
    before_send,
    capture_receipt,
    read_guard=None,
    candidate=None,
):
    try:
        from otm.tenancies.setup_oci_inputs import ChildUserInput

        frozen = ChildUserInput.model_validate(frozen)
        subject = ChildUserBinding.model_validate(subject)
        request, reference = frozen.request, frozen.credential
        if (
            request.purpose != "recovery"
            or reference is None
            or reference.binding.credential_id != frozen.recovery_credential_id
        ):
            raise ValueError("OCI_RECOVERY_CUSTODY_REQUIRED")
        if subject.scope != users.scope or subject.purpose != "recovery":
            raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")
        options = {"read_guard": read_guard} if read_guard is not None else {}
        users.inspect(subject, request, **options)
        material = candidate if candidate is not None else vault.material(reference, **options)
        raw = material.get_secret_value()
        if (
            not 32 <= len(raw) <= 256
            or any(c in raw for c in "\0\r\n")
            or not hmac.compare_digest(
                hashlib.sha256(raw.encode()).hexdigest(), frozen.material_digest
            )
        ):
            raise ValueError("OCI_RECOVERY_MATERIAL_CHANGED")
        if read_guard is None:
            password_set_at = _read_password_state(users, subject)
        else:
            from otm.providers.read_backoff_oci import retry_refresh_read

            password_set_at = retry_refresh_read(
                lambda: _read_password_state(users, subject), read_guard
            )
        if password_set_at > clock():
            raise ValueError("OCI_RECOVERY_PASSWORD_STATE_UNVERIFIED")
        if read_guard is None:
            users.verify_scope()
        users.transport_guard(users.client)
        before_send()
        response = users.client.base_client.call_api(
            "/admin/v1/PasswordAuthenticator",
            "POST",
            query_params={"attributes": "type,mappingAttributeValue,accountRecoveryRequired"},
            header_params={"Content-Type": "application/scim+json"},
            body=json.dumps(
                {
                    "schemas": [AUTH_SCHEMA],
                    "type": "User",
                    "mappingAttribute": "id",
                    "mappingAttributeValue": subject.scim_id,
                    "password": raw,
                    "isPolicyRequired": False,
                    "includeMemberships": False,
                },
                separators=(",", ":"),
            ),
            response_type="object",
        )
        result = response.data
        if (
            response.status not in (200, 201)
            or result.get("type") != "User"
            or result.get("mappingAttributeValue") != subject.scim_id
            or result.get("accountRecoveryRequired") is not False
        ):
            raise ValueError("OCI_RECOVERY_AUTHENTICATION_UNVERIFIED")
        proof = ChildRecoveryPasswordProof(
            subject=subject,
            reference=reference,
            material_digest=frozen.material_digest,
            checked_at=clock(),
            password_set_at=password_set_at,
        )
        capture_receipt(proof)
        return proof
    except Exception:
        raise ChildRecoveryPasswordBlocked("CHILD_RECOVERY_PASSWORD_UNVERIFIED") from None


# An accepted authentication receipt can finish read-only validation after restart, without login.
def read_recovery_password_state(users, proof, request, *, read_guard=None):
    try:
        proof = ChildRecoveryPasswordProof.model_validate(proof)
        subject = proof.subject
        if subject.scope != users.scope or subject.purpose != "recovery":
            raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")
        if read_guard is None:
            users.inspect(subject, request)
            password_set_at = _read_password_state(users, subject)
        else:
            from otm.providers.read_backoff_oci import retry_refresh_read

            users.inspect(subject, request, read_guard=read_guard)
            password_set_at = retry_refresh_read(
                lambda: _read_password_state(users, subject), read_guard
            )
        if password_set_at != proof.password_set_at:
            raise ValueError("OCI_RECOVERY_PASSWORD_CHANGED")
        return proof
    except Exception:
        raise ChildRecoveryPasswordBlocked("CHILD_RECOVERY_PASSWORD_UNVERIFIED") from None


# A requested, read-only password-set timestamp detects resets after the one accepted login.
def _read_password_state(users, subject):
    state = _read_password_object(users, subject)
    return _usable_password_stamp(state)


# Interpret requested password-state fields from one independently scoped user snapshot.
def _usable_password_stamp(state):
    flags = state.get(PASSWORD_STATE, {})
    if (
        not isinstance(flags.get("lastSuccessfulSetDate"), str)
        or not flags["lastSuccessfulSetDate"]
        or flags.get("expired") is not False
        or flags.get("mustChange") is not False
    ):
        raise ValueError("OCI_RECOVERY_PASSWORD_STATE_UNVERIFIED")
    return TypeAdapter(UtcInstant).validate_python(flags.get("lastSuccessfulSetDate"))


# Install the operation-owned permanent password after user creation, clearing Oracle's initial
# must-change state through the dedicated endpoint. Readback must prove its effect; one PUT only.
def install_recovery_password(
    users,
    subject,
    frozen,
    vault,
    clock,
    *,
    before_send,
    capture_receipt,
    read_guard=None,
    candidate=None,
):
    try:
        from otm.tenancies.setup_oci_inputs import ChildUserInput

        frozen = ChildUserInput.model_validate(frozen)
        subject = ChildUserBinding.model_validate(subject)
        if (
            subject.scope != users.scope
            or subject.purpose != "recovery"
            or frozen.request.purpose != "recovery"
        ):
            raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")

        # Reuse the already read exact candidate and validate its commitment before egress.
        def password_bytes():
            raw = (
                candidate if candidate is not None else vault.material(frozen.credential)
            ).get_secret_value()
            if (
                not 32 <= len(raw) <= 256
                or any(c in raw for c in "\0\r\n")
                or not hmac.compare_digest(
                    hashlib.sha256(raw.encode()).hexdigest(), frozen.material_digest
                )
            ):
                raise ValueError("OCI_RECOVERY_MATERIAL_CHANGED")
            return raw

        # Pin the current SCIM compare token and prior password stamp for independent readback.
        def password_state():
            state = _read_password_object(users, subject)
            token = state.get("meta", {}).get("version")
            if (
                not isinstance(token, str)
                or not token
                or token.strip() == "*"
                or any(c in token for c in "\r\n")
            ):
                raise ValueError("OCI_RECOVERY_VERSION_REQUIRED")
            stamp = state.get(PASSWORD_STATE, {}).get("lastSuccessfulSetDate")
            if not isinstance(stamp, str):
                raise ValueError("OCI_RECOVERY_PASSWORD_STATE_UNVERIFIED")
            previous = TypeAdapter(UtcInstant).validate_python(stamp)
            if previous > clock():
                raise ValueError("OCI_RECOVERY_PASSWORD_STATE_UNVERIFIED")
            return token, previous

        if read_guard is None:
            # Preserve the onboarding preflight and its existing dispatch ownership.
            def inspect_password_inputs():
                users.inspect(subject, frozen.request)
                raw = password_bytes()
                token, previous = password_state()
                users.verify_scope()
                return raw, token, previous

            raw, token, previous = preflight_read(inspect_password_inputs, before_send)
        else:
            from otm.providers.read_backoff_oci import retry_refresh_read

            users.inspect(subject, frozen.request, read_guard=read_guard)
            raw = password_bytes()
            token, previous = retry_refresh_read(password_state, read_guard)
        users.transport_guard(users.client)
        before_send()
        response = users.client.base_client.call_api(
            "/admin/v1/UserPasswordChanger/" + subject.scim_id,
            "PUT",
            query_params={"attributes": "id,ocid"},
            header_params={"Content-Type": "application/scim+json", "If-Match": token},
            body=json.dumps(
                {
                    "schemas": ["urn:ietf:params:scim:schemas:oracle:idcs:UserPasswordChanger"],
                    "password": raw,
                    "bypassNotification": True,
                },
                separators=(",", ":"),
            ),
            response_type="object",
        )
        if response.status != 200 or response.data.get("id") != subject.scim_id:
            raise ValueError("OCI_RECOVERY_INSTALL_UNVERIFIED")
        receipt = ChildRecoveryPasswordInstalled(
            subject=subject,
            reference=frozen.credential,
            material_digest=frozen.material_digest,
            previous_version=token,
            previous_password_set_at=previous,
            checked_at=clock(),
        )
        capture_receipt(receipt)
        return receipt
    except Exception:
        raise ChildRecoveryPasswordBlocked("CHILD_RECOVERY_INSTALL_UNVERIFIED") from None


# A successful PUT must independently clear must-change and advance exact user/password metadata.
def read_installed_recovery_password(users, receipt, request, *, read_guard=None):
    try:
        receipt = ChildRecoveryPasswordInstalled.model_validate(receipt)

        # Only the exact pre-PUT version/timestamp pair can represent delayed visibility.
        def read_state():
            state = _read_password_object(users, receipt.subject)
            raw_stamp = state.get(PASSWORD_STATE, {}).get("lastSuccessfulSetDate")
            if (
                state.get("meta", {}).get("version") == receipt.previous_version
                and isinstance(raw_stamp, str)
                and TypeAdapter(UtcInstant).validate_python(raw_stamp)
                == receipt.previous_password_set_at
            ):
                raise ValueError("OCI_RECOVERY_INSTALL_PENDING")
            return state

        if read_guard is None:
            users.inspect(receipt.subject, request)
            state = read_state()
        else:
            from otm.providers.read_backoff_oci import retry_refresh_read

            users.inspect(receipt.subject, request, read_guard=read_guard)
            state = retry_refresh_read(read_state, read_guard)
        stamp = _usable_password_stamp(state)
        current = state.get("meta", {}).get("version")
        if (
            not isinstance(current, str)
            or not current
            or current == receipt.previous_version
            or stamp <= receipt.previous_password_set_at
            or stamp > receipt.checked_at + INSTALLATION_CLOCK_SKEW
            or receipt.revision is not None
            and current != receipt.revision
            or receipt.password_set_at is not None
            and stamp != receipt.password_set_at
        ):
            raise ValueError("OCI_RECOVERY_INSTALL_UNVERIFIED")
        return receipt.model_copy(update={"revision": current, "password_set_at": stamp})
    except Exception:
        raise ChildRecoveryPasswordBlocked("CHILD_RECOVERY_INSTALL_UNVERIFIED") from None


# Recheck an already verified installation without a login or password write. Activity may change
# the user version; CURRENT must stay fixed and the password stamp stay in the installation window.
def read_accepted_recovery_installation(users, receipt, frozen, vault):
    try:
        from otm.tenancies.setup_oci_inputs import ChildUserInput

        receipt = ChildRecoveryPasswordInstalled.model_validate(receipt)
        frozen = ChildUserInput.model_validate(frozen)
        if (
            receipt.subject.scope != users.scope
            or receipt.subject.purpose != "recovery"
            or receipt.reference != frozen.credential
            or receipt.material_digest != frozen.material_digest
            or receipt.revision is None
            or vault.reference(receipt.reference.binding, receipt.reference.secret_ocid)
            != receipt.reference
        ):
            raise ValueError("OCI_RECOVERY_INSTALL_UNVERIFIED")
        users.inspect(receipt.subject, frozen.request)
        stamp = _usable_password_stamp(_read_password_object(users, receipt.subject))
        if (
            not receipt.previous_password_set_at
            < stamp
            <= receipt.checked_at + INSTALLATION_CLOCK_SKEW
            or receipt.password_set_at is not None
            and stamp != receipt.password_set_at
        ):
            raise ValueError("OCI_RECOVERY_PASSWORD_CHANGED")
        return receipt
    except Exception:
        raise ChildRecoveryPasswordBlocked("CHILD_RECOVERY_INSTALL_UNVERIFIED") from None


# Request individual returned-on-request leaf attributes; selecting their parent omits them in OCI.
def _read_password_object(users, subject):
    if subject.scope != users.scope or subject.purpose != "recovery":
        raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")
    state = users.client.base_client.call_api(
        "/admin/v1/Users/" + subject.scim_id,
        "GET",
        query_params={
            "attributes": "id,ocid,domainOcid,tenancyOcid,active,meta,"
            + ",".join(
                PASSWORD_STATE + ":" + key
                for key in ("mustChange", "expired", "lastSuccessfulSetDate")
            )
        },
        response_type="object",
    ).data
    if (
        state.get("id") != subject.scim_id
        or state.get("ocid") != subject.user_ocid
        or state.get("domainOcid") != users.scope.domain_ocid
        or state.get("tenancyOcid") != users.scope.tenancy_ocid
        or state.get("active") is not True
    ):
        raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")
    return state
