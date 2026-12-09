"""Rebuild recovery access through the existing child and parent Vault provider adapters."""

import hashlib
from datetime import timedelta
from typing import Annotated
from uuid import UUID, uuid5

from pydantic import Field, model_validator

from otm.contracts import Contract
from otm.providers.onboarding_access_oci import ChildAccessReceipt, ChildAccessWriter
from otm.providers.onboarding_console_oci import (
    STOCK_RULES,
    ChildConsoleApplied,
    ChildConsoleObject,
    ChildConsolePolicy,
    ChildConsoleWriter,
    Guid,
)
from otm.providers.onboarding_identity_oci import ChildUserBinding, ChildUserRequest
from otm.providers.onboarding_password_oci import (
    ChildRecoveryPasswordInstalled,
    ChildRecoveryPasswordProof,
    _read_password_state,
    install_recovery_password,
    read_installed_recovery_password,
)
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.recovery_console_names_oci import (
    NAMED_KEYS,
    check_console_names,
    rename_console_object,
)
from otm.providers.recovery_perimeter_oci import (
    LEGACY_RETIREMENT_KEYS,
    RETIREMENT_KEYS,
    retain_perimeter,
    retire_console_graph,
    select_perimeter,
)
from otm.providers.recovery_user_cutover_oci import (
    RecoveryUserCutover,
    prove_recovery_cutover,
    require_recovery_name_available,
    retire_recovery_user,
    verify_recovery_user_retired,
)
from otm.secrets.vault_writer_oci import SecretReference
from otm.tenancies.setup_oci_inputs import ChildUserInput


