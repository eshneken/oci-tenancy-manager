"""Exact temporary-account retirement using only the verified permanent child signer."""

from typing import Literal
from uuid import uuid5

import oci
from pydantic import model_validator

from otm.contracts import Contract, Text, UtcInstant
from otm.providers.creation_contracts import ImportedChildBinding
from otm.providers.onboarding_access_oci import (
    ChildAccessWriter,
    canonical_public,
    public_fingerprint,
)
from otm.providers.onboarding_bootstrap_oci import (
    ChildBootstrapProof,
    complete_native,
    exact_directory_user,
)
from otm.providers.onboarding_identity_oci import ChildIdentityScope, ChildUserBinding
from otm.providers.read_backoff_oci import preflight_read
from otm.providers.retirement_references_oci import REFERENCE_ATTRIBUTES, check_temporary_references
from otm.secrets.vault_writer_oci import SecretReference

RetirementKey = Literal["bootstrap_key", "bootstrap_user", "activation_user", "bootstrap_secret"]
RETIREMENT_KEYS = ("bootstrap_key", "bootstrap_user", "activation_user", "bootstrap_secret")


# Only the adopted owner may coincide with activation, and both immutable IDs must match.
def retained_activation(handoff, subject):
    return (
        subject.purpose == "owner"
        and subject.adopted is True
        and subject.scope == handoff.scope
        and subject.user_ocid == handoff.activation_user_ocid
        and subject.scim_id == handoff.activation_scim_id
    )


# Imports and verified activation owners retire bootstrap custody only.
def retirement_keys(handoff, protected=()):
    if isinstance(handoff.child, ImportedChildBinding) or any(
        retained_activation(handoff, x) for x in protected
    ):
        return ("bootstrap_key", "bootstrap_user", "bootstrap_secret")
    return RETIREMENT_KEYS


# All cleanup targets come from the approved handoff and exact custody, never names or discovery.
class ChildRetirementInput(Contract):
    kind: Literal["retirement"] = "retirement"
    logical_key: RetirementKey
    handoff: ChildBootstrapProof
    protected: tuple[ChildUserBinding, ...]
    reference: SecretReference | None = None
    deletion_at: UtcInstant | None = None

    # Permanent identities cannot overlap temporary accounts; only bootstrap custody retires.
    @model_validator(mode="after")
    def protected_targets(self):
        purposes = {x.purpose for x in self.protected}
        if (
            purposes not in ({"automation", "recovery"}, {"automation", "recovery", "owner"})
            or (
                "owner" not in purposes and not isinstance(self.handoff.child, ImportedChildBinding)
            )
            or self.logical_key not in retirement_keys(self.handoff, self.protected)
            or len({x.user_ocid for x in self.protected}) != len(purposes)
            or len({x.scim_id for x in self.protected}) != len(purposes)
            or len(self.protected) != len(purposes)
            or any(
                x.scope != self.handoff.scope
                or x.user_ocid == self.handoff.bootstrap_user_ocid
                or x.scim_id == self.handoff.bootstrap_scim_id
                or (
                    bool(x.adopted)
                    or x.user_ocid == self.handoff.activation_user_ocid
                    or x.scim_id == self.handoff.activation_scim_id
                )
                and not retained_activation(self.handoff, x)
                for x in self.protected
            )
        ):
            raise ValueError("OCI_TEMPORARY_TARGET_CHANGED")
        if self.logical_key == "bootstrap_secret":
            if (
                self.reference is None
                or self.deletion_at is None
                or self.reference.binding.purpose != "bootstrap-key"
                or self.reference.binding.credential_id
                != uuid5(self.handoff.child.request_key, "bootstrap-credential")
            ):
                raise ValueError("OCI_BOOTSTRAP_CUSTODY_REQUIRED")
        elif self.reference is not None or self.deletion_at is not None:
            raise ValueError("OCI_UNEXPECTED_RETIREMENT_SECRET")
        return self


# A deletion response is a target receipt; absence or scheduled state requires independent reads.
class ChildRetirementReceipt(Contract):
    logical_key: RetirementKey
    scope: ChildIdentityScope
    resource_id: Text
    deletion_at: UtcInstant | None = None


# A failed deletion never selects another user or repeats an uncertain write.
class ChildRetirementBlocked(RuntimeError):
    pass


