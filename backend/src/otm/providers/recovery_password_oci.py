"""Exact-version OCI Vault custody and child-only recovery-password rotation capabilities."""

import hashlib
from uuid import UUID

import oci

from otm.providers.oci_write_transport import write_retry_authority
from otm.providers.password_generation import generate_recovery_password
from otm.providers.recovery_password import (
    PasswordChange,
    PasswordLocation,
    PasswordMaterial,
    PasswordVersion,
    require_password_material,
)
from otm.secrets.vault_writer_oci import SecretBinding, SecretReference
from otm.tenancies.setup_oci_inputs import ChildUserInput


# Both dependencies resolve only authenticated managed records, never browser paths or usernames.
class OciRecoveryPasswords:
    # Genesis supplies the original frozen request/version; users resolves a current exact machine
    # connection outside SQL. Existing worker claims own every stage, change and promotion attempt.
    def __init__(
        self,
        vault,
        genesis,
        users,
        clock,
        *,
        expected_current=None,
        authorize_change=None,
        binding_resolver=None,
        record_installation=None,
        read_installation=None,
        authorize_custody=None,
        recovery_registration=None,
    ):
        self.vault, self.genesis, self.users, self.clock = vault, genesis, users, clock
        self.expected_current, self.authorize_change = expected_current, authorize_change
        # Resolve named custody from its original authenticated reference, never a mutable label.
        self.binding_resolver = binding_resolver
        # The host persists exact nonsecret PUT/readback receipts in the existing operation journal.
        self.record_installation, self.read_installation = record_installation, read_installation
        self.authorize_custody = authorize_custody
        self.recovery_registration = recovery_registration

    # One stable secret belongs to the exact registered recovery subject and credential UUID.
    def binding(self, location):
        location = PasswordLocation.model_validate(location)
        if location.secret_reference is None:
            raise ValueError("OCI_RECOVERY_GENESIS_REQUIRED")
        legacy = SecretBinding(
            workspace_id=location.target.workspace_id,
            credential_id=location.credential_id,
            purpose="recovery-password",
        )
        if self.binding_resolver is None:
            return legacy
        original = SecretReference.model_validate(self.binding_resolver(location))
        if (
            original.secret_ocid != location.secret_reference
            or original.binding.model_dump(exclude={"tenancy_name"}) != legacy.model_dump()
        ):
            raise ValueError("OCI_RECOVERY_GENESIS_CHANGED")
        return original.binding

    # Version locators are canonical positive decimals, with no CURRENT/LATEST or URL fallback.
    def reference(self, version):
        version = PasswordVersion.model_validate(version)
        number = int(version.version)
        if number < 1 or str(number) != version.version:
            raise ValueError("OCI_RECOVERY_VERSION_INVALID")
        return SecretReference(
            binding=self.binding(version.location),
            secret_ocid=version.location.secret_reference,
            version_number=number,
        )

    # CURRENT remains Vault-owned; metadata names identify rotation operations, not secret bytes.
    def current(self, location, *, read_guard=None):
        location = PasswordLocation.model_validate(location)
        options = {"read_guard": read_guard} if read_guard is not None else {}
        reference = self.vault.reference(
            self.binding(location), location.secret_reference, **options
        )
        original, request = self.genesis(location)
        original = PasswordVersion.model_validate(original)
        if original.location != location or request.purpose != "recovery":
            raise ValueError("OCI_RECOVERY_GENESIS_CHANGED")
        if reference == self.reference(original):
            selected = original
        else:
            # Resolve the immutable token without reading either the old or candidate material.
            def read_version():
                return self.vault.metadata.get_secret_version(
                    reference.secret_ocid,
                    str(reference.version_number),
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data

            if read_guard is None:
                metadata = read_version()
            else:
                from otm.providers.read_backoff_oci import retry_refresh_read

                metadata = retry_refresh_read(read_version, read_guard)
            token = UUID(metadata.name)
            if (
                str(token) != metadata.name
                or metadata.secret_id != reference.secret_ocid
                or metadata.version_number != reference.version_number
                or metadata.time_of_deletion is not None
                or "CURRENT" not in (metadata.stages or ())
            ):
                raise ValueError("OCI_RECOVERY_CURRENT_UNVERIFIED")
            selected = PasswordVersion(
                location=location, version=str(reference.version_number), operation_id=token
            )
        return self.candidate(selected, **options)

    # Reconcile only the exact operation token before allocating a candidate; never move CURRENT.
    def stage(self, location, operation_id):
        if not isinstance(operation_id, UUID):
            raise ValueError("OCI_RECOVERY_OPERATION_REQUIRED")
        location = PasswordLocation.model_validate(location)
        current = require_password_material(self.current(location))
        binding = self.binding(location)
        reference = self.vault.find_version(binding, location.secret_reference, operation_id)
        if reference is None:
            from pydantic import SecretStr

            value = SecretStr(generate_recovery_password(location.target.user_name))
            options = {}
            if self.authorize_custody is not None:
                options["before_send"] = lambda: self.custody_egress(
                    location, operation_id, "stage"
                )
            elif self.record_installation is not None:
                raise ValueError("OCI_RECOVERY_CUSTODY_AUTHORITY_REQUIRED")
            with write_retry_authority(options.get("before_send")):
                reference = self.vault.stage_version(
                    self.reference(current.reference), value, operation_id, **options
                )
        if (
            reference.binding != binding
            or reference.secret_ocid != location.secret_reference
            or reference.version_number <= int(current.reference.version)
        ):
            raise ValueError("OCI_RECOVERY_CANDIDATE_CHANGED")
        return PasswordVersion(
            location=location, version=str(reference.version_number), operation_id=operation_id
        )

    # Only this exact immutable secret version can supply a child mutation or authentication probe.
    def candidate(self, version, *, read_guard=None):
        version = PasswordVersion.model_validate(version)
        options = {"read_guard": read_guard} if read_guard is not None else {}
        return require_password_material(
            PasswordMaterial(
                reference=version, password=self.vault.material(self.reference(version), **options)
            )
        )

    # Promotion is conditional on the original CURRENT and operation-owned candidate bytes.
    def promote(self, version, expected_current):
        version = PasswordVersion.model_validate(version)
        if expected_current is None:
            raise ValueError("OCI_RECOVERY_GENESIS_REQUIRED")
        material = self.candidate(version)
        previous = version.model_copy(update={"version": expected_current})
        options = {}
        if self.authorize_custody is not None:
            options["before_send"] = lambda: self.custody_egress(
                version.location, version.operation_id, "promote"
            )
        elif self.record_installation is not None:
            raise ValueError("OCI_RECOVERY_CUSTODY_AUTHORITY_REQUIRED")
        with write_retry_authority(options.get("before_send")):
            self.vault.promote(
                self.reference(version),
                self.reference(previous),
                version.operation_id,
                hashlib.sha256(material.password.get_secret_value().encode()).hexdigest(),
                **options,
            )

    # The host rechecks the exact worker claim after Vault preflight and before its mutation.
    def custody_egress(self, location, identifier, action):
        if self.authorize_custody(location, identifier, action) is not True:
            raise ValueError("OCI_RECOVERY_AUTHORITY_CHANGED")

    # Resolve the current connection and original user recipe without selecting another account.
    def target(self, material, context, *, read_guard=None):
        material = require_password_material(material)
        location = material.reference.location
        original, request = self.genesis(location)
        if (
            PasswordVersion.model_validate(original).location != location
            or material.reference.operation_id != context.operation_id
            or context.workspace_id != location.target.workspace_id
            or request.workspace_id != location.target.workspace_id
            or request.purpose != "recovery"
            or request.user_name != location.target.user_name
        ):
            raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")
        options = {"read_guard": read_guard} if read_guard is not None else {}
        users, subject = self.users(location.target, context, **options)
        target = location.target
        if (
            subject.purpose != "recovery"
            or subject.scope.tenancy_ocid != target.tenancy_ocid
            or subject.scope.parent_tenancy_ocid != target.parent_tenancy_ocid
            or subject.scope.domain_ocid != target.domain_ocid
            or subject.scim_id != target.scim_resource_id
            or subject.user_ocid != target.provider_ocid
            or subject.user_name != target.user_name
            or subject.external_id != request.marker
            or users.scope != subject.scope
        ):
            raise ValueError("OCI_RECOVERY_SUBJECT_CHANGED")
        frozen = ChildUserInput(
            request=request,
            credential=self.reference(material.reference),
            material_digest=hashlib.sha256(
                material.password.get_secret_value().encode()
            ).hexdigest(),
            recovery_registration_id=(
                self.recovery_registration(location)
                if target.binding_generation > 1 and self.recovery_registration is not None
                else None
            ),
        )
        return users, subject, frozen

    # Candidate version metadata must carry this same worker operation token and exact bytes.
    def owned_candidate(self, material):
        version = material.reference
        expected = self.reference(version)
        found = self.vault.created_reference(
            expected.binding,
            expected.secret_ocid,
            version.operation_id,
            hashlib.sha256(material.password.get_secret_value().encode()).hexdigest(),
        )
        if found != expected:
            raise ValueError("OCI_RECOVERY_CANDIDATE_CHANGED")

    # The worker retains possible child effect; only direct throttling can repeat the admitted PUT.
    def change(self, material, context, *, claim=None, read_guard=None, prepared=None):
        from otm.providers.onboarding_password_oci import (
            install_recovery_password,
            read_installed_recovery_password,
        )

        sent = False

        # Preflight failure remains distinguishable from any request that could have reached OCI.
        def before_send():
            nonlocal sent
            location = material.reference.location
            expected = self.expected_current(context, location)
            options = {"read_guard": read_guard} if read_guard is not None else {}
            actual = self.vault.reference(
                self.binding(location), location.secret_reference, **options
            )
            if str(actual.version_number) != expected:
                raise ValueError("OCI_RECOVERY_CURRENT_CHANGED")
            if self.authorize_change(context, location) is not True:
                raise ValueError("OCI_RECOVERY_AUTHORITY_CHANGED")
            if claim is not None:
                claim()
            sent = True

        try:
            if self.expected_current is None or self.authorize_change is None:
                raise ValueError("OCI_RECOVERY_DISPATCH_GUARD_REQUIRED")
            options = {"read_guard": read_guard} if read_guard is not None else {}
            users, subject, frozen = prepared or self.target(material, context, **options)
            if claim is None:
                self.owned_candidate(material)
            if (self.record_installation is None) != (self.read_installation is None):
                raise ValueError("OCI_RECOVERY_RECEIPT_WRITER_REQUIRED")

            # The accepted response survives a later read failure; no password bytes enter storage.
            def capture(receipt):
                if self.record_installation is not None:
                    self.record_installation(context, material.reference, receipt)

            options = {"read_guard": read_guard, "candidate": material.password} if claim else {}
            with write_retry_authority(
                lambda: self.authorize_change(context, material.reference.location)
            ):
                receipt = install_recovery_password(
                    users,
                    subject,
                    frozen,
                    self.vault,
                    self.clock,
                    before_send=before_send,
                    capture_receipt=capture,
                    **options,
                )
            if self.record_installation is not None and claim is None:
                accepted = read_installed_recovery_password(users, receipt, frozen.request)
                self.record_installation(context, material.reference, accepted)
            return PasswordChange(effect="known")
        except Exception:
            return PasswordChange(effect="unknown" if sent else "none")

    # Consume only the retained PUT acknowledgment and independently establish the exact change.
    def confirm_installation(self, material, context, guard, *, prepared=None):
        from otm.providers.onboarding_password_oci import read_installed_recovery_password

        version = material.reference
        receipt = self.read_installation(context, version)
        if receipt.revision is not None and receipt.password_set_at is not None:
            return
        guard()
        users, subject, frozen = prepared or self.target(material, context, read_guard=guard)
        if receipt.subject != subject or receipt.material_digest != frozen.material_digest:
            raise ValueError("OCI_RECOVERY_RECEIPT_CHANGED")
        accepted = read_installed_recovery_password(
            users, receipt, frozen.request, read_guard=guard
        )
        self.record_installation(context, version, accepted)

    # The explicitly composed installation path uses accepted PUT and pinned state readback, not
    # authentication. Another OCI administrator's concurrent reset remains an approved limitation.
    # Historical compositions without receipt storage retain their original authentication check.
    def verify(self, material, context):
        from otm.providers.onboarding_password_oci import (
            authenticate_recovery_password,
            read_recovery_password_state,
        )

        # Password authentication has counters and policy effects; recheck the live claim last.
        def before_send():
            if (
                self.authorize_change is None
                or self.authorize_change(context, material.reference.location) is not True
            ):
                raise ValueError("OCI_RECOVERY_AUTHORITY_CHANGED")

        try:
            users, subject, frozen = self.target(material, context)
            self.owned_candidate(material)
            if self.read_installation is not None:
                from otm.providers.onboarding_password_oci import (
                    ChildRecoveryPasswordInstalled,
                    read_installed_recovery_password,
                )

                receipt = ChildRecoveryPasswordInstalled.model_validate(
                    self.read_installation(context, material.reference)
                )
                if (
                    receipt.subject != subject
                    or receipt.reference != frozen.credential
                    or receipt.material_digest != frozen.material_digest
                    or receipt.revision is None
                    or receipt.password_set_at is None
                    or self.authorize_change is None
                    or self.authorize_change(context, material.reference.location) is not True
                ):
                    return False
                return read_installed_recovery_password(users, receipt, frozen.request) == receipt
            proof = authenticate_recovery_password(
                users,
                subject,
                frozen,
                self.vault,
                self.clock,
                before_send=before_send,
                capture_receipt=lambda receipt: None,
            )
            checked = read_recovery_password_state(users, proof, frozen.request)
            return checked.subject == subject and checked.reference == frozen.credential
        except Exception:
            return False
