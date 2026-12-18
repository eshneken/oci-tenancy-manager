"""Compose existing credential workers with exact OCI genesis, clients and attempt fences."""

import json
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid5

import oci
from sqlalchemy import select

from otm.configuration.override_contracts import configuration_hash, effective_content
from otm.operations.contracts import InspectionPolicy, canonical_hash
from otm.providers.automation_keys import MAXIMUM_AGE
from otm.providers.oci_write_transport import configure_write_transport
from otm.providers.onboarding_baseline_oci import ChildBaselineWriter
from otm.providers.onboarding_identity_oci import configured_child_identity_writer
from otm.providers.read_backoff_oci import SigningPropagationPending, signing_propagation_failure
from otm.providers.recovery_password import PasswordVersion
from otm.providers.recovery_password_oci import OciRecoveryPasswords
from otm.providers.signing_key_rotation_oci import OciSigningKeys
from otm.providers.termination_users_oci import OciTerminationUsers
from otm.storage.read_snapshot import read_snapshot
from otm.storage.tables import (
    audit_event,
    operation,
    operation_step,
    signing_credential,
    user_presence_connection,
)
from otm.tenancies.automation_replacement_records import effective_management
from otm.tenancies.automation_replacement_worker import AutomationReplacementWorker
from otm.tenancies.management_oci import read_management_genesis, registered_baseline_receipts
from otm.tenancies.management_registration_oci import management_target
from otm.tenancies.recovery_password_rotation_oci import OciRecoveryRotation
from otm.tenancies.recovery_password_worker import RecoveryPasswordWorker
from otm.tenancies.signing_key_contracts import SigningKeyEvidence
from otm.tenancies.signing_key_records import current_key
from otm.tenancies.signing_key_worker import SigningKeyWorker