# This is worker-owned preparation. IDs and fingerprints come from sealed registration evidence.
class RecoveryReplacementPlan(Contract):
    registration_id: UUID
    request: ChildUserRequest
    previous: SecretReference
    cutover: RecoveryUserCutover
    policy: ChildConsolePolicy
    retiring_rules: tuple[Guid, Guid]
    desired_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    # Omit the legacy default to preserve the hash and behavior of sealed plans.
    stable_perimeter: bool = Field(default=False, exclude_if=lambda value: not value)
    # Only new plans use fixed staging names followed by canonical publication.
    canonical_console: bool = Field(default=False, exclude_if=lambda value: not value)
    # The exact canonical binding can differ from the active legacy perimeter.
    owned_perimeter: ChildConsoleObject | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Preserve the sealed predecessor graph in deletion order, including legacy network-only plans.
    retiring_console: tuple[ChildConsoleObject, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    # A new request marker is mandatory, and the secret belongs to the original registration.
    @model_validator(mode="after")
    def exact_recovery(self):
        if (
            self.request.purpose != "recovery"
            or self.request.operation_id == self.registration_id
            or self.cutover.subject.external_id == self.request.marker
            or self.previous.binding.purpose != "recovery-password"
            or self.previous.binding.workspace_id != self.request.workspace_id
            or self.previous.binding.credential_id
            != uuid5(self.registration_id, "recovery-credential")
            or self.policy.scope != self.cutover.subject.scope
            or len(set(self.retiring_rules)) != 2
            or tuple(
                rule.value for rule in self.policy.rules if rule.value not in self.retiring_rules
            )
            != STOCK_RULES
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_SCOPE_CHANGED")
        if self.stable_perimeter:
            if (
                tuple(item.logical_key for item in self.retiring_console)
                not in (LEGACY_RETIREMENT_KEYS, RETIREMENT_KEYS)
                or any(item.scope != self.policy.scope for item in self.retiring_console)
                or self.retiring_console[0].resource_id != self.retiring_rules[0]
                or (
                    len(self.retiring_console) == len(RETIREMENT_KEYS)
                    and self.retiring_console[1].resource_id != self.retiring_rules[1]
                )
                or self.owned_perimeter is not None
                and (
                    self.owned_perimeter.scope != self.policy.scope
                    or self.owned_perimeter.logical_key != "perimeter"
                )
            ):
                raise ValueError("OCI_RECOVERY_REPLACEMENT_PERIMETER_CHANGED")
        elif self.retiring_console or self.owned_perimeter is not None:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_PERIMETER_CHANGED")
        if self.canonical_console and (
            not self.stable_perimeter or len(self.retiring_console) != len(RETIREMENT_KEYS)
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_PERIMETER_CHANGED")
        return self


# Retain only scoped nonsecret results needed to publish the new binding and current version.
class RecoveryReplacementResult(Contract):
    subject: ChildUserBinding
    group: ChildAccessReceipt
    role: ChildAccessReceipt
    console: ChildConsoleApplied
    console_objects: tuple[ChildConsoleObject, ...]
    installation: ChildRecoveryPasswordInstalled
    # Historical repairs may retain an authentication result from the former workflow.
    authentication: ChildRecoveryPasswordProof | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    current: SecretReference

    # Capture only a complete same-subject proof. Result mismatches cannot publish a new head.
    @model_validator(mode="after")
    def exact_replacement(self):
        by_key = {item.logical_key: item for item in self.console_objects}
        if (
            self.subject.purpose != "recovery"
            or self.group.subject != self.subject
            or self.role.subject != self.subject
            or (self.group.kind, self.role.kind) != ("group", "role")
            or self.group.targets != self.role.targets
            or self.console.scope != self.subject.scope
            or len(by_key) != len(self.console_objects)
            or not {"allow", "deny"} <= by_key.keys()
            or any(item.scope != self.subject.scope for item in self.console_objects)
            or tuple(rule.value for rule in self.console.rules)
            != (by_key["allow"].resource_id, by_key["deny"].resource_id, *STOCK_RULES)
            or self.installation.subject != self.subject
            or self.installation.revision is None
            or self.installation.password_set_at is None
            or self.installation.password_set_at <= self.installation.previous_password_set_at
            or self.installation.reference != self.current
            or self.authentication is not None
            and (
                self.authentication.subject != self.subject
                or self.installation.password_set_at != self.authentication.password_set_at
                or self.installation.material_digest != self.authentication.material_digest
                or self.authentication.reference != self.current
            )
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_RESULTS_CHANGED")
        return self


# Each step delegates its send fence, receipt persistence, and possible redelivery to the host.
class OciRecoveryReplacement:
    # The parent Vault and child clients are independently scoped; the guard owns durable authority.
    def __init__(self, users, vault, desired, environment, automation, owner, clock, guard):
        self.users, self.vault, self.desired = users, vault, desired
        self.environment, self.automation, self.owner = environment, automation, owner
        self.clock, self.guard = clock, guard
        self.targets = owner[1].targets

    # Reuse the registered Console recipe with a unique generation and exact static selector.
    def console_writer(
        self, subject, identifier, *, reading=False, stable_perimeter=False, staging_names=False
    ):
        return ChildConsoleWriter(
            self.users,
            subject,
            self.desired,
            administrator_targets=self.targets,
            environment=self.environment,
            replacement_operation=identifier,
            ownerless=True,
            temporary_owner=self.automation.scim_id,
            read_guard=self.guard if reading else None,
            scope_guard=None if reading else self.guard,
            stable_perimeter=stable_perimeter,
            staging_names=staging_names,
        )

    # Do not trust old rule names or a caller-supplied list; use authenticated prior rule receipts.
    def prepare(
        self, registration_id, request, old, previous, owned_console, *, initial_console=None
    ):
        from otm.providers.recovery_network_oci import console_receipt

        cutover = prove_recovery_cutover(
            self.users, old, self.automation, self.owner, self.guard, scope_verified=True
        )
        inputs, captured, _, options = console_receipt(owned_console)
        receipt = ChildConsoleApplied.model_validate(captured)
        owned = {item.logical_key: item for item in inputs.prior}
        retiring = tuple(owned[key].resource_id for key in ("allow", "deny"))
        if (
            getattr(owned_console, "safe_code", "OCI_SETUP_VERIFIED") != "OCI_SETUP_VERIFIED"
            or inputs.recovery != old
            or receipt.scope != old.scope
            or tuple(rule.value for rule in receipt.rules) != (*retiring, *STOCK_RULES)
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_CONSOLE_CHANGED")
        reader = self.console_writer(
            old, request.operation_id, reading=True, stable_perimeter=True, staging_names=True
        )
        policy = reader.policy(retiring_rules=retiring)
        graph = tuple(owned[key] for key in RETIREMENT_KEYS)
        canonical = owned["perimeter"]
        if options.get("replacement_operation") and not options.get("stable_perimeter"):
            if initial_console is None:
                raise ValueError("OCI_RECOVERY_PERIMETER_CUSTODY_CHANGED")
            initial, _, _, _ = console_receipt(initial_console)
            canonical = next(item for item in initial.prior if item.logical_key == "perimeter")
        canonical = select_perimeter(reader, owned["perimeter"], canonical)
        check_console_names(
            reader,
            *((key, *reader.resource_name(key), None) for key in NAMED_KEYS),
            *((key, *reader.resource_name(key, canonical=True), owned[key]) for key in NAMED_KEYS),
        )
        return RecoveryReplacementPlan(
            registration_id=registration_id,
            request=request,
            previous=previous,
            cutover=cutover,
            policy=policy,
            retiring_rules=retiring,
            desired_hash=self.desired.fingerprint,
            stable_perimeter=True,
            canonical_console=True,
            owned_perimeter=canonical,
            retiring_console=graph,
        )

    # Recheck independent administration and the same Console revision immediately before DELETE.
    def retire(self, plan, step):
        # A later external change invalidates the preview instead of authorizing another target.
        def send(fence, capture):
            old = plan.cutover.subject
            read = self.console_writer(old, plan.request.operation_id, reading=True)
            if read.policy(retiring_rules=plan.retiring_rules) != plan.policy:
                raise ValueError("OCI_RECOVERY_REPLACEMENT_CONSOLE_CHANGED")
            started = self.clock()
            current = prove_recovery_cutover(
                self.users, old, self.automation, self.owner, self.guard, scope_verified=True
            )
            if current != plan.cutover:
                raise ValueError("OCI_RECOVERY_CUTOVER_REVISION_CHANGED")

            # Read latency must never extend the lifetime of the independent-owner proof.
            def current_fence():
                if not started <= self.clock() < started + timedelta(seconds=30):
                    raise ValueError("OCI_RECOVERY_CUTOVER_PROOF_EXPIRED")
                permitted = fence()
                if not started <= self.clock() < started + timedelta(seconds=30):
                    raise ValueError("OCI_RECOVERY_CUTOVER_PROOF_EXPIRED")
                return permitted

            retire_recovery_user(self.users, plan.cutover, self.guard, current_fence, capture)

        # The new user can be created only after exact absence and a free name are observed.
        def verify(receipt):
            if receipt is not None and receipt != plan.cutover.subject.scim_id:
                raise ValueError("OCI_RECOVERY_CUTOVER_RECEIPT_CHANGED")
            verify_recovery_user_retired(self.users, plan.cutover, self.guard)
            return plan.cutover.subject.scim_id

        if plan.cutover.revision is not None:
            step("retire", send, verify, reconcile=True)

    # Follow onboarding: create without supplying the Vault password, then install it once.
    def create(self, plan, step, *, throttled=False):
        # The absence recheck is needed only at fresh egress. On redelivery our own account
        # may already occupy the name, and a previous create may have an accepted receipt.
        def send(fence, capture):
            if plan.cutover.revision is None:
                verify_recovery_user_retired(
                    self.users,
                    plan.cutover,
                    self.guard,
                    request_marker=plan.request.marker if throttled else None,
                )
            elif throttled:
                require_recovery_name_available(
                    self.users, self.guard, request_marker=plan.request.marker
                )
            return self.users.create(
                plan.request,
                password=None,
                before_send=fence,
                capture_receipt=capture,
                attempt_key=uuid5(plan.request.operation_id, "recovery-create-without-password"),
                scope_verified=True,
            )

        subject = step(
            "create",
            send,
            lambda receipt: self.users.inspect(
                receipt, plan.request, read_guard=self.guard, acknowledged_create=True
            ),
        )
        old = plan.cutover.subject
        if subject.user_ocid == old.user_ocid or subject.scim_id == old.scim_id:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_REUSED_SUBJECT")
        return subject

    # Grant and verify only the built-in assignments for the newly verified recovery account.
    def grant(self, plan, subject, kind, step):
        access = ChildAccessWriter(self.users, read_guard=self.guard)

        # Reuse the already proved static group and role targets, leaving the owner grants alone.
        def verify(receipt):
            if (
                receipt.kind != kind
                or receipt.subject != subject
                or receipt.targets != self.targets
            ):
                raise ValueError("OCI_RECOVERY_REPLACEMENT_GRANT_CHANGED")
            access._read_direct_assignment(receipt, acknowledged_create=True)
            return receipt

        return step(
            "grant_" + kind,
            lambda fence, capture: access.grant_verified_administrator(
                kind,
                subject,
                plan.request.operation_id,
                self.targets,
                before_send=fence,
                capture_receipt=capture,
            ),
            verify,
        )

    # Build an isolated graph and atomically swap only the exact prior recovery rule references.
    def rebuild_console(self, plan, subject, step, *, retry_phase=None):
        writer = self.console_writer(
            subject,
            plan.request.operation_id,
            stable_perimeter=plan.stable_perimeter,
            staging_names=plan.canonical_console,
        )
        reader = self.console_writer(
            subject,
            plan.request.operation_id,
            reading=True,
            stable_perimeter=plan.stable_perimeter,
            staging_names=plan.canonical_console,
        )
        receipts = {}
        for key in writer.keys:
            previous = dict(receipts)
            if key == "perimeter" and plan.owned_perimeter is not None:
                receipts[key] = retain_perimeter(
                    reader,
                    plan.owned_perimeter,
                    previous,
                    step,
                    was_active=plan.owned_perimeter.resource_id
                    == plan.retiring_console[-1].resource_id,
                )
                continue
            if retry_phase == "console_" + key and key != "group_ownership":
                check_console_names(reader, (key, *reader.resource_name(key), None))
            receipts[key] = step(
                "console_" + key,
                lambda fence, capture, key=key, previous=previous: writer.create(
                    key, previous, before_write=fence, capture_receipt=capture
                ),
                lambda receipt, previous=previous: reader.inspect(
                    receipt, previous, acknowledged_create=True
                ),
            )
            # Group creation and the explicit owner-clear PATCH share a resource. Its readback
            # must see the new revision, while unchanged graph objects can be reused in this pass.
            if key == "group":
                reader.read_values.clear()
        applied = step(
            "console_policy",
            lambda fence, capture: writer.apply(
                plan.policy,
                receipts,
                before_write=fence,
                capture_receipt=capture,
                retiring_rules=plan.retiring_rules,
            ),
            lambda receipt: reader.applied(
                receipt,
                plan.policy,
                receipts,
                retiring_rules=plan.retiring_rules,
                wait_for_assignment=True,
            ),
        )
        if plan.stable_perimeter:
            old = {item.logical_key: item for item in plan.retiring_console}
            retire_console_graph(reader, old, receipts, applied, step)
        if plan.canonical_console:
            return self.canonical_console(plan, reader, receipts, applied, step)
        return applied, tuple(receipts.values())

    # Publish only canonical recipes and retain the IDs of the independently verified replacement.
    def canonical_console(self, plan, reader, receipts, applied, step):
        canonical = self.console_writer(reader.recovery, None, reading=True, stable_perimeter=True)
        check_console_names(
            reader,
            *((key, *canonical.resource_name(key), receipts[key]) for key in NAMED_KEYS),
        )
        final = {}
        for key in canonical.keys:
            receipt = receipts[key]
            if key in NAMED_KEYS:
                field, staging_name = reader.resource_name(key)
                receipt = rename_console_object(
                    reader, receipt, staging_name, canonical.payload(key, final), field, step
                )
            final[key] = receipt
        # Reuse exact post-rename reads, but verify the live Console rule assignment again.
        canonical.read_values = reader.read_values
        canonical.http_versions = reader.http_versions
        canonical.read_values.pop(("Policies", plan.policy.policy_id), None)
        verified = canonical.applied(
            applied, plan.policy, final, retiring_rules=plan.retiring_rules
        )
        return verified, tuple(final.values())

    # Vault CURRENT, rather than a pending version, owns the account's password.
    def confirm_current(self, reference):
        current = self.vault.reference(
            reference.binding, reference.secret_ocid, read_guard=self.guard
        )
        if current != reference:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_CURRENT_UNVERIFIED")

    # Run the ordered graph using the host's sealed, reference-only durable attempt transitions.
    def run(self, plan, step, *, create_throttled=False, retry_phase=None):
        if (
            plan.cutover.subject.scope != self.users.scope
            or plan.desired_hash != self.desired.fingerprint
        ):
            raise ValueError("OCI_RECOVERY_REPLACEMENT_CONTEXT_CHANGED")
        reference = plan.previous
        password = self.vault.current_material(reference, read_guard=self.guard)
        frozen = ChildUserInput(
            request=plan.request,
            credential=reference,
            recovery_registration_id=plan.registration_id,
            material_digest=hashlib.sha256(password.get_secret_value().encode()).hexdigest(),
        )
        self.retire(plan, step)
        subject = self.create(plan, step, throttled=create_throttled)
        group = self.grant(plan, subject, "group", step)
        role = self.grant(plan, subject, "role", step)
        checked = False

        # Revalidate a retained installation after a hold without resending the password write.
        def verify_installation(receipt):
            nonlocal checked
            result = read_installed_recovery_password(
                self.users, receipt, plan.request, read_guard=self.guard
            )
            checked = True
            return result

        installed = step(
            "install",
            lambda fence, capture: install_recovery_password(
                self.users,
                subject,
                frozen,
                self.vault,
                self.clock,
                before_send=fence,
                capture_receipt=capture,
                read_guard=self.guard,
                candidate=password,
            ),
            verify_installation,
        )
        if not checked:
            self.users.inspect(subject, plan.request, read_guard=self.guard)
            password_set_at = retry_refresh_read(
                lambda: _read_password_state(self.users, subject), self.guard
            )
            if installed.subject != subject or installed.password_set_at != password_set_at:
                raise ValueError("OCI_RECOVERY_REPLACEMENT_INSTALLATION_CHANGED")
        if installed.material_digest != frozen.material_digest:
            raise ValueError("OCI_RECOVERY_REPLACEMENT_MATERIAL_CHANGED")
        console, console_objects = self.rebuild_console(
            plan, subject, step, retry_phase=retry_phase
        )
        candidate = RecoveryReplacementResult(
            subject=subject,
            group=group,
            role=role,
            console=console,
            console_objects=console_objects,
            installation=installed,
            current=reference,
        )
        self.confirm_current(reference)
        return candidate