# This adapter never accepts the bootstrap signer as its deletion authority.
class ChildRetirementWriter:
    # The composition proves the permanent signer; Vault remains the separate parent custody writer.
    def __init__(self, users, vault, clock):
        self.users, self.vault, self.clock = users, vault, clock

    # Only immutable user IDs, the bound key fingerprint and exact Vault secret OCID may retire.
    def target(self, inputs):
        inputs = ChildRetirementInput.model_validate(inputs)
        if self.users.scope != inputs.handoff.scope:
            raise ValueError("OCI_TEMPORARY_SCOPE_CHANGED")
        automation = next(x for x in inputs.protected if x.purpose == "automation")
        signer = self.users.identity.base_client.signer
        if (
            not isinstance(signer, oci.signer.Signer)
            or self.users.client.base_client.signer is not signer
            or signer.api_key.split("/")[:2]
            != [self.users.scope.tenancy_ocid, automation.user_ocid]
        ):
            raise ValueError("OCI_PERMANENT_RETIREMENT_SIGNER_REQUIRED")
        h, key = inputs.handoff, inputs.logical_key
        if key == "bootstrap_secret":
            return inputs.reference.secret_ocid
        if key == "bootstrap_key":
            return h.bootstrap_user_ocid + "/" + public_fingerprint(h.public_key)
        return h.bootstrap_scim_id if key == "bootstrap_user" else h.activation_scim_id

    # Confirm exact temporary identity/key; unknown additional bootstrap keys require review.
    def preflight(self, inputs):
        h, key = inputs.handoff, inputs.logical_key
        self.users.verify_scope()
        if key == "bootstrap_secret":
            return
        native = h.activation_user_ocid if key == "activation_user" else h.bootstrap_user_ocid
        expected = h.activation_scim_id if key == "activation_user" else h.bootstrap_scim_id
        user = exact_directory_user(self.users, native)
        if user.id != expected:
            raise ValueError("OCI_TEMPORARY_TARGET_CHANGED")
        if key in {"bootstrap_key", "bootstrap_user", "activation_user"}:
            keys = ChildAccessWriter(self.users)._keys(native)
            if key in {"bootstrap_user", "activation_user"} and keys:
                raise ValueError("OCI_UNMANAGED_TEMPORARY_KEY")
            if key == "bootstrap_key" and (
                len(keys) != 1
                or keys[0].fingerprint != public_fingerprint(h.public_key)
                or keys[0].user_id != native
                or keys[0].lifecycle_state != "ACTIVE"
                or canonical_public(keys[0].key_value) != canonical_public(h.public_key)
            ):
                raise ValueError("OCI_TEMPORARY_KEY_CHANGED")

    # Re-read the exact user and inspect its current references immediately before deletion.
    # Qualified cascades rejected the user If-Match during membership cleanup; omit it only here.
    def verify_user_references(self, identifier, native, handoff):
        response = self.users.client.get_user(
            identifier,
            attributes=REFERENCE_ATTRIBUTES,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        user = response.data
        if (
            user.id != identifier
            or user.ocid != native
            or user.active is not True
            or (user.delete_in_progress is not None and user.delete_in_progress is not False)
            or user.domain_ocid != self.users.scope.domain_ocid
            or user.tenancy_ocid != self.users.scope.tenancy_ocid
        ):
            raise ValueError("OCI_TEMPORARY_TARGET_CHANGED")
        check_temporary_references(self.users, handoff, user)

    # Positive inventories must exclude the exact account; ambiguous 404s cannot prove absence.
    def account_inventory_absent(self, frozen, native, scim):
        automation = next(x for x in frozen.protected if x.purpose == "automation")
        anchor = self.users.client.get_user(
            automation.scim_id,
            attributes="id,ocid,domainOcid,tenancyOcid,active",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        if (
            anchor.id != automation.scim_id
            or anchor.ocid != automation.user_ocid
            or anchor.active is not True
            or anchor.domain_ocid != self.users.scope.domain_ocid
            or anchor.tenancy_ocid != self.users.scope.tenancy_ocid
        ):
            raise ValueError("OCI_TEMPORARY_READ_AUTHORITY_UNKNOWN")
        native_users = complete_native(
            self.users.identity.list_users, self.users.scope.tenancy_ocid, limit=100
        )
        if (
            not native_users
            or len({u.id for u in native_users}) != len(native_users)
            or any(u.compartment_id != self.users.scope.tenancy_ocid for u in native_users)
            or sum(
                u.id == automation.user_ocid and u.lifecycle_state == "ACTIVE" for u in native_users
            )
            != 1
        ):
            raise ValueError("OCI_TEMPORARY_ABSENCE_UNVERIFIED")
        if any(u.id == native for u in native_users):
            raise ValueError("OCI_TEMPORARY_USER_ABSENCE_PENDING")
        data = self.users.client.list_users(
            filter='id eq "' + scim + '"',
            count=2,
            attributes="id,ocid,domainOcid,tenancyOcid",
            retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data
        if (
            type(data.total_results) is int
            and data.total_results == 1
            and len(data.resources or []) == 1
        ):
            value = data.resources[0]
            if (
                value.id == scim
                and value.ocid == native
                and value.domain_ocid == self.users.scope.domain_ocid
                and value.tenancy_ocid == self.users.scope.tenancy_ocid
            ):
                raise ValueError("OCI_TEMPORARY_USER_ABSENCE_PENDING")
        if type(data.total_results) is not int or data.total_results != 0 or data.resources:
            raise ValueError("OCI_TEMPORARY_ABSENCE_UNVERIFIED")

    # The durable authority callback is last; capture acknowledgement before any absence readback.
    def retire(self, frozen, *, consent, before_send, capture_receipt):
        try:
            frozen = ChildRetirementInput.model_validate(frozen)
            target = self.target(frozen)
            if consent is not True:
                raise ValueError("OCI_TEMPORARY_RETIREMENT_NOT_APPROVED")

            # Inventory retries cannot mark a destructive request as sent or extend READY authority.
            def inspect_retirement_targets():
                self.preflight(frozen)
                if frozen.logical_key in {"bootstrap_user", "activation_user"}:
                    native = (
                        frozen.handoff.bootstrap_user_ocid
                        if frozen.logical_key == "bootstrap_user"
                        else frozen.handoff.activation_user_ocid
                    )
                    self.verify_user_references(target, native, frozen.handoff)

            preflight_read(inspect_retirement_targets, before_send)
            receipt = ChildRetirementReceipt(
                logical_key=frozen.logical_key,
                scope=self.users.scope,
                resource_id=target,
                deletion_at=frozen.deletion_at,
            )
            client = (
                self.users.identity if frozen.logical_key == "bootstrap_key" else self.users.client
            )
            if frozen.logical_key != "bootstrap_secret":
                self.users.transport_guard(client)
                before_send()
        except Exception:
            raise ChildRetirementBlocked("OCI_TEMPORARY_RETIREMENT_NOT_SENT") from None
        try:
            if frozen.logical_key == "bootstrap_secret":
                self.vault.retire_bootstrap(
                    frozen.reference,
                    frozen.deletion_at,
                    self.clock,
                    confirmed=consent,
                    before_send=before_send,
                    capture_receipt=lambda: capture_receipt(receipt),
                )
                return receipt
            if frozen.logical_key == "bootstrap_key":
                self.users.identity.delete_api_key(
                    frozen.handoff.bootstrap_user_ocid,
                    public_fingerprint(frozen.handoff.public_key),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            else:
                # Qualified live requests succeeded without If-Match after the conditional cascade
                # was rejected. Use that shape for this exact approved user;
                # inventories are point-in-time, while consent and no-resend fencing remain.
                self.users.client.delete_user(
                    target,
                    force_delete=True,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                )
            capture_receipt(receipt)
            return receipt
        except Exception:
            raise ChildRetirementBlocked("OCI_TEMPORARY_RETIREMENT_UNKNOWN") from None

    # Verify user/key absence or exact Vault deletion schedule without a fallback credential.
    def absent(self, receipt, frozen):
        try:
            receipt = ChildRetirementReceipt.model_validate(receipt)
            frozen = ChildRetirementInput.model_validate(frozen)
            if (
                receipt.resource_id != self.target(frozen)
                or receipt.logical_key != frozen.logical_key
                or receipt.scope != self.users.scope
                or receipt.deletion_at != frozen.deletion_at
            ):
                raise ValueError("OCI_TEMPORARY_RECEIPT_CHANGED")
            self.users.verify_scope()
            if frozen.logical_key == "bootstrap_secret":
                self.vault.retired_bootstrap(frozen.reference, frozen.deletion_at)
            elif frozen.logical_key == "bootstrap_key":
                keys = [
                    k
                    for k in ChildAccessWriter(self.users)._keys(frozen.handoff.bootstrap_user_ocid)
                    if k.fingerprint == public_fingerprint(frozen.handoff.public_key)
                ]
                if keys:
                    if (
                        len(keys) != 1
                        or keys[0].user_id != frozen.handoff.bootstrap_user_ocid
                        or canonical_public(keys[0].key_value)
                        != canonical_public(frozen.handoff.public_key)
                    ):
                        raise ValueError("OCI_TEMPORARY_KEY_CHANGED")
                    raise ValueError("OCI_TEMPORARY_KEY_ABSENCE_PENDING")
            else:
                native = (
                    frozen.handoff.bootstrap_user_ocid
                    if frozen.logical_key == "bootstrap_user"
                    else frozen.handoff.activation_user_ocid
                )
                for call, identifier in (
                    (self.users.client.get_user, receipt.resource_id),
                    (self.users.identity.get_user, native),
                ):
                    try:
                        observed = call(
                            identifier, retry_strategy=oci.retry.NoneRetryStrategy()
                        ).data
                    except oci.exceptions.ServiceError as exc:
                        if exc.status != 404:
                            raise
                    else:
                        if identifier == receipt.resource_id:
                            matches = (
                                observed.id == identifier
                                and observed.ocid == native
                                and observed.domain_ocid == self.users.scope.domain_ocid
                                and observed.tenancy_ocid == self.users.scope.tenancy_ocid
                            )
                        else:
                            matches = (
                                observed.id == native
                                and observed.compartment_id == self.users.scope.tenancy_ocid
                            )
                        if not matches:
                            raise ValueError("OCI_TEMPORARY_RECEIPT_CHANGED")
                        raise ValueError("OCI_TEMPORARY_USER_ABSENCE_PENDING")
                self.account_inventory_absent(frozen, native, receipt.resource_id)
            return receipt
        except Exception:
            raise ChildRetirementBlocked("OCI_TEMPORARY_RETIREMENT_UNVERIFIED") from None
