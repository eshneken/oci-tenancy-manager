"""Finalize the approved existing child only after managed access and exact cleanup are verified."""

import json
from datetime import timedelta

from sqlalchemy import select, text, update

from otm.operations.contracts import ActorIdentity, canonical_hash
from otm.operations.responsibility import approval_actor_matches
from otm.providers.import_access_oci import observe_import_access
from otm.providers.onboarding_access_oci import ChildAccessWriter
from otm.providers.onboarding_baseline_oci import ChildBaselineScope
from otm.providers.onboarding_console_oci import ChildConsoleWriter
from otm.providers.onboarding_password_oci import read_accepted_recovery_installation
from otm.providers.onboarding_retirement_oci import (
    ChildRetirementWriter,
    retained_activation,
    retirement_keys,
)
from otm.providers.onboarding_signer_oci import inspect_automation_signer
from otm.providers.read_backoff_oci import retry_read
from otm.providers.verification_reads_oci import invalidate_verification, verification_users
from otm.storage.enqueue import SIGNING_KEY_TASK, workspace_queue
from otm.storage.tables import (
    audit_event,
    managed_object_binding,
    operation,
    operation_step,
    org_person,
    org_workspace,
    recovery_credential,
    signing_credential,
    tenancy,
    tenancy_membership,
    user_presence_connection,
)
from otm.tenancies import import_adoption
from otm.tenancies.finalization_oci_contracts import OciFinalizationEvidence
from otm.tenancies.management_registration_oci import (
    existing_management,
    management_target,
    register_child_management,
)
from otm.tenancies.onboarding import load_intent
from otm.tenancies.onboarding_contracts import OnboardingCommand, OnboardingEvidence
from otm.tenancies.recovery_password_records import location_of, version_of
from otm.tenancies.retirement_oci import retire_child_access
from otm.tenancies.setup_oci import RetirementReadinessExpired
from otm.tenancies.setup_oci_policy import approved_context
from otm.tenancies.signer_oci import OciAutomationSigner
from otm.tenancies.signing_key_records import current_key


# All readiness and cleanup stages derive the same target set from authenticated setup evidence.
def cleanup_keys(handoff, facts):
    owner = facts.get("oci:user:owner")
    return retirement_keys(handoff, (owner.receipt,) if owner else ())


# Historical success comes from the protected worker receipt committed with registry activation.
# Later owner transfers, credential rotations or profile changes cannot erase that history.
def completed_finalization(steps, connection, row, intent):
    # This reader also serves API read-only snapshots; it must never take row write locks.
    def historical_step(key):
        return (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.workspace_id == steps.workspace,
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.step_key == key,
                )
            )
            .mappings()
            .one_or_none()
        )

    step = historical_step("retire_temporary")
    if (
        step is None
        or step["state"] != "verified"
        or step["contract_version"] != "oci-finalization-1"
        or step["command_kind"] != "onboarding"
        or step["intent_event_id"] != row["current_intent_event_id"]
        or step["intent_revision"] != row["current_intent_revision"]
    ):
        raise ValueError("OCI_COMPLETION_EVIDENCE_REQUIRED")
    event = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == steps.workspace,
                audit_event.c.operation_id == row["id"],
                audit_event.c.id == step["evidence_event_id"],
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == "oci-finalization-1",
            )
        )
        .mappings()
        .one()
    )
    proof = OciFinalizationEvidence.model_validate_json(json.dumps(event["data"]))
    registered = existing_management(connection, steps.workspace, row["id"])
    if (
        canonical_hash(event["data"]) != event["data_hash"]
        or event["actor_subject"] != "otm-worker:oci-onboarding"
        or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
        or event["data"] != step["last_outcome"]
        or proof.safe_code != "OCI_SETUP_COMPLETED"
        or proof.operation_id != row["id"]
        or proof.intent_event_id != row["current_intent_event_id"]
        or proof.tenancy_id != intent.pending_tenancy_id
        or registered is None
        or proof.registration_event_id != registered[1]
        or registered[0].tenancy_id != proof.tenancy_id
        or registered[0].intent_event_id != proof.intent_event_id
    ):
        raise ValueError("OCI_COMPLETION_EVIDENCE_CHANGED")
    first_step = historical_step("oci:retire:bootstrap_key")
    if first_step is None:
        raise ValueError("OCI_COMPLETION_RETIREMENT_CHANGED")
    first = steps.evidence(connection, first_step)
    inputs = first.plan.inputs
    keys = retirement_keys(inputs.handoff, inputs.protected)
    if proof.retirement_checks != keys:
        raise ValueError("OCI_COMPLETION_RETIREMENT_CHANGED")
    for name, identifier in zip(keys, proof.retirement_event_ids, strict=True):
        retired = historical_step("oci:retire:" + name)
        if (
            retired is None
            or retired["state"] != "verified"
            or retired["effect_knowledge"] != "known"
            or retired["evidence_event_id"] != identifier
        ):
            raise ValueError("OCI_COMPLETION_RETIREMENT_CHANGED")
        accepted = first if name == "bootstrap_key" else steps.evidence(connection, retired)
        if (
            accepted.safe_code != "OCI_SETUP_VERIFIED"
            or accepted.plan.step_key != "oci:retire:" + name
            or accepted.plan.scope != registered[0].signer.subject.scope
            or accepted.plan.inputs.handoff.child != registered[0].signer.child
            or accepted.plan.inputs.handoff != inputs.handoff
            or accepted.plan.inputs.protected != inputs.protected
        ):
            raise ValueError("OCI_COMPLETION_RETIREMENT_CHANGED")
    return proof