# No credential fallback is composed; worker callbacks recheck exact persisted attempt identity.
class OciCredentialRuntime:
    # Construction registers no material and dispatches no work; the host owns queue selection.
    def __init__(
        self,
        steps,
        vault,
        settings_loader,
        oracle_mail,
        clock,
        signing_enqueuer,
        password_enqueuer,
        organization_enqueuer,
    ):
        self.steps, self.engine, self.workspace = steps, steps.engine, steps.workspace
        self.vault, self.settings_loader, self.oracle_mail, self.clock = (
            vault,
            settings_loader,
            oracle_mail,
            clock,
        )
        self.original = settings_loader()
        self.signing = OciSigningKeys(
            vault,
            self.signing_genesis,
            self.signing_clients,
            self.authorize_signing,
            clock,
            authorize_read=self.authorize_signing_read,
            native_client=self.signing_native_client,
        )
        self.passwords = OciRecoveryPasswords(
            vault,
            self.password_genesis,
            self.password_users,
            clock,
            expected_current=self.expected_password_current,
            authorize_change=self.authorize_password,
            binding_resolver=self.password_binding,
            record_installation=self.record_password_installation,
            read_installation=self.read_password_installation,
            authorize_custody=self.authorize_password_custody,
            recovery_registration=self.password_registration,
        )
        self.signing_worker = SigningKeyWorker(
            self.engine,
            self.workspace,
            clock,
            self.policy,
            self.signing,
            signing_enqueuer,
            organization_enqueuer,
            load_rotation_material=self.signing.rotation_material,
            settle_rotation_inventory=self.signing.settled_inventory,
            promote_rotation=self.signing.promote_rotation,
            cleanup_rotation=self.cleanup_signing_version,
            pause_candidate_auth=True,
        )
        self.signing_worker.automation_replacement = AutomationReplacementWorker(
            self.signing_worker, self
        )
        self.password_worker = RecoveryPasswordWorker(
            self.engine,
            self.workspace,
            clock,
            self.policy,
            self.passwords,
            self.passwords,
            password_enqueuer,
            organization_enqueuer,
            provider_mode="oci",
        )
        self.password_worker.oci_rotation = OciRecoveryRotation(
            self.password_worker, self.passwords
        )

    # Pausing new creation cannot disable existing registered key obligations.
    # Parent identity, policy revision and Vault changes still invalidate queued management work.
    def policy(self):
        current = self.settings_loader()
        excluded = {"enabled"}
        if (
            current.provider_mode != "oci"
            or current.oci != self.original.oci
            or current.oci_creation is None
            or current.oci_creation.model_dump(exclude=excluded)
            != self.original.oci_creation.model_dump(exclude=excluded)
        ):
            raise ValueError("OCI_MANAGEMENT_CONFIGURATION_CHANGED")
        profile = current.oci_creation
        return SimpleNamespace(
            execution_paused=False,
            provider_mode="oci",
            policy=InspectionPolicy(
                workspace_id=self.workspace,
                policy_revision=profile.policy_revision,
                organization_id=profile.organization_id,
                parent_tenancy_ocid=current.oci.tenancy_ocid,
                access_binding_id=uuid5(profile.policy_revision, "oci-managed-connection"),
            ),
        )

    # Database heads may advance; original provenance and exact identity/connection may not change.
    def source(self, target, *, connection=None):
        self.policy()
        with self.engine.connect() if connection is None else nullcontext(connection) as connection:
            head = (
                connection.execute(
                    select(signing_credential).where(
                        signing_credential.c.workspace_id == self.workspace,
                        signing_credential.c.tenancy_id == target.tenancy_id,
                        signing_credential.c.state.in_(("usable", "rotating")),
                    )
                )
                .mappings()
                .one()
            )
            proof = read_management_genesis(
                connection,
                self.workspace,
                head["source_operation_id"],
                head["source_evidence_event_id"],
            )
            binding = (
                connection.execute(
                    select(user_presence_connection).where(
                        user_presence_connection.c.workspace_id == self.workspace,
                        user_presence_connection.c.id == head["connection_id"],
                        user_presence_connection.c.tenancy_id == target.tenancy_id,
                        user_presence_connection.c.state == "active",
                        user_presence_connection.c.provider_mode == "oci",
                        user_presence_connection.c.contract_version == "oci-managed-connection-1",
                    )
                )
                .mappings()
                .one()
            )
            proof = effective_management(connection, proof, binding["automation_binding_id"])
            if (
                head["target"] != management_target(proof, "automation").model_dump(mode="json")
                or canonical_hash(head["target"]) != head["target_hash"]
                or proof.connection_id != binding["id"]
                or binding["source_evidence_event_id"] != head["source_evidence_event_id"]
                or binding["created_operation_id"] != proof.operation_id
            ):
                raise ValueError("OCI_MANAGEMENT_BINDING_CHANGED")
            if target != management_target(proof, target.purpose):
                from otm.tenancies.recovery_replacement_records import read_recovery_replacement

                if (
                    target.purpose != "recovery"
                    or target.binding_generation < 2
                    or read_recovery_replacement(connection, target).plan.registration_id
                    != proof.operation_id
                ):
                    raise ValueError("OCI_MANAGEMENT_BINDING_CHANGED")
            return proof, dict(head)

    # Original secret ownership and key-generation clock survive every subsequent version.
    def signing_genesis(self, target):
        proof, _ = self.source(target)
        return (
            proof.signer.credential,
            proof.signer.material_digest,
            proof.signer.material_created_at,
        )

    # Password CURRENT is resolved from the actual stable secret, never substituted from a DB head.
    def password_genesis(self, location):
        proof, _ = self.source(location.target)
        if location.secret_reference != proof.recovery.reference.secret_ocid:
            raise ValueError("OCI_RECOVERY_GENESIS_CHANGED")
        if location.target.binding_generation > 1:
            replacement = self.password_replacement(location.target)
            return replacement.next, replacement.plan.request
        return (
            PasswordVersion(
                location=location,
                version=str(proof.recovery.reference.version_number),
                operation_id=proof.operation_id,
            ),
            proof.recovery_input.request,
        )

    # Keep the original stable secret owner when the active account has a new request marker.
    def password_registration(self, location):
        return self.password_replacement(location.target).plan.registration_id

    # Resolve the exact worker publication for the active recovery binding after cutover.
    def password_replacement(self, target):
        from otm.tenancies.recovery_replacement_records import read_recovery_replacement

        with self.engine.connect() as connection:
            return read_recovery_replacement(connection, target)

    # Preserve the initial human-readable secret name binding across account or tenancy renames.
    def password_binding(self, location):
        proof, _ = self.source(location.target)
        if location.secret_reference != proof.recovery.reference.secret_ocid:
            raise ValueError("OCI_RECOVERY_GENESIS_CHANGED")
        return proof.recovery.reference

    # Fresh nonrefreshing signers use the immutable key and the child's verified home region.
    def client_identity(self, material, proof):
        target, signer = material.version.target, proof.signer
        config = dict(
            region=signer.child.requested_home_region,
            tenancy=target.tenancy_ocid,
            user=target.provider_ocid,
            fingerprint=material.version.fingerprint,
            key_content=material.private_pem.get_secret_value(),
        )
        selected = oci.signer.Signer(
            config["tenancy"],
            config["user"],
            config["fingerprint"],
            None,
            private_key_content=config["key_content"],
        )
        return config, selected

    # Private bytes come only from the supplied exact version; child endpoint discovery is scoped.
    def clients(
        self, material, proof, *, read_guard=None, candidate_auth_pending=False, stable_scope=False
    ):
        config, selected = self.client_identity(material, proof)
        signer = proof.signer
        options = {"client_config": config}
        if candidate_auth_pending:
            options["candidate_auth_pending"] = True
        if read_guard is not None:
            options["read_guard"] = read_guard
        if stable_scope:
            options["stable_scope"] = True
        users = configured_child_identity_writer(
            signer.subject.scope, selected, config["region"], self.oracle_mail, **options
        )
        replacement = getattr(proof, "automation_replacement", None)
        if replacement is not None and material.version.target == replacement.target:
            users.replacement_identity = (replacement.proof.user, replacement.proof.external_id)
        return users

    # Reuse one exact, unexpired automation key and domain proof for a scoped identity action.
    def verified_identity(self, target, context, guard, *, source=None):
        proof, head = self.source(target)
        key = current_key(head)
        if (
            (source is not None and proof != source)
            or head["connection_id"] != context.connection_id
            or head["state"] != "usable"
            or key is None
            or not key.version.material_created_at <= self.clock() < key.retire_at
        ):
            raise ValueError("OCI_PRESENCE_SIGNER_CHANGED")

        # Current authority and the exact key version must still match before any egress.
        def current_key_guard():
            current_proof, current = self.source(target)
            if (
                current_proof != proof
                or current["state"] != "usable"
                or current_key(current) != key
                or self.clock() >= key.retire_at
            ):
                raise ValueError("OCI_PRESENCE_SIGNER_CHANGED")
            guard()
            if self.clock() >= key.retire_at:
                raise ValueError("OCI_PRESENCE_SIGNER_CHANGED")

        material = self.signing.material(key.version, read_guard=current_key_guard)
        users = self.clients(material, proof, read_guard=current_key_guard)
        return users, proof, current_key_guard

    # Reuse one exact signer and domain proof across both subjects and their policy checks.
    def presence_inspection(self, snapshot, source, context, guard):
        from otm.providers.presence_details_oci import OciPresenceDetails
        from otm.providers.required_user_oci import OciRequiredUserInspection
        from otm.tenancies.presence_source import oci_presence_details

        users, proof, current_key_guard = self.verified_identity(
            snapshot.subjects[0], context, guard, source=source
        )
        settings = self.settings_loader()

        # Read all bound receipt projections outside the provider request and in one SQL snapshot.
        def details_source():
            with read_snapshot(self.engine) as connection:
                assignments, console = oci_presence_details(connection, self.steps, proof)
                if snapshot.subjects[1].binding_generation > 1:
                    from otm.tenancies.recovery_replacement_records import read_recovery_replacement

                    console = read_recovery_replacement(connection, snapshot.subjects[1])
                    assignments["recovery", "group"] = console.result.group
                    assignments["recovery", "role"] = console.result.role
                return assignments, console

        desired = settings.recovery_console
        if desired is not None and desired.fingerprint != snapshot.recovery_console_fingerprint:
            desired = None
        return OciRequiredUserInspection(
            users,
            snapshot.subjects,
            context,
            self.clock,
            current_key_guard,
            detail_reader=OciPresenceDetails(
                users,
                self.clock,
                current_key_guard,
                details_source,
                settings.oci_creation.resource_environment,
                desired,
            ),
        )

    # Reuse one child client per repair, with a fresh scoped graph cache for each observation.
    def recovery_network(self, command, evidence, clock, *, guard=None):
        from otm.providers.onboarding_access_oci import ChildAccessWriter
        from otm.providers.onboarding_console_oci import ChildConsoleWriter
        from otm.providers.recovery_network import RecoveryNetworkRepair
        from otm.providers.recovery_network_oci import OciRecoveryNetworkProvider

        # Preview has no worker claim. Its signer still must remain current before every GET.
        def recheck():
            if guard is not None:
                guard()

        users, proof, current_guard = self.verified_identity(
            command.target, command.context, recheck
        )
        settings = self.settings_loader()
        inputs = evidence.plan.inputs
        if (
            evidence.operation_id != proof.operation_id
            or evidence.safe_code != "OCI_SETUP_VERIFIED"
            or inputs.recovery != proof.recovery.subject
            or inputs.policy_fingerprint != command.desired.fingerprint
            or settings.recovery_console != command.desired
        ):
            raise ValueError("OCI_RECOVERY_NETWORK_AUTHORITY_UNVERIFIED")
        access = ChildAccessWriter(users, read_guard=current_guard)
        if proof.signer.role.via_administrators:
            access._read_direct_assignment(proof.signer.group)
        access._read_direct_assignment(proof.signer.role)

        # Cache identical GETs within one graph, never between preflight and post-write readback.
        def writer():
            return ChildConsoleWriter(
                users,
                inputs.recovery,
                command.desired,
                administrator_targets=proof.signer.role.targets,
                environment=settings.oci_creation.resource_environment,
                ownerless=inputs.ownerless,
                read_guard=current_guard,
            )

        provider = OciRecoveryNetworkProvider(writer, evidence, clock)
        return RecoveryNetworkRepair(provider, clock, readback=provider.inspect_updated_network)

    # Observe only the assigned baseline using its pinned setup receipts and current child signer.
    # A worker-supplied guard owns administrator, operation and assignment freshness.
    def observe_assigned_baseline(self, target, baseline_id, guard, *, assignment=None):
        reader, bindings, current_guard = self._baseline_writer(target, baseline_id, guard)
        baseline = reader.baseline
        effective = None
        if assignment is not None:
            if (
                baseline.content_hash != assignment.baseline_hash
                or configuration_hash(baseline, assignment.overrides) != assignment.effective_hash
            ):
                raise ValueError("OCI_BASELINE_ASSIGNMENT_CHANGED")
            effective = effective_content(baseline, assignment.overrides)
        return bindings, reader.observe_assigned(
            bindings, read_guard=current_guard, effective=effective, evidence=assignment is not None
        )

    # Both paths use only the current healthy child signer and original signed object receipts.
    def _baseline_writer(self, target, baseline_id, guard, *, writing=False):
        proof, head = self.source(target)
        key = current_key(head)
        deadline = self.clock() + timedelta(seconds=30)
        if target != management_target(proof, "automation"):
            raise ValueError("OCI_BASELINE_SIGNER_CHANGED")

        # Protect every read and the final result against concurrent rotation or loss of authority.
        def current_guard():
            guard()
            current_proof, current = self.source(target)
            if (
                current_proof != proof
                or current["state"] != "usable"
                or current_key(current) != key
                or not key.version.material_created_at <= self.clock() < key.retire_at
                or self.clock() >= deadline
            ):
                raise ValueError("OCI_BASELINE_SIGNER_CHANGED")

        current_guard()
        with read_snapshot(self.engine) as connection:
            scope, baseline, bindings = registered_baseline_receipts(connection, proof, baseline_id)
        material = self.signing.material(key.version, read_guard=current_guard)
        config, signer = self.client_identity(material, proof)
        options = dict(
            signer=signer,
            timeout=(2, 3),
            retry_strategy=oci.retry.NoneRetryStrategy(),
            log_requests=False,
            circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
        )
        identity = oci.identity.IdentityClient(config, **options)

        # Verify the exact child once using the same native client as the managed object GETs.
        def verify_child():
            child = identity.get_tenancy(
                scope.tenancy_ocid, retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
            if child.id != scope.tenancy_ocid:
                raise ValueError("OCI_BASELINE_CHILD_CHANGED")

        quotas = oci.limits.QuotasClient(config, **options)
        budget = oci.budget.BudgetClient(config, **options)
        if writing:
            for client in (identity, quotas, budget):
                configure_write_transport(client, retry_guard=current_guard)
        return (
            ChildBaselineWriter(scope, baseline, identity, quotas, budget, verify_child),
            bindings,
            current_guard,
        )

    # Resolve the automation binding inside the exact scoped read transaction before cloud egress.
    def _configuration_signer(self, assignment):
        with read_snapshot(self.engine) as connection:
            head = (
                connection.execute(
                    select(signing_credential).where(
                        signing_credential.c.workspace_id == self.workspace,
                        signing_credential.c.tenancy_id == assignment.tenancy_id,
                        signing_credential.c.state == "usable",
                    )
                )
                .mappings()
                .one()
            )
            proof = read_management_genesis(
                connection,
                self.workspace,
                head["source_operation_id"],
                head["source_evidence_event_id"],
            )
            proof = effective_management(connection, proof, head["principal_binding_id"])
        target = management_target(proof, "automation")
        if (target.tenancy_ocid, target.parent_tenancy_ocid, target.organization_id) != (
            assignment.tenancy_ocid,
            assignment.parent_tenancy_ocid,
            assignment.organization_id,
        ):
            raise ValueError("OCI_BASELINE_ASSIGNMENT_CHANGED")
        return target

    # Pin the working key, child provenance and home region before loading any signer material.
    def managed_child_signing_material(self, assignment, guard):
        target = self._configuration_signer(assignment)
        proof, head = self.source(target)
        key = current_key(head)
        if proof.signer.child.requested_home_region != assignment.home_region:
            raise ValueError("OCI_MANAGED_CHILD_REGION_CHANGED")

        # The signer and assignment must stay current at every read and before any write.
        def current_guard():
            guard()
            current_proof, current = self.source(target)
            if (
                current_proof != proof
                or current["state"] != "usable"
                or key is None
                or current_key(current) != key
                or not key.version.material_created_at <= self.clock() < key.retire_at
            ):
                raise ValueError("OCI_MANAGED_CHILD_SIGNER_CHANGED")

        current_guard()
        material = self.signing.material(key.version, read_guard=current_guard)
        return material, proof, current_guard

    # Reuse the same current child signer for IAM and the optional exact domain client.
    def shared_member_clients(self, assignment, guard, *, domain):
        material, proof, current_guard = self.managed_child_signing_material(assignment, guard)
        if domain:
            users = self.clients(material, proof, read_guard=current_guard, stable_scope=True)
            return users.identity, users, current_guard
        config, signer = self.client_identity(material, proof)
        identity = oci.identity.IdentityClient(
            config,
            signer=signer,
            timeout=(2, 3),
            retry_strategy=oci.retry.NoneRetryStrategy(),
            log_requests=False,
            circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
        )
        return identity, None, current_guard

    # OCI self-termination uses an independently bound child administrator in its home region.
    def termination_client(self, assignment, guard):
        # Compare against the configured parent before even resolving the child credential.
        parent = self.original.oci.tenancy_ocid
        if assignment.parent_tenancy_ocid != parent or assignment.tenancy_ocid == parent:
            raise ValueError("OCI_TERMINATION_PARENT_FORBIDDEN")
        material, proof, current_guard = self.managed_child_signing_material(assignment, guard)
        config, signer = self.client_identity(material, proof)
        # Refuse a mismatched signer independently of registry and policy checks.
        if (
            config["tenancy"] != assignment.tenancy_ocid
            or signer.api_key.split("/", 1)[0] != assignment.tenancy_ocid
            or config["region"] != assignment.home_region
        ):
            raise ValueError("OCI_TERMINATION_SIGNER_MISMATCH")
        client = configure_write_transport(
            oci.tenant_manager_control_plane.OrganizationClient(
                config,
                signer=signer,
                timeout=(5, 10),
                retry_strategy=oci.retry.NoneRetryStrategy(),
                log_requests=False,
                circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
            ),
            retry_guard=current_guard,
        )
        return client, current_guard

    # Reuse the termination signer and preserve the exact active operational accounts.
    def termination_users(self, assignment, prepare_writer):
        writer, guard = prepare_writer()
        proof, _ = self.source(self._configuration_signer(assignment))
        users = proof.required_users
        from otm.tenancies.recovery_password import current_head
        from otm.tenancies.recovery_password_records import location_of
        from otm.tenancies.recovery_replacement_records import read_recovery_replacement

        recovery = users.recovery
        with self.engine.connect() as connection:
            head = current_head(connection, self.workspace, assignment.tenancy_id)
            if head is not None:
                target = location_of(head).target
                if target.binding_generation > 1:
                    verified = read_recovery_replacement(connection, target)
                    if verified.plan.registration_id != proof.operation_id:
                        raise ValueError("OCI_TERMINATION_USER_SCOPE_CHANGED")
                    recovery = target
        config = dict(writer.base_client.config)
        if (
            config["tenancy"] != users.tenancy_ocid
            or config["region"] != assignment.home_region
            or config["user"] != users.automation.provider_ocid
        ):
            raise ValueError("OCI_TERMINATION_USER_SCOPE_CHANGED")
        options = dict(
            signer=writer.base_client.signer,
            timeout=(5, 10),
            retry_strategy=oci.retry.NoneRetryStrategy(),
            log_requests=False,
            circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
        )

        # Only the provider's validated child domain URL may select a SCIM endpoint.
        def domain_client(url):
            return configure_write_transport(
                oci.identity_domains.IdentityDomainsClient(config, service_endpoint=url, **options)
            )

        return OciTerminationUsers(
            assignment.tenancy_ocid,
            oci.identity.IdentityClient(config, **options),
            domain_client,
            tuple(
                (users.domain_ocid, user.scim_resource_id, user.provider_ocid)
                for user in (users.automation, recovery)
            ),
            guard,
        )

    # Materialize the read-only observer for the frozen assignment and its effective values.
    def configuration_observations(self, assignment, guard):
        return self.observe_assigned_baseline(
            self._configuration_signer(assignment),
            assignment.baseline_id,
            guard,
            assignment=assignment,
        )

    # Reuse sealed child bindings and current signer without probing unrelated resources.
    def budget_client(self, target, guard):
        writer, bindings, current = self._baseline_writer(
            self._configuration_signer(target), target.baseline_id, guard
        )
        return (
            writer,
            next(binding for binding in bindings if binding.logical_key == "budget"),
            current,
        )

    # Reuse child-native clients across changed objects while preserving each exact read boundary.
    def configuration_writer(self, target, baseline_id, guard):
        from otm.providers.read_backoff_oci import retry_refresh_read

        writer, bindings, current = self._baseline_writer(
            self._configuration_signer(target), baseline_id, guard, writing=True
        )
        retry_refresh_read(writer.verify_child, current)
        return writer, {binding.logical_key: binding for binding in bindings}, current

    # Authenticate the worker's exact immutable intent, connection and current checkpoint.
    def signing_context(self, connection, context):
        values = self.signing_worker.locked(connection, context.operation_id)
        if values is None or not self.signing_worker.current(connection, values):
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        row, frozen, _, _ = values
        step = (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == context.operation_id,
                    operation_step.c.step_key == context.step_key,
                )
            )
            .mappings()
            .one()
        )
        if (
            row["state"] != "running"
            or context.workspace_id != self.workspace
            or step["current_attempt_id"] != context.attempt_id
            or step["execution_generation"] != context.execution_generation
            or step["intent_revision"] != context.intent_revision
            or row["current_intent_revision"] != context.intent_revision
            or frozen.intent.connection_id != context.connection_id
            or frozen.intent.connection_revision != context.connection_revision
        ):
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == context.operation_id,
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.kind == "signing_key_outcome",
                    audit_event.c.contract_version == "signer-1",
                )
            )
            .mappings()
            .one()
        )
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["data"] != step["last_outcome"]
            or event["actor_subject"] != "otm-worker:signing-key"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "signing-key"}
        ):
            raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
        checkpoint = SigningKeyEvidence.model_validate_json(
            json.dumps(step["last_outcome"])
        ).checkpoint
        return values, checkpoint

    # Every signing read may use only an unexpired version authenticated by this exact attempt.
    def authorize_signing_read(self, context, version):
        with self.engine.begin() as connection:
            values, checkpoint = self.signing_context(connection, context)
            old = values[1].intent.old
            allowed = [old.version]
            if checkpoint is not None and checkpoint.candidate is not None:
                allowed.append(checkpoint.candidate)
            if version not in allowed:
                raise ValueError("OCI_SIGNING_VERSION_CHANGED")
            now = self.clock()
            if (
                now < version.material_created_at
                or now >= version.material_created_at + MAXIMUM_AGE
                or version == old.version
                and now >= old.retire_at
            ):
                raise ValueError("OCI_SIGNING_CREDENTIAL_EXPIRED")

    # Neither discovery retries nor client construction can select a different version or region.
    def signing_clients(self, material, context, *, read_guard=None, candidate_auth_pending=False):
        self.authorize_signing_read(context, material.version)
        proof, _ = self.source(material.version.target)
        options = {"read_guard": read_guard} if read_guard is not None else {}
        if candidate_auth_pending:
            with self.engine.begin() as connection:
                _, checkpoint = self.signing_context(connection, context)
                if (
                    checkpoint is None
                    or checkpoint.candidate != material.version
                    or checkpoint.uploaded is None
                    or checkpoint.phase not in {"verify", "activate", "retire"}
                ):
                    raise ValueError("OCI_SIGNING_CANDIDATE_CHANGED")
            options["candidate_auth_pending"] = True
        users = self.clients(material, proof, **options)
        return users, proof.signer.request, (proof.signer.group, proof.signer.role)

    # Retirement needs native IAM only; sealed discovery already supplies region and principal.
    # Construction sends no request and never selects the previous key or a parent signer.
    def signing_native_client(self, material, context):
        self.authorize_signing_read(context, material.version)
        proof, _ = self.source(material.version.target)
        config, signer = self.client_identity(material, proof)
        identity = configure_write_transport(
            oci.identity.IdentityClient(
                config,
                signer=signer,
                timeout=(2, 3),
                retry_strategy=oci.retry.NoneRetryStrategy(),
                log_requests=False,
                circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
            ),
            retry_guard=lambda: self.authorize_signing_read(context, material.version),
        )
        return identity, proof.signer.group.subject

    # Follow the exact finished predecessor; its old key is the version that can be deprecated.
    # The checkpoint is committed only after Vault preflight, and a replay only reads metadata.
    def cleanup_signing_version(self, state, context, checkpoint):
        old = state.old.version
        current = state.candidate
        self.authorize_signing_read(context, current)
        if old.generation == 1:
            return state
        try:
            retired = self.retired_signing_version(state)
            retired_ref = self.signing.reference(retired)
            current_ref = self.signing.reference(current)
            old_ref = self.signing.reference(old)
        except Exception:
            return state.model_copy(update={"vault_cleanup_result": "unverified"})
        guard = self.signing.guard_reads(context, current)

        # Retain the one-send claim even if the process dies before the provider acknowledges it.
        def before_send():
            nonlocal state
            state = state.model_copy(update={"vault_cleanup_dispatched": True})
            if not checkpoint(state):
                raise ValueError("OCI_SIGNING_AUTHORITY_CHANGED")
            self.authorize_signing_read(context, current)

        try:
            self.vault.schedule_retired_version(
                retired_ref,
                old_ref,
                current_ref,
                read_guard=guard,
                before_send=None if state.vault_cleanup_dispatched else before_send,
            )
        except Exception as error:
            # Cleanup may use the existing queue only while its bounded wait fits the old deadline.
            # The key rotation itself has already passed independent retirement verification.
            retryable = isinstance(error, SigningPropagationPending) or signing_propagation_failure(
                error
            )
            if (
                retryable
                and state.propagation_attempts < 6
                and self.clock() + timedelta(seconds=120) < state.old.retire_at
            ):
                raise SigningPropagationPending() from None
            return state.model_copy(update={"vault_cleanup_result": "unverified"})
        return state.model_copy(update={"vault_cleanup_result": "scheduled"})

    # Verify the exact sealed successful predecessor from the completed operation step.
    def retired_signing_version(self, state):
        old = state.old.version
        with self.engine.connect() as connection:
            source = (
                connection.execute(
                    select(audit_event)
                    .join(
                        operation_step,
                        audit_event.c.id == operation_step.c.evidence_event_id,
                    )
                    .join(operation, operation_step.c.operation_id == operation.c.id)
                    .where(
                        audit_event.c.workspace_id == self.workspace,
                        operation.c.workspace_id == self.workspace,
                        operation_step.c.workspace_id == self.workspace,
                        operation.c.id == old.created_operation_id,
                        audit_event.c.operation_id == old.created_operation_id,
                        operation.c.kind == "signing_key",
                        operation.c.state == "succeeded",
                        audit_event.c.kind == "signing_key_outcome",
                        audit_event.c.actor_subject == "otm-worker:signing-key",
                    )
                )
                .mappings()
                .one()
            )
        if canonical_hash(source["data"]) != source["data_hash"]:
            raise ValueError("OCI_SIGNING_CLEANUP_RECEIPT_CHANGED")
        evidence = SigningKeyEvidence.model_validate_json(json.dumps(source["data"]))
        previous = evidence.checkpoint
        if (
            evidence.safe_code != "SIGNING_KEY_ROTATED"
            or evidence.operation_id != old.created_operation_id
            or evidence.state != "verified"
            or evidence.current != state.old
            or previous is None
            or previous.phase != "complete"
            or previous.uploaded != state.old
            or previous.old.version.target != old.target
            or previous.old.version.credential_id != old.credential_id
            or previous.old.version.secret_reference != old.secret_reference
            or previous.old.version.generation + 1 != old.generation
        ):
            raise ValueError("OCI_SIGNING_CLEANUP_RECEIPT_CHANGED")
        return previous.old.version

    # Every mutation rechecks the action-specific committed dispatch flag immediately before send.
    def authorize_signing(self, context, version, action):
        with self.engine.begin() as connection:
            _, checkpoint = self.signing_context(connection, context)
            if checkpoint is None:
                return False
            if action in {"stage", "upload"} and self.clock() >= checkpoint.old.retire_at:
                return False
            if action == "stage":
                return (
                    checkpoint.phase == "stage"
                    and checkpoint.stage_dispatched
                    and version == checkpoint.old.version
                )
            if action == "upload":
                return (
                    checkpoint.phase == "upload"
                    and checkpoint.upload_dispatched
                    and version == checkpoint.candidate
                )
            if action == "promote":
                return (
                    checkpoint.phase == "activate"
                    and checkpoint.promote_dispatched
                    and checkpoint.uploaded is not None
                    and version == checkpoint.candidate
                    and self.clock() < checkpoint.old.retire_at
                )
            if action == "retire":
                return (
                    checkpoint.phase == "retire"
                    and checkpoint.retire_dispatched
                    and version == checkpoint.old.version
                )
            return False

    # Password machine authority is system-owned and independent of the requesting human session.
    def password_context(self, connection, context, location):
        values = self.password_worker.locked(connection, context.operation_id)
        if (
            values is None
            or values[0]["state"] != "running"
            or values[1].intent.location != location
            or not self.password_worker.current(
                connection, values[0], values[1].intent, values[2], values[3]
            )
            or not self.password_worker.same_context(
                connection, values[0], values[1].intent, context.attempt_id
            )
            or self.password_worker.context(
                connection, values[1].intent, context.operation_id, context.attempt_id
            )
            != context
        ):
            raise ValueError("OCI_RECOVERY_AUTHORITY_CHANGED")
        return values

    # A current exact machine credential is selected by DB version, never by Vault CURRENT.
    def password_users(self, target, context, *, read_guard=None):
        proof, head = self.source(target)
        if head["state"] != "usable":
            raise ValueError("OCI_SIGNING_ROTATION_IN_PROGRESS")
        key = current_key(head)
        if key is None or self.clock() >= key.retire_at:
            raise ValueError("OCI_SIGNING_CREDENTIAL_EXPIRED")
        options = {}
        if read_guard is not None:
            # Both the password attempt and its independently selected machine signer must match.
            def guard():
                read_guard()
                exact, current = self.source(target)
                if (
                    exact != proof
                    or current["state"] != "usable"
                    or current_key(current) != key
                    or self.clock() >= key.retire_at
                ):
                    raise ValueError("OCI_RECOVERY_SIGNER_CHANGED")

            options["read_guard"] = guard
        material = self.signing.material(key.version, **options)
        if read_guard is not None:
            options["stable_scope"] = True
        users = self.clients(material, proof, **options)
        subject = (
            self.password_replacement(target).result.subject
            if target.binding_generation > 1
            else proof.recovery.subject
        )
        return users, subject

    # The provider invokes this after its own immutable candidate/target checks and preflight.
    def authorize_password(self, context, location):
        with self.engine.begin() as connection:
            self.password_context(connection, context, location)
        return True

    # The original CURRENT locator is part of the immutable rotation intent, not a later guess.
    def expected_password_current(self, context, location):
        with self.engine.begin() as connection:
            return self.password_context(connection, context, location)[1].intent.expected_current

    # Persist each nonsecret installation receipt before another provider read can fail.
    def record_password_installation(self, context, version, receipt):
        from otm.tenancies.password_receipts_oci import record_installation

        return record_installation(self, context, version, receipt)

    # Verification reads an authenticated worker receipt; a projection alone cannot prove a PUT.
    def read_password_installation(self, context, version):
        from otm.tenancies.password_receipts_oci import read_installation

        return read_installation(self, context, version)

    # Stage/promotion context comes from the existing claim, not a caller-supplied attempt token.
    def authorize_password_custody(self, location, identifier, action):
        from otm.providers.required_user_contracts import RequiredUserReadContext

        if action not in {"stage", "promote"}:
            return False
        with self.engine.begin() as connection:
            step = (
                connection.execute(
                    select(operation_step).where(
                        operation_step.c.workspace_id == self.workspace,
                        operation_step.c.operation_id == identifier,
                        operation_step.c.command_kind == "recovery_password",
                        operation_step.c.state == "running",
                        operation_step.c.effect_knowledge == "unknown",
                    )
                )
                .mappings()
                .one()
            )
            context = RequiredUserReadContext.model_validate_json(
                json.dumps(step["inputs"]["machine_context"])
            )
            self.password_context(connection, context, location)
            if action == "promote":
                from otm.tenancies.password_receipts_oci import installation_event

                version = PasswordVersion.model_validate_json(
                    json.dumps(step["inputs"]["candidate"])
                )
                receipt = installation_event(connection, self.workspace, context, version, step)
                if (
                    receipt is None
                    or receipt.revision is None
                    or receipt.password_set_at is None
                    or version.location != location
                    or version.operation_id != identifier
                ):
                    return False
        return True