# Final confirmation is an authenticated existing-UI action, separate from successful cleanup.
def finalization_consent(steps, connection, row, intent):
    approval, handoff = approved_context(connection, steps.workspace, row, intent)
    step = steps._step(connection, row["id"], "retire_temporary")
    if step is None or not approval.cleanup_confirmed:
        raise ValueError("OCI_FINALIZATION_CONSENT_REQUIRED")
    event = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == steps.workspace,
                audit_event.c.operation_id == row["id"],
                audit_event.c.id == step["evidence_event_id"],
                audit_event.c.kind == "onboarding_action",
                audit_event.c.contract_version == "onboarding-1",
            )
        )
        .mappings()
        .one()
    )
    proof = OnboardingEvidence.model_validate_json(json.dumps(event["data"]))
    actor = ActorIdentity.model_validate(event["actor_snapshot"])
    command = OnboardingCommand.model_validate_json(json.dumps(step["inputs"]["command"]))
    if (
        canonical_hash(event["data"]) != event["data_hash"]
        or event["actor_subject"] != actor.key
        or not approval_actor_matches(connection, row, actor, command.revision)
        or proof.step != "retire_temporary"
        or proof.outcome != "accepted"
        or proof.safe_code != "ONBOARDING_ACCEPTED"
        or proof.request_hash != canonical_hash(command.model_dump(mode="json"))
        or command.action != "finalize_setup"
        or command.confirm_cleanup is not True
        or proof.client_request_key != command.client_request_key
        or step["intent_event_id"] != row["current_intent_event_id"]
        or step["intent_revision"] != row["current_intent_revision"]
        or step["inputs"]["tenancy_ocid"] != handoff.scope.tenancy_ocid
        or step["inputs"]["baseline_id"] != str(intent.baseline.id)
    ):
        raise ValueError("OCI_FINALIZATION_CONSENT_CHANGED")
    return handoff


# This is the final phase of the existing creation worker, not a separate job or management table.
class OciChildFinalization:
    # Reconstruct the exact database-selected permanent key with the scoped baseline factory.
    def __init__(self, runtime, baseline_factory, signing_enqueuer):
        self.runtime, self.steps, self.baseline_factory = runtime, runtime.steps, baseline_factory
        self.authority, self.engine = self.steps.authority, self.steps.engine
        self.signing_enqueuer = signing_enqueuer
        self.selected_hash = self.ready_event_id = None
        self.baseline_anchor = None
        self.baseline_checked_at = self.baseline_event_id = None

    # Current exact-child final consent and immutable setup evidence precede credential reads.
    def qualified_context(self, connection, row):
        intent = self.authority._intent(connection, row, writing=False)
        handoff = finalization_consent(self.steps, connection, row, intent)
        return intent, handoff

    # Reauthenticate setup projections; historical login checks never grant readiness.
    def facts(self, connection, row):
        intent, handoff = self.qualified_context(connection, row)
        facts = {}
        for step in connection.execute(
            select(operation_step).where(
                operation_step.c.workspace_id == self.steps.workspace,
                operation_step.c.operation_id == row["id"],
                operation_step.c.contract_version == "oci-setup-1",
            )
        ).mappings():
            proof = self.steps.evidence(connection, step)
            if (
                proof.safe_code == "OCI_SETUP_NOT_REQUIRED"
                and step["step_key"] == "oci:verify_recovery"
            ):
                continue
            if step["step_key"].startswith("oci:retire:"):
                continue
            if (
                proof.safe_code != "OCI_SETUP_VERIFIED"
                or step["state"] != "verified"
                or step["effect_knowledge"] != "known"
            ):
                raise ValueError("OCI_FINALIZATION_SETUP_INCOMPLETE")
            self.steps.authorize(connection, row, proof.plan, writing=False)
            facts[step["step_key"]] = proof
        if import_adoption.enabled(intent):
            approval, _ = approved_context(connection, self.steps.workspace, row, intent)
            facts["import_manifest"] = approval.import_manifest
        return intent, handoff, facts

    # Pin the caller's original locked selection, never a second independently selected signer.
    # This guard is read-only; full registry validation also runs before publishing readiness.
    def read_guard(self, row, selected, consent, *, registered=True, deadline=None):
        row = dict(row)
        identifier = row["id"]

        # Reject another read after its deadline or a selected intent, key or consent change.
        def current():
            with self.engine.begin() as connection:
                actual = self.authority._locked(connection, identifier)
                if (
                    actual["revision"] != row["revision"]
                    or actual["state"] != row["state"]
                    or actual["current_intent_event_id"] != row["current_intent_event_id"]
                    or deadline is not None
                    and self.authority.clock() > deadline
                ):
                    raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
                current_consent = self.steps._step(connection, identifier, "retire_temporary")
                if current_consent is None or current_consent["evidence_event_id"] != consent:
                    raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
                self.qualified_context(connection, actual)
                if registered:
                    # Reads cannot delete anything. Fence live authority and the exact key here;
                    # reauthenticate the complete setup/registry graph at READY publication and
                    # every destructive gate instead of repeating it around each network read.
                    signing = (
                        connection.execute(
                            select(signing_credential).where(
                                signing_credential.c.workspace_id == self.steps.workspace,
                                signing_credential.c.id == selected.version.credential_id,
                                signing_credential.c.source_operation_id == identifier,
                                signing_credential.c.state == "usable",
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if (
                        signing is None
                        or signing["state"] != "usable"
                        or signing["source_operation_id"] != identifier
                        or self.authority.clock() >= selected.retire_at
                    ):
                        raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
                    current_selection = current_key(signing)
                else:
                    current_selection = OciAutomationSigner(self.steps).selection(
                        connection, actual
                    )
                if (
                    current_selection != selected
                    or deadline is not None
                    and self.authority.clock() > deadline
                ):
                    raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")

        return current

    # Fresh reads use only the permanent signer and preserve the installed recovery password.
    def provider_checks(
        self,
        users,
        intent,
        handoff,
        facts,
        *,
        managed_key=None,
        material=None,
        verify_baseline=True,
        read_guard=None,
    ):
        # Small groups own retries; semantic propagation evicts pass-local cached metadata.
        def read(check):
            return (
                retry_read(
                    check,
                    guard=read_guard,
                    on_retry=lambda detail: invalidate_verification(users, detail),
                )
                if read_guard is not None
                else check()
            )

        users = verification_users(users)
        purposes = (
            ("automation", "recovery")
            if "import_manifest" in facts
            else ("automation", "recovery", "owner")
        )
        for purpose in purposes:
            proof = facts["oci:user:" + purpose]
            if purpose == "owner" and proof.receipt.adopted is True:
                from otm.providers.activation_owner_oci import activation_subject

                if (
                    not retained_activation(handoff, proof.receipt)
                    or activation_subject(users, proof.plan.inputs.request, handoff, read_guard)
                    != proof.receipt
                ):
                    raise ValueError("OCI_ACTIVATION_OWNER_CHANGED")
                access = ChildAccessWriter(users, read_guard=read_guard)
                access.read_administrator_assignments(
                    proof.receipt,
                    tuple(facts[f"oci:access:owner:{kind}"].receipt for kind in ("group", "role")),
                )
                continue
            read(lambda proof=proof: users.inspect(proof.receipt, proof.plan.inputs.request))
            access = ChildAccessWriter(users)
            for kind in ("group", "role"):
                grant = facts[f"oci:access:{purpose}:{kind}"]
                read(
                    lambda grant=grant, access=access: access.read(
                        grant.receipt, grant.plan.inputs.request
                    )
                )
        if managed_key is not None:
            original = facts["oci:access:automation:key"]
            material = material or read(lambda: self.runtime.signing.material(managed_key.version))
            if material.version != managed_key.version:
                raise ValueError("OCI_FINALIZATION_SIGNER_CHANGED")
            selected = original.receipt.model_copy(
                update={
                    "fingerprint": managed_key.version.fingerprint,
                    "provider_id": managed_key.provider_key_id,
                    "uploaded_at": managed_key.uploaded_at,
                }
            )
            read(
                lambda: ChildAccessWriter(users).read(
                    selected,
                    original.plan.inputs.request,
                    public_pem=material.public_pem.get_secret_value(),
                )
            )
            keys = read(
                lambda: ChildAccessWriter(users)._keys(managed_key.version.target.provider_ocid)
            )
            if len(keys) != 1 or keys[0].fingerprint != managed_key.version.fingerprint:
                raise ValueError("OCI_AUTOMATION_KEY_INVENTORY_CHANGED")
        password = facts["oci:set_recovery_password"]
        read(
            lambda: read_accepted_recovery_installation(
                users, password.receipt, password.plan.inputs.user, self.runtime.vault
            )
        )
        desired = self.runtime.settings_loader().recovery_console
        if desired is None or desired.fingerprint != intent.recovery_console_fingerprint:
            raise ValueError("OCI_CONSOLE_POLICY_CHANGED")
        console = ChildConsoleWriter(
            users,
            password.receipt.subject,
            desired,
            administrator_targets=handoff.administrator_targets,
            environment=intent.oci_resource_environment,
            ownerless=facts["oci:console:group"].plan.inputs.ownerless,
            temporary_owner=handoff.bootstrap_scim_id,
        )
        policy = facts["oci:console:policy"]
        read(
            lambda: console.applied(
                policy.receipt,
                policy.plan.inputs.snapshot,
                {k: facts["oci:console:" + k].receipt for k in console.keys},
            )
        )
        baseline = self.baseline_writer(users, intent, handoff)
        if verify_baseline:
            baseline.read_many(
                tuple(
                    facts["oci:baseline:" + canonical_hash(key)].receipt for key in baseline.keys()
                ),
                **({"read_guard": read_guard} if read_guard is not None else {}),
            )
        else:
            # Access refresh always rechecks the actual IAM policy and child linkage.
            read(lambda: baseline.read(facts["oci:baseline:" + canonical_hash("policy")].receipt))
        return baseline.keys()

    # Recheck all frozen human grants independently with the permanent signer.
    def verify_import_accounts(self, users, intent, handoff, facts, guard):
        manifest = facts.get("import_manifest")
        if manifest is not None:
            protected = tuple(
                facts["oci:user:" + p].receipt.user_ocid for p in ("automation", "recovery")
            )
            baseline = self.baseline_writer(users, intent, handoff)
            policy = facts["oci:baseline:" + canonical_hash("policy")].receipt
            if (
                observe_import_access(
                    users,
                    handoff,
                    guard,
                    protected=protected,
                    baseline_policy=(policy, baseline.marker("policy")),
                    reviewed=manifest.inventory,
                )
                != manifest.inventory
            ):
                raise ValueError("IMPORT_INVENTORY_CHANGED")

    # Both observation phases use the same frozen recipe, child, environment and billing scope.
    def baseline_writer(self, users, intent, handoff):
        scope = ChildBaselineScope(
            parent_tenancy_ocid=handoff.scope.parent_tenancy_ocid,
            tenancy_ocid=handoff.scope.tenancy_ocid,
            environment=intent.oci_resource_environment,
            billing_currency=intent.oci_billing_currency,
        )
        return self.baseline_factory(users, scope, intent.baseline)

    # Observe the complete baseline within its own bound; fresh access is established afterward.
    def observe_baseline(self, users, intent, handoff, facts, guard):
        baseline = self.baseline_writer(users, intent, handoff)
        baseline.read_many(
            tuple(facts["oci:baseline:" + canonical_hash(key)].receipt for key in baseline.keys()),
            read_guard=guard,
        )
        return baseline.keys()

    # The run-local baseline observation cannot migrate across consent, recipe, child or signer.
    # Source events are reauthenticated by registered/facts; a new run starts without this proof.
    def baseline_context(self, row, intent, proof, event, key, consent):
        return canonical_hash(
            {
                "operation": str(row["id"]),
                "intent": str(row["current_intent_event_id"]),
                "consent": str(consent),
                "registration": str(event),
                "child": str(proof.tenancy_id),
                "baseline": intent.baseline.model_dump(mode="json"),
                "signer": key.model_dump(mode="json"),
            }
        )

    # Registry replay is not readiness: exact rows, unchanged recovery and queue ownership
    # are rechecked together under the existing workspace/operation lock order.
    def registered(self, connection, row):
        intent, handoff, facts = self.facts(connection, row)
        original = existing_management(connection, self.steps.workspace, row["id"])
        if original is None:
            raise ValueError("OCI_MANAGEMENT_REGISTRATION_REQUIRED")
        proof, event = original
        child = (
            connection.execute(
                select(tenancy)
                .where(
                    tenancy.c.workspace_id == self.steps.workspace,
                    tenancy.c.id == proof.tenancy_id,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        member = (
            connection.execute(
                select(tenancy_membership)
                .where(
                    tenancy_membership.c.workspace_id == self.steps.workspace,
                    tenancy_membership.c.id == intent.pending_association_id,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        person = (
            connection.execute(
                select(org_person)
                .where(
                    org_person.c.workspace_id == self.steps.workspace,
                    org_person.c.id == intent.target.person_id,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        signing = (
            connection.execute(
                select(signing_credential)
                .where(
                    signing_credential.c.workspace_id == self.steps.workspace,
                    signing_credential.c.tenancy_id == proof.tenancy_id,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        password = (
            connection.execute(
                select(recovery_credential)
                .where(
                    recovery_credential.c.workspace_id == self.steps.workspace,
                    recovery_credential.c.tenancy_id == proof.tenancy_id,
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        key = current_key(signing)
        location = location_of(password)
        current_password = version_of(connection, password, password["current_version_id"])
        selected_connection = (
            connection.execute(
                select(user_presence_connection).where(
                    user_presence_connection.c.workspace_id == self.steps.workspace,
                    user_presence_connection.c.id == proof.connection_id,
                    user_presence_connection.c.tenancy_id == proof.tenancy_id,
                    user_presence_connection.c.state == "active",
                    user_presence_connection.c.provider_mode == "oci",
                    user_presence_connection.c.contract_version == "oci-managed-connection-1",
                    user_presence_connection.c.source_evidence_event_id == event,
                    user_presence_connection.c.created_operation_id == row["id"],
                )
            )
            .mappings()
            .one()
        )
        bindings = (
            connection.execute(
                select(managed_object_binding).where(
                    managed_object_binding.c.workspace_id == self.steps.workspace,
                    managed_object_binding.c.tenancy_id == proof.tenancy_id,
                    managed_object_binding.c.state == "active",
                    managed_object_binding.c.source_evidence_event_id == event,
                )
            )
            .mappings()
            .all()
        )
        signing_operation = (
            connection.execute(
                select(operation).where(
                    operation.c.workspace_id == self.steps.workspace,
                    operation.c.id == signing["rotation_operation_id"],
                    operation.c.kind == "signing_key",
                    operation.c.state == "waiting",
                    operation.c.wait_reason == "signing_rotation_due",
                )
            )
            .mappings()
            .one()
        )
        from otm.operations.contracts import IntentEventData

        scheduled_source = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.steps.workspace,
                    audit_event.c.id == signing_operation["current_intent_event_id"],
                    audit_event.c.operation_id == signing_operation["id"],
                    audit_event.c.kind == "operation_intent",
                )
            )
            .mappings()
            .one()
        )
        scheduled = IntentEventData.model_validate_json(json.dumps(scheduled_source["data"])).intent
        if (
            child["id"] != intent.pending_tenancy_id
            or child["provider_mode"] != "oci"
            or child["status"] != "pending"
            or child["operation_id"] != row["id"]
            or child["tenancy_ocid"] != handoff.scope.tenancy_ocid
            or child["parent_tenancy_ocid"] != handoff.scope.parent_tenancy_ocid
            or child["organization_id"] != handoff.child.organization_id
            or child["baseline_version_id"] != intent.baseline.id
            or member["status"] != "pending"
            or member["tenancy_id"] != child["id"]
            or member["person_id"] != intent.target.person_id
            or member["operation_id"] != row["id"]
            or ("import_manifest" not in facts and member["user_ocid"] is not None)
            or member["role"] != "owner"
            or person["pending_operation_id"] != row["id"]
            or proof.intent_event_id != row["current_intent_event_id"]
            or signing["source_operation_id"] != row["id"]
            or signing["source_evidence_event_id"] != event
            or signing["connection_id"] != proof.connection_id
            or signing["state"] != "usable"
            or key is None
            or self.authority.clock() >= key.retire_at
            or key.version.target != management_target(proof, "automation")
            or password["source_operation_id"] != row["id"]
            or password["state"] != "usable"
            or password["generation"] != 1
            or password["exposure_generation"] != 0
            or password["rotation_due_at"] is not None
            or location.target != management_target(proof, "recovery")
            or location.secret_reference != proof.recovery.reference.secret_ocid
            or current_password.version != str(proof.recovery.reference.version_number)
            or current_password.operation_id != proof.operation_id
            or selected_connection["automation_binding_id"] != key.version.target.subject_binding_id
            or selected_connection["domain_binding_id"]
            != key.version.target.identity_domain_binding_id
            or len(bindings) != 3
            or {b["id"] for b in bindings}
            != {
                key.version.target.subject_binding_id,
                key.version.target.identity_domain_binding_id,
                location.target.subject_binding_id,
            }
            or any(b["generation"] != 1 or b["created_operation_id"] != row["id"] for b in bindings)
            or canonical_hash(scheduled_source["data"]) != scheduled_source["data_hash"]
            or scheduled.kind != "signing_key"
            or scheduled.phase != "rotation"
            or scheduled.old != key
            or scheduled.source_evidence_event_id != event
            or scheduled.connection_id != proof.connection_id
            or scheduled.policy_hash
            != canonical_hash(self.runtime.policy().policy.model_dump(mode="json"))
        ):
            raise ValueError("OCI_FINALIZATION_REGISTRY_CHANGED")
        jobs = connection.scalar(
            text(
                "SELECT count(*) FROM public.procrastinate_jobs WHERE "
                "task_name=:task AND queue_name=:queue AND status='todo' AND "
                "args->>'operation_id'=:identifier AND abort_requested=false"
            ),
            dict(
                task=SIGNING_KEY_TASK,
                queue=workspace_queue(self.steps.workspace),
                identifier=str(signing["rotation_operation_id"]),
            ),
        )
        if jobs != 1:
            raise ValueError("OCI_SIGNING_OBLIGATION_REQUIRED")
        return intent, handoff, facts, proof, event, key

    # New runs verify the baseline once; expired access evidence refreshes within the same bound
    # context. No temporary signer or cached mutation/readback client is selected here.
    def fresh(self, identifier):
        with self.engine.begin() as connection:
            row = dict(self.authority._locked(connection, identifier))
            intent, handoff, facts, proof, event, key = self.registered(connection, row)
            consent = self.steps._step(connection, identifier, "retire_temporary")[
                "evidence_event_id"
            ]
            retirement = {}
            bootstrap_user_step = self.steps._step(
                connection, identifier, "oci:retire:bootstrap_user"
            )
            # A proven no-send refusal leaves the user present, so its already-removed key still
            # needs the ordinary absence check. Only possible/accepted deletion suppresses it.
            bootstrap_user_started = (
                bootstrap_user_step is not None
                and bootstrap_user_step["effect_knowledge"] != "none"
            )
            for name in cleanup_keys(handoff, facts):
                step = self.steps._step(connection, identifier, "oci:retire:" + name)
                if step and step["state"] == "verified" and step["effect_knowledge"] == "known":
                    accepted = self.steps.evidence(connection, step)
                    self.steps.authorize(connection, row, accepted.plan, writing=False)
                    retirement[name] = accepted
        key_hash = canonical_hash(key.model_dump(mode="json"))
        if self.selected_hash is not None and self.selected_hash != key_hash:
            raise ValueError("OCI_FINALIZATION_SIGNER_CHANGED")
        observed_at = self.authority.clock()
        guard = self.read_guard(row, key, consent, deadline=observed_at + timedelta(seconds=120))
        material = retry_read(lambda: self.runtime.signing.material(key.version), guard=guard)
        users = retry_read(lambda: self.runtime.clients(material, proof), guard=guard)
        anchor = self.baseline_context(row, intent, proof, event, key, consent)
        if self.baseline_anchor is not None and self.baseline_anchor != anchor:
            raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
        if self.baseline_anchor is None:
            self.observe_baseline(users, intent, handoff, facts, guard)
            self.verify_import_accounts(users, intent, handoff, facts, guard)
            guard()
        # The access clock starts before access reads, never at their completion. Baseline age
        # remains explicit and cannot consume or extend the short destructive-access window.
        started = self.authority.clock()
        guard = self.read_guard(row, key, consent, deadline=started + timedelta(seconds=30))
        baseline = self.provider_checks(
            users,
            intent,
            handoff,
            facts,
            managed_key=key,
            material=material,
            verify_baseline=False,
            read_guard=guard,
        )
        checks = []
        writer = ChildRetirementWriter(users, self.runtime.vault, self.authority.clock)
        for name in cleanup_keys(handoff, facts):
            accepted = retirement.get(name)
            if accepted is None:
                continue
            if name == "bootstrap_key" and bootstrap_user_started:
                continue
            retry_read(
                lambda accepted=accepted: writer.absent(accepted.receipt, accepted.plan.inputs),
                guard=guard,
            )
            checks.append(name)
        if "bootstrap_user" in checks and "bootstrap_key" in retirement:
            checks.insert(0, "bootstrap_key")
        with self.engine.begin() as connection:
            current = self.authority._locked(connection, identifier)
            current_key_value = self.registered(connection, current)[-1]
            if (
                current["revision"] != row["revision"]
                or current_key_value != key
                or not started <= self.authority.clock() <= started + timedelta(seconds=30)
            ):
                raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
            ready = OciFinalizationEvidence(
                safe_code="OCI_FINALIZATION_READY",
                operation_id=identifier,
                intent_event_id=current["current_intent_event_id"],
                tenancy_id=proof.tenancy_id,
                operation_revision=current["revision"],
                checked_at=started,
                registration_event_id=event,
                signing_key_hash=key_hash,
                consent_event_id=consent,
                retirement_checks=tuple(checks),
                baseline_checked_at=self.baseline_checked_at or observed_at,
                baseline_event_id=self.baseline_event_id,
            )
            self.ready_event_id = self.authority._audit(connection, current, ready)
        self.selected_hash = key_hash
        self.baseline_anchor = anchor
        if self.baseline_event_id is None:
            self.baseline_event_id = self.ready_event_id
            self.baseline_checked_at = observed_at
        return users, handoff, facts, baseline

    # Read immutable READY provenance independently of the revision/age fences used by each caller.
    def readiness(self, connection, row, proof, event, key):
        saved = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.workspace_id == self.steps.workspace,
                    audit_event.c.operation_id == row["id"],
                    audit_event.c.id == self.ready_event_id,
                )
            )
            .mappings()
            .one()
        )
        ready = OciFinalizationEvidence.model_validate_json(json.dumps(saved["data"]))
        if not (
            canonical_hash(saved["data"]) == saved["data_hash"]
            and saved["actor_subject"] == "otm-worker:oci-onboarding"
            and saved["actor_snapshot"] == {"kind": "worker", "subject": "oci-onboarding"}
            and ready.safe_code == "OCI_FINALIZATION_READY"
            and ready.operation_id == row["id"]
            and ready.intent_event_id == row["current_intent_event_id"]
            and ready.tenancy_id == proof.tenancy_id
            and ready.registration_event_id == event
            and ready.consent_event_id
            == self.steps._step(connection, row["id"], "retire_temporary")["evidence_event_id"]
            and ready.signing_key_hash
            == self.selected_hash
            == canonical_hash(key.model_dump(mode="json"))
            and (
                self.baseline_event_id is None
                or ready.baseline_checked_at == self.baseline_checked_at
                and (
                    ready.baseline_event_id == self.baseline_event_id
                    or ready.baseline_event_id is None
                    and self.ready_event_id == self.baseline_event_id
                )
            )
        ):
            raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
        return ready

    # Only an authenticated claim/result pair can carry an observation to the next queued revision.
    # Carrying never extends checked_at. Historical/reconciled steps cannot invent an advancement.
    def carry_ready(self, identifier, plan, previous=None):
        reconcile = False
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            intent, _, _, proof, event, key = self.registered(connection, row)
            ready = self.readiness(connection, row, proof, event, key)
            self.authority._intent(connection, row, writing=True)
            step = self.steps._step(connection, identifier, plan.step_key)
            if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
                raise ValueError("OCI_TEMPORARY_RETIREMENT_UNVERIFIED")
            evidence = self.steps.evidence(connection, step)
            self.steps.authorize(connection, row, evidence.plan, writing=False)
            name = plan.inputs.logical_key
            if (
                evidence.plan != plan
                or evidence.safe_code != "OCI_SETUP_VERIFIED"
                or row["state"] != "queued"
                or row["wait_reason"] != "oci_finalize"
            ):
                raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
            if row["revision"] == ready.operation_revision:
                # A verified historical prefix needs no new effect. It need not be newly absent
                # when the following user deletion has an accepted receipt awaiting readback.
                if previous is None or previous["state"] != "verified":
                    raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
                return
            if row["effect_knowledge"] != "known":
                raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
            if previous is not None and row["revision"] == ready.operation_revision + 1:
                original = self.steps.evidence(connection, previous)
                reconcile = (
                    original.safe_code == "OCI_SETUP_RECEIPTED"
                    and original.receipt == evidence.receipt
                    and original.plan == evidence.plan
                    and original.operation_revision
                    == evidence.operation_revision
                    <= ready.operation_revision
                    and original.attempt_id == evidence.attempt_id
                    and row["stage"] == plan.step_key
                )
                if not reconcile:
                    raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
            elif (
                row["revision"] != ready.operation_revision + 2
                or evidence.operation_revision != ready.operation_revision + 1
                or row["stage"] != plan.step_key
                or tuple(ready.retirement_checks)
                != retirement_keys(plan.inputs.handoff, plan.inputs.protected)[
                    : retirement_keys(plan.inputs.handoff, plan.inputs.protected).index(name)
                ]
            ):
                raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
            if not reconcile:
                carried = ready.model_copy(
                    update={
                        "operation_revision": row["revision"],
                        "retirement_checks": (*ready.retirement_checks, name),
                        "baseline_event_id": self.baseline_event_id,
                    }
                )
                self.ready_event_id = self.authority._audit(connection, row, carried)
        if reconcile:
            # An acknowledged old attempt is read-only recovery, not a new claim/result pair.
            # Refresh access after the transaction instead of inventing a revision advancement.
            self.fresh(identifier)

    # Exact final absence/schedule reads remain uncached. Access refresh on expiry reuses only this
    # uninterrupted run's baseline observation; a restart or hold will reverify the full baseline.
    def finish_reads(self, identifier, users=None):
        with self.engine.begin() as connection:
            row = dict(self.authority._locked(connection, identifier))
            values = self.registered(connection, row)
            ready = self.readiness(connection, row, values[3], values[4], values[5])
            if (
                ready.retirement_checks != cleanup_keys(values[1], values[2])
                or ready.operation_revision != row["revision"]
            ):
                raise ValueError("OCI_TEMPORARY_RETIREMENT_UNVERIFIED")
        if "import_manifest" in values[2]:
            # The human inventory has its own read budget. Refresh the short readiness proof
            # afterward if this independent final check consumed its remaining window.
            guard = self.read_guard(
                row,
                values[5],
                ready.consent_event_id,
                deadline=self.authority.clock() + timedelta(seconds=60),
            )
            if users is None:
                material = retry_read(
                    lambda: self.runtime.signing.material(values[5].version), guard=guard
                )
                users = retry_read(lambda: self.runtime.clients(material, values[3]), guard=guard)
            self.verify_import_accounts(users, values[0], values[1], values[2], guard)
            guard()
        if self.authority.clock() > ready.checked_at + timedelta(seconds=30):
            self.fresh(identifier)
            return
        guard = self.read_guard(
            row,
            values[5],
            ready.consent_event_id,
            deadline=ready.checked_at + timedelta(seconds=30),
        )
        if users is None:
            material = retry_read(
                lambda: self.runtime.signing.material(values[5].version), guard=guard
            )
            users = retry_read(lambda: self.runtime.clients(material, values[3]), guard=guard)
        writer = ChildRetirementWriter(users, self.runtime.vault, self.authority.clock)
        for name in cleanup_keys(values[1], values[2])[1:]:
            with self.engine.begin() as connection:
                step = self.steps._step(connection, identifier, "oci:retire:" + name)
                if (
                    step is None
                    or step["state"] != "verified"
                    or step["effect_knowledge"] != "known"
                ):
                    raise ValueError("OCI_TEMPORARY_RETIREMENT_UNVERIFIED")
                evidence = self.steps.evidence(connection, step)
                self.steps.authorize(connection, row, evidence.plan, writing=False)
            retry_read(
                lambda evidence=evidence: writer.absent(evidence.receipt, evidence.plan.inputs),
                guard=guard,
            )
        if self.authority.clock() > ready.checked_at + timedelta(seconds=30):
            self.fresh(identifier)

    # The final pre-egress transaction rechecks the exact generation and a <=30-second readiness
    # event. A direct kernel caller or a key rotation during preflight cannot bypass this gate.
    def authorize_retirement(self, connection, row, intent, plan):
        if self.ready_event_id is None or self.selected_hash is None:
            return False
        _, _, _, proof, event, key = self.registered(connection, row)
        try:
            ready = self.readiness(connection, row, proof, event, key)
        except ValueError:
            return False
        now = self.authority.clock()
        if (
            row["state"] == "running"
            and row["stage"] == plan.step_key
            and row["revision"] == ready.operation_revision + 1
            and now > ready.checked_at + timedelta(seconds=30)
        ):
            raise RetirementReadinessExpired("OCI_RETIREMENT_READINESS_EXPIRED")
        return (
            ready.operation_revision <= row["revision"] <= ready.operation_revision + 1
            and ready.checked_at <= now <= ready.checked_at + timedelta(seconds=30)
        )

    # Existing setup sources first qualify registration; all deletions then use current management.
    # Exceptions retain the exact uncertain step and temporary accounts not yet removed.
    def run(self, identifier):
        self.baseline_anchor = None
        self.baseline_checked_at = self.baseline_event_id = None
        try:
            return self._run(identifier)
        finally:
            self.baseline_anchor = None
            self.baseline_checked_at = self.baseline_event_id = None
            self.ready_event_id = self.selected_hash = None

    # Run-local proof state is never recovered by inventing a new audit result after a human hold.
    def _run(self, identifier):
        self.ready_event_id = self.selected_hash = None
        with self.engine.begin() as connection:
            row = dict(self.authority._locked(connection, identifier))
            if row["state"] == "succeeded":
                completed_finalization(
                    self.steps,
                    connection,
                    row,
                    load_intent(connection, row, onboarding_only=False).intent,
                )
                return True
            if row["wait_reason"] != "oci_finalize":
                return False
            intent, handoff, facts = self.facts(connection, row)
            original = existing_management(connection, self.steps.workspace, identifier)
            selection = (
                OciAutomationSigner(self.steps).selection(connection, row)
                if original is None
                else None
            )
            consent = self.steps._step(connection, identifier, "retire_temporary")[
                "evidence_event_id"
            ]
        if selection is not None:
            candidate = selection[0]
            guard = self.read_guard(row, selection, consent, registered=False)
            _, users = retry_read(
                lambda: inspect_automation_signer(
                    candidate,
                    self.runtime.vault,
                    self.runtime.oracle_mail,
                    self.authority.discovery,
                    self.authority.clock,
                ),
                guard=guard,
            )
            self.provider_checks(
                users, intent, handoff, facts, verify_baseline=False, read_guard=guard
            )
            register_child_management(
                self.steps,
                identifier,
                self.runtime.policy().policy,
                self.signing_enqueuer,
                expected_context=(row["revision"], selection, consent),
            )
        users, handoff, facts, baseline = self.fresh(identifier)
        purposes = (
            ("automation", "recovery")
            if "import_manifest" in facts
            else ("automation", "recovery", "owner")
        )
        protected = tuple(facts["oci:user:" + p].receipt for p in purposes)

        # The callback refreshes only readiness; it cannot issue a setup or credential mutation.
        def verify_management():
            with self.engine.begin() as connection:
                row = self.authority._locked(connection, identifier)
                values = self.registered(connection, row)
                ready = self.readiness(connection, row, values[3], values[4], values[5])
                if row["revision"] != ready.operation_revision:
                    raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
            # Leave ten seconds for claim/egress validation instead of discovering expiry after
            # starting the next step. The actual destructive gate still enforces thirty seconds.
            if self.authority.clock() >= ready.checked_at + timedelta(seconds=20):
                self.fresh(identifier)
            return True

        result = retire_child_access(
            self.steps,
            identifier,
            users,
            handoff,
            protected,
            self.runtime.vault,
            baseline,
            verify_management=verify_management,
            step_verified=self.carry_ready,
            renew_readiness=self.fresh,
        )
        if result is None:
            return False
        self.finish_reads(identifier, users)
        return self.activate(identifier)

    # Registry, owner, reservations, completion and immutable cleanup references publish together.
    # Any failed predicate rolls back the whole local activation, preserving all provider receipts.
    def activate(self, identifier):
        with self.engine.begin() as connection:
            row = self.authority._locked(connection, identifier)
            intent, handoff, facts, proof, event, key = self.registered(connection, row)
            if row["state"] != "queued" or row["wait_reason"] != "oci_finalize":
                raise ValueError("OCI_FINALIZATION_CONTEXT_CHANGED")
            events = []
            keys = cleanup_keys(handoff, facts)
            for name in keys:
                step = self.steps._step(connection, identifier, "oci:retire:" + name)
                if (
                    step is None
                    or step["state"] != "verified"
                    or step["effect_knowledge"] != "known"
                ):
                    raise ValueError("OCI_TEMPORARY_RETIREMENT_UNVERIFIED")
                evidence = self.steps.evidence(connection, step)
                self.steps.authorize(connection, row, evidence.plan, writing=False)
                if evidence.safe_code != "OCI_SETUP_VERIFIED":
                    raise ValueError("OCI_TEMPORARY_RETIREMENT_UNVERIFIED")
                events.append(step["evidence_event_id"])
            last = evidence.plan
            if not self.authorize_retirement(connection, row, intent, last):
                raise ValueError("OCI_MANAGEMENT_NOT_VERIFIED")
            ready = connection.execute(
                select(audit_event.c.data).where(
                    audit_event.c.workspace_id == self.steps.workspace,
                    audit_event.c.id == self.ready_event_id,
                )
            ).scalar_one()
            if (
                OciFinalizationEvidence.model_validate_json(json.dumps(ready)).retirement_checks
                != keys
                or OciFinalizationEvidence.model_validate_json(json.dumps(ready)).operation_revision
                != row["revision"]
            ):
                raise ValueError("OCI_TEMPORARY_RETIREMENT_UNVERIFIED")
            # A pause after the last cloud receipt still blocks new registry publication.
            # Historical success reads remain independent of current write authority.
            self.authority._intent(connection, row, writing=True)
            at = self.authority.clock()
            completion = OciFinalizationEvidence(
                safe_code="OCI_SETUP_COMPLETED",
                operation_id=identifier,
                intent_event_id=row["current_intent_event_id"],
                tenancy_id=proof.tenancy_id,
                operation_revision=row["revision"],
                checked_at=at,
                registration_event_id=event,
                signing_key_hash=canonical_hash(key.model_dump(mode="json")),
                retirement_event_ids=tuple(events),
                consent_event_id=self.steps._step(connection, identifier, "retire_temporary")[
                    "evidence_event_id"
                ],
                retirement_checks=keys,
                baseline_checked_at=self.baseline_checked_at,
                baseline_event_id=self.baseline_event_id,
            )
            outcome = self.authority._audit(connection, row, completion)
            manifest = facts.get("import_manifest")
            if manifest is None:
                connection.execute(
                    update(tenancy_membership)
                    .where(
                        tenancy_membership.c.workspace_id == self.steps.workspace,
                        tenancy_membership.c.id == intent.pending_association_id,
                    )
                    .values(
                        status="active",
                        user_ocid=facts["oci:user:owner"].receipt.user_ocid,
                        operation_id=None,
                        updated_at=at,
                        revision=tenancy_membership.c.revision + 1,
                    )
                )
            else:
                for member in manifest.members:
                    connection.execute(
                        update(tenancy_membership)
                        .where(
                            tenancy_membership.c.workspace_id == self.steps.workspace,
                            tenancy_membership.c.id == member.association_id,
                            tenancy_membership.c.operation_id == identifier,
                        )
                        .values(
                            status="active",
                            operation_id=None,
                            updated_at=at,
                            revision=tenancy_membership.c.revision + 1,
                        )
                    )
            connection.execute(
                update(tenancy)
                .where(
                    tenancy.c.workspace_id == self.steps.workspace,
                    tenancy.c.id == proof.tenancy_id,
                )
                .values(
                    status="active",
                    verified_at=at,
                    operation_id=None,
                    updated_at=at,
                    revision=tenancy.c.revision + 1,
                )
            )
            people = (
                (intent.target.person_id,)
                if manifest is None
                else tuple(m.person_id for m in manifest.members)
            )
            for person_id in people:
                connection.execute(
                    update(org_person)
                    .where(
                        org_person.c.workspace_id == self.steps.workspace,
                        org_person.c.id == person_id,
                        org_person.c.pending_operation_id == identifier,
                    )
                    .values(pending_operation_id=None)
                )
            connection.execute(
                update(org_workspace)
                .where(org_workspace.c.id == self.steps.workspace)
                .values(registry_revision=org_workspace.c.registry_revision + 1)
            )
            connection.execute(
                update(operation)
                .where(
                    operation.c.workspace_id == self.steps.workspace,
                    operation.c.id == identifier,
                )
                .values(
                    state="succeeded",
                    stage="OCI tenancy setup complete",
                    wait_reason=None,
                    effect_knowledge="known",
                    completed_at=at,
                    updated_at=at,
                    revision=row["revision"] + 1,
                )
            )
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.steps.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "retire_temporary",
                )
                .values(
                    state="verified",
                    verified_at=at,
                    last_outcome=completion.model_dump(mode="json"),
                    evidence_event_id=outcome,
                    contract_version=completion.contract_version,
                )
            )
            return True
