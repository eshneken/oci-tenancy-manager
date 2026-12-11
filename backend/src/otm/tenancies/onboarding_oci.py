"""Authenticated local-evidence progress and human commands for OCI onboarding."""

import json
from uuid import uuid4

from sqlalchemy import select

from otm.configuration.service import require_published_baseline
from otm.operations.contracts import ActorIdentity, canonical_hash
from otm.providers.creation_oci import ChildCreationBlocked
from otm.providers.onboarding_bootstrap_oci import ChildBootstrapHandoff
from otm.storage.admission import RequestConflict
from otm.storage.organization import OrganizationConflict
from otm.storage.read_snapshot import read_snapshot
from otm.storage.tables import audit_event, operation, operation_step, tenancy
from otm.tenancies import import_adoption
from otm.tenancies.contracts import ActionReceipt
from otm.tenancies.directory import registry_state
from otm.tenancies.handoff_oci_contracts import OciHandoffEvidence, OciSetupApproval
from otm.tenancies.onboarding import evidence, load_intent, save_step
from otm.tenancies.onboarding_contracts import (
    OnboardingCheck,
    OnboardingDiscovery,
    OnboardingEvidence,
    OnboardingHandoff,
    OnboardingView,
)
from otm.tenancies.setup_oci_policy import approved_context


# Progress remains database-only; a browser refresh never dispatches a cloud operation.
class OciOnboarding:
    # API and worker share the same exact authority and public-only preparation reader.
    def __init__(
        self,
        store,
        authority,
        preparation,
        enqueuer,
        settings_loader,
        *,
        finalization_enabled=False,
    ):
        self.store, self.authority, self.preparation = store, authority, preparation
        self.enqueuer, self.settings_loader = enqueuer, settings_loader
        self.finalization_enabled = finalization_enabled

    # Eligibility comes from the immutable creation receipt, never a laptop-only child allowlist.
    # The authority binds parent, organization and intent; this rejects cross-operation use.
    def setup_eligible(self, row, child):
        return bool(
            child is not None
            and child.request_key == row["id"]
            and child.tenancy_ocid != child.parent_tenancy_ocid
        )

    # Progress and Operations share local-evidence readiness; display grants no dispatch authority.
    def finalization_reviewable(self, connection, row, intent, steps, child, registered):
        if (
            not self.finalization_enabled
            or not self.setup_eligible(row, child)
            or not registered
            or row["wait_reason"] not in {"oci_pilot", "oci_finalize"}
            or row["state"] not in {"waiting", "needs_attention"}
            or any(s.get("effect_knowledge") == "unknown" for s in steps.values())
        ):
            return False
        approval, _ = approved_context(connection, self.authority.workspace, row, intent)
        return approval.cleanup_confirmed

    # Enumerate only pending finalization candidates in this workspace; each still authenticates
    # its own intent, child registration, readiness and consent. This projection grants no writes.
    def finalization_review_operations(self, connection, workspace, identifier=None):
        if not self.finalization_enabled:
            return ()
        statement = (
            select(operation)
            .join(audit_event, audit_event.c.id == operation.c.current_intent_event_id)
            .where(
                operation.c.workspace_id == workspace,
                operation.c.kind == "organization_action",
                operation.c.state.in_(("waiting", "needs_attention")),
                operation.c.wait_reason.in_(("oci_pilot", "oci_finalize")),
                audit_event.c.data["intent"]["onboarding_version"].astext == "5",
            )
        )
        if identifier is not None:
            statement = statement.where(operation.c.id == identifier)
        ready = []
        for row in connection.execute(statement).mappings().all():
            if row["workspace_id"] != self.authority.workspace:
                continue
            intent = load_intent(connection, row, onboarding_only=False).intent
            steps = self._steps(connection, row)
            created = steps.get("oci:create_child")
            child = intent.oci_import_child or (
                self.authority.step_evidence(connection, created).child if created else None
            )
            registered = bool(
                child
                and connection.scalar(
                    select(tenancy.c.id).where(
                        tenancy.c.workspace_id == workspace,
                        tenancy.c.id == intent.pending_tenancy_id,
                        tenancy.c.tenancy_ocid == child.tenancy_ocid,
                        tenancy.c.provider_mode == "oci",
                        tenancy.c.status == "pending",
                        tenancy.c.operation_id == row["id"],
                    )
                )
            )
            if self.finalization_reviewable(connection, row, intent, steps, child, registered):
                ready.append(row["id"])
        return tuple(ready)

    # Retain one exact step per logical operation and require authenticated typed worker outcomes.
    def _steps(self, connection, row):
        return {
            s["step_key"]: s
            for s in connection.execute(
                select(operation_step)
                .where(
                    operation_step.c.workspace_id == row["workspace_id"],
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.intent_revision <= row["current_intent_revision"],
                )
                .order_by(operation_step.c.intent_revision)
            ).mappings()
        }

    # Only the exact immutable human submission may select accounts for a child-signer probe.
    def submitted_handoff(self, connection, row, step):
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.workspace_id == row["workspace_id"],
                    audit_event.c.operation_id == row["id"],
                    audit_event.c.kind == "onboarding_action",
                    audit_event.c.contract_version == "onboarding-1",
                )
            )
            .mappings()
            .one()
        )
        actor = ActorIdentity.model_validate(event["actor_snapshot"])
        payload = OnboardingEvidence.model_validate_json(json.dumps(event["data"]))
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["actor_subject"] != actor.key
            or step["step_key"] != "handoff"
            or step["contract_version"] != "onboarding-1"
            or step["command_kind"] != "onboarding"
            or step["intent_event_id"] != row["current_intent_event_id"]
            or step["intent_revision"] != row["current_intent_revision"]
            or event["data"] != step["last_outcome"]
            or payload.step != "handoff"
            or payload.outcome != "accepted"
            or payload.safe_code != "ONBOARDING_ACCEPTED"
            or payload.client_request_key is None
            or payload.request_hash is None
            or payload.handoff is None
            or payload.handoff.model_dump(mode="json") != step["inputs"].get("handoff")
        ):
            raise OrganizationConflict("OCI_HANDOFF_EVIDENCE_CHANGED")
        return ChildBootstrapHandoff.model_validate(payload.handoff.model_dump())

    # Handoff scope is admitted only by an immutable exact-child inspection result.
    def handoff_proof(self, connection, row, steps):
        step = steps.get("oci:verify_handoff")
        if step is None or step["state"] != "verified":
            return None
        submitted = steps.get("handoff")
        if submitted is None:
            raise OrganizationConflict("OCI_HANDOFF_EVIDENCE_CHANGED")
        handoff = self.submitted_handoff(connection, row, submitted)
        event = (
            connection.execute(
                select(audit_event).where(
                    audit_event.c.id == step["evidence_event_id"],
                    audit_event.c.workspace_id == row["workspace_id"],
                    audit_event.c.operation_id == row["id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-handoff-1",
                )
            )
            .mappings()
            .one()
        )
        result = OciHandoffEvidence.model_validate_json(json.dumps(event["data"]))
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["data"] != step["last_outcome"]
            or event["actor_subject"] != "otm-worker:oci-onboarding"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
            or result.operation_id != row["id"]
            or result.safe_code != "OCI_HANDOFF_VERIFIED"
            or step["contract_version"] != "oci-handoff-1"
            or step["command_kind"] != "oci_onboarding"
            or step["intent_event_id"] != row["current_intent_event_id"]
        ):
            raise OrganizationConflict("OCI_HANDOFF_EVIDENCE_CHANGED")
        if step["inputs"] != {"handoff_event_id": str(submitted["evidence_event_id"])}:
            # A new authenticated, identical handoff requests fresh reads, never reuse of the old
            # positive proof. Preserve the originally verified temporary-account identities.
            if (
                row["state"] == "queued"
                and row["wait_reason"] == "oci_handoff"
                and row["stage"] == "Verify OCI child handoff"
                and result.handoff == handoff
            ):
                return None
            raise OrganizationConflict("OCI_HANDOFF_EVIDENCE_CHANGED")
        if result.handoff != handoff:
            raise OrganizationConflict("OCI_HANDOFF_EVIDENCE_CHANGED")
        return event, result

    # First setup may restart from the approved handoff only before a setup dispatch claim.
    def setup_preflight_retry(self, connection, row, steps):
        if (
            row["state"] != "needs_attention"
            or row["wait_reason"] != "oci_setup"
            or row["stage"] != "Establish permanent OCI access"
            or row["effect_knowledge"] not in {"none", "known"}
            or any(
                step["effect_knowledge"] == "unknown" or step["contract_version"] == "oci-setup-1"
                for step in steps.values()
            )
        ):
            return False
        try:
            intent = self.authority._intent(connection, row, writing=False)
            _, handoff = approved_context(connection, self.authority.workspace, row, intent)
        except (ValueError, ChildCreationBlocked):
            return False
        return self.setup_eligible(row, handoff.child)

    # Receipted IDs permit reads; authentic no-claim holds permit the original first dispatch.
    # Unknown external effects never authorize resending a write.
    def reconciliation_available(self, connection, row, steps):
        if row["wait_reason"] == "oci_preflight":
            from otm.tenancies.read_oci_contracts import OciReadEvidence

            if row["effect_knowledge"] != "none" or steps:
                return False
            event = (
                connection.execute(
                    select(audit_event)
                    .where(
                        audit_event.c.workspace_id == self.authority.workspace,
                        audit_event.c.operation_id == row["id"],
                        audit_event.c.kind == "onboarding_outcome",
                        audit_event.c.contract_version == "oci-read-1",
                    )
                    .order_by(audit_event.c.at.desc(), audit_event.c.id.desc())
                    .limit(1)
                )
                .mappings()
                .one_or_none()
            )
            if event is None:
                return False
            proof = OciReadEvidence.model_validate_json(json.dumps(event["data"]))
            if (
                canonical_hash(event["data"]) != event["data_hash"]
                or event["actor_subject"] != "otm-worker:oci-onboarding"
                or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
                or proof.operation_id != row["id"]
                or proof.safe_code != "OCI_CREATION_PREFLIGHT_BLOCKED"
                or proof.operation != "dispatch_preflight"
            ):
                return False
            try:
                self.authority._intent(connection, row, writing=False)
            except (ValueError, ChildCreationBlocked):
                return False
            return bool(self.settings_loader().oci_creation.enabled)
        if row["wait_reason"] not in {"oci_setup", "oci_finalize"}:
            return False
        if self.setup_preflight_retry(connection, row, steps):
            return True
        current = steps.get(row["stage"])
        if current and current["contract_version"] == "oci-setup-1":
            from otm.tenancies.setup_oci import OciChildSetupSteps

            proof = OciChildSetupSteps(self.authority).evidence(connection, current)
            return proof.safe_code in {"OCI_SETUP_RECEIPTED", "OCI_SETUP_VERIFIED"}
        if row["stage"] == "Prepare OCI permanent credential":
            from otm.tenancies.bootstrap_oci import OciBootstrapPreparation

            for purpose, key in (
                ("automation-key", "oci:prepare_automation"),
                ("recovery-password", "oci:prepare_recovery"),
            ):
                step = steps.get(key)
                if step and (
                    step["state"] != "verified"
                    or (
                        row["effect_knowledge"] == "unknown"
                        and step.get("effect_knowledge") == "known"
                    )
                ):
                    proof = OciBootstrapPreparation(
                        self.authority, self.preparation.writer, purpose=purpose
                    )._evidence(connection, step)
                    return proof.safe_code != "OCI_BOOTSTRAP_NOT_SENT"
        return False

    # Return only human-facing fields; private key/password material is never loaded by this path.
    def view(self, connection, row, principal):
        if row["workspace_id"] != self.authority.workspace:
            raise OrganizationConflict("ONBOARDING_NOT_AVAILABLE")
        intent = load_intent(connection, row, onboarding_only=False).intent
        if intent.onboarding_version != 5:
            raise OrganizationConflict("ONBOARDING_NOT_AVAILABLE")
        steps = self._steps(connection, row)
        create = steps.get("oci:create_child")
        created = self.authority.step_evidence(connection, create) if create else None
        child = intent.oci_import_child or (created.child if created else None)
        eligible = self.setup_eligible(row, child)
        requalify = eligible and row["wait_reason"] == "oci_qualification"
        inspected = self.handoff_proof(connection, row, steps)
        handoff = steps.get("handoff")
        public = None
        prepared = steps.get("oci:prepare_bootstrap")
        if prepared:
            value = self.preparation._evidence(connection, prepared)
            if value.safe_code == "OCI_BOOTSTRAP_VERIFIED":
                public = value.preparation.public_key.public_pem
        complete = row["state"] == "succeeded"
        if complete:
            from otm.tenancies.finalization_oci import completed_finalization
            from otm.tenancies.setup_oci import OciChildSetupSteps

            completed_finalization(OciChildSetupSteps(self.authority), connection, row, intent)
        phase = (
            "complete"
            if complete
            else "handoff"
            if requalify
            else "cancelled"
            if row["state"] == "cancelled"
            else "review"
            if row["wait_reason"] in {"onboarding_review", "oci_qualification"}
            or self.finalization_enabled
            and row["wait_reason"] == "oci_pilot"
            else "blocked"
            if row["state"] in {"failed", "needs_attention"}
            else "configuring"
            if row["wait_reason"] == "oci_setup" or row["stage"].startswith("oci:")
            else "handoff"
            if created or (child and public)
            else "preparing"
        )
        registered = bool(
            child
            and connection.scalar(
                select(tenancy.c.id).where(
                    tenancy.c.workspace_id == self.authority.workspace,
                    tenancy.c.id == intent.pending_tenancy_id,
                    tenancy.c.tenancy_ocid == child.tenancy_ocid,
                    tenancy.c.provider_mode == "oci",
                    tenancy.c.status == "pending",
                    tenancy.c.operation_id == row["id"],
                )
            )
        )
        actions = (
            ("verify_handoff",)
            if registered
            and (not inspected or requalify)
            and row["state"] in {"waiting", "needs_attention"}
            else (
                ("start_setup",)
                if phase == "review" and eligible and row["wait_reason"] == "onboarding_review"
                else ()
            )
        )
        import_review = None
        if import_adoption.enabled(intent) and "start_setup" in actions:
            inventory = inspected[1].import_inventory if inspected else None
            if inventory is None:
                raise OrganizationConflict("IMPORT_INVENTORY_UNVERIFIED")
            import_review = import_adoption.review(
                registry_state(connection, row["workspace_id"]),
                row,
                intent,
                inventory,
                account_names=inspected[1].import_account_names,
            )
            actions += ("refresh_import_inventory",)
        observation_blocked = steps.get("oci:observe_child", {}).get("state") == "needs_attention"
        if (
            observation_blocked
            and row["state"] == "needs_attention"
            and created
            and created.safe_code == "OCI_CREATE_ACCEPTED"
        ):
            actions = ("retry_oci",)
        if row["wait_reason"] == "oci_registry":
            actions = ("retry_oci",) if child and row["state"] == "needs_attention" else ()
        if self.finalization_reviewable(connection, row, intent, steps, child, registered):
            actions = ("finalize_setup",)
        if row["state"] == "needs_attention" and self.reconciliation_available(
            connection, row, steps
        ):
            actions = (
                ("retry_creation",) if row["wait_reason"] == "oci_preflight" else ("retry_oci",)
            )
        responsible = principal.actor.key == row["responsible_actor_subject"]
        discovered = None
        if inspected:
            p = inspected[1].proof
            discovered = OnboardingDiscovery(
                tenancy_ocid=p.scope.tenancy_ocid,
                name=p.child.observed_name,
                home_region=p.home_region,
                parent_tenancy_ocid=p.scope.parent_tenancy_ocid,
                organization_id=p.child.organization_id,
                domain_ocid=p.scope.domain_ocid,
                bootstrap_user_ocid=p.bootstrap_user_ocid,
                bootstrap_scim_id=p.bootstrap_scim_id,
                activation_user_ocid=p.activation_user_ocid,
                activation_scim_id=p.activation_scim_id,
            )
        checks = tuple(
            OnboardingCheck(
                key=key,
                label=label,
                state="verified"
                if steps.get(key, {}).get("state") == "verified"
                else "needs_attention"
                if steps.get(key, {}).get("state") == "needs_attention"
                else "pending",
                verified_at=steps.get(key, {}).get("verified_at"),
            )
            for key, label in (
                ("oci:prepare_bootstrap", "Prepare temporary credential in Vault"),
                ("oci:create_child", "Create and observe the OCI child"),
                ("oci:verify_handoff", "Verify actual child and bootstrap access"),
                ("oci:access:automation:key", "Upload permanent automation public key"),
                ("oci:access:recovery:role", "Grant recovery identity-domain role"),
                ("oci:access:owner:role", "Grant owner identity-domain role"),
                ("oci:retire:bootstrap_key", "Remove temporary bootstrap API key"),
                ("oci:retire:bootstrap_user", "Remove temporary bootstrap user"),
                ("oci:retire:activation_user", "Remove temporary activation administrator"),
                ("oci:retire:bootstrap_secret", "Schedule bootstrap secret deletion"),
            )
            if (
                intent.oci_import_child is None
                or key not in {"oci:create_child", "oci:retire:activation_user"}
            )
            and (key != "oci:access:owner:role" or not import_adoption.enabled(intent))
        )
        from otm.tenancies.setup_oci_policy import identity_contact

        return OnboardingView(
            oracle_account_contact=identity_contact(intent.email_contacts).effective_email,
            machine_wait=bool(
                (created or child)
                and (
                    child is None
                    and row["state"] == "waiting"
                    and created.safe_code == "OCI_CREATE_ACCEPTED"
                    and create["state"] != "needs_attention"
                    or child is not None
                    and not registered
                    and row["state"] in {"queued", "running", "waiting"}
                )
            ),
            provider_mode="oci",
            created_tenancy_ocid=child.tenancy_ocid if child else None,
            operation_id=row["id"],
            tenancy_id=intent.pending_tenancy_id,
            revision=row["revision"],
            state=row["state"],
            phase=phase,
            origin="import" if intent.oci_import_child else "create",
            import_review=import_review,
            requested_name=intent.name,
            requested_home_region=intent.home_region,
            can_act=responsible,
            expected_parent_tenancy_ocid=intent.parent_tenancy_ocid,
            owner_name=intent.target.display_name,
            administrator_name="Responsible administrator",
            administrator_email=intent.email_contacts.activation.original_email,
            email_contacts=intent.email_contacts,
            baseline=intent.baseline,
            suggested_handoff=None,
            submitted_handoff=OnboardingHandoff.model_validate(
                self.submitted_handoff(connection, row, handoff).model_dump()
            )
            if handoff
            else None,
            discovery=discovered,
            bootstrap_username="otm-bootstrap-" + row["id"].hex[:12],
            public_key=public,
            checks=checks,
            available_actions=actions if responsible else (),
            issue_code=next(
                (
                    s["last_outcome"]["safe_code"]
                    for s in steps.values()
                    if s["state"] == "needs_attention"
                    and row["state"] == "needs_attention"
                    and s["last_outcome"]["safe_code"] != "OCI_SETUP_NOT_REQUIRED"
                ),
                "OCI_FINALIZATION_REVIEW_REQUIRED"
                if "finalize_setup" in actions
                else "OCI_RECOVERY_PILOT_REQUIRED"
                if row["wait_reason"] == "oci_pilot"
                else "OCI_CREATION_PREFLIGHT_BLOCKED"
                if row["wait_reason"] == "oci_preflight"
                else "OCI_SETUP_QUALIFICATION_REQUIRED"
                if phase == "review" and not eligible
                else None,
            ),
        )

    # Read consistent operation evidence under current local/SSO administrator entitlement.
    def get(self, principal, identifier):
        workspace = self.store._principal(principal)
        if workspace != self.authority.workspace:
            raise OrganizationConflict("ONBOARDING_NOT_AVAILABLE")
        with read_snapshot(self.store.engine) as connection:
            row = (
                connection.execute(
                    select(operation).where(
                        operation.c.workspace_id == workspace,
                        operation.c.id == identifier,
                        operation.c.kind == "organization_action",
                    )
                )
                .mappings()
                .one()
            )
            return self.view(connection, row, principal)

    # Handoff verification and explicit setup consent share admission's session/workspace lock
    # order.
    def act(self, principal, identifier, command):
        with self.store._write(principal) as (connection, workspace, at):
            if workspace != self.authority.workspace:
                raise OrganizationConflict("ONBOARDING_NOT_AVAILABLE")
            self.store._workspace(connection, workspace, lock=True)
            require_published_baseline(connection, workspace, mode="oci")
            row = self.authority._locked(connection, identifier)
            if row["workspace_id"] != workspace:
                raise OrganizationConflict("ONBOARDING_NOT_AVAILABLE")
            if row["responsible_actor_subject"] != principal.actor.key:
                raise OrganizationConflict("ONBOARDING_RESPONSIBLE_ADMIN_REQUIRED")
            digest = canonical_hash(command.model_dump(mode="json"))
            prior = (
                connection.execute(
                    select(audit_event).where(
                        audit_event.c.workspace_id == workspace,
                        audit_event.c.operation_id == identifier,
                        audit_event.c.kind == "onboarding_action",
                        audit_event.c.data["client_request_key"].astext
                        == str(command.client_request_key),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if prior:
                if (
                    canonical_hash(prior["data"]) != prior["data_hash"]
                    or prior["data"]["request_hash"] != digest
                ):
                    raise RequestConflict("REQUEST_KEY_REUSED")
                if row["state"] == "succeeded":
                    from otm.tenancies.finalization_oci import completed_finalization
                    from otm.tenancies.setup_oci import OciChildSetupSteps

                    completed_finalization(
                        OciChildSetupSteps(self.authority),
                        connection,
                        row,
                        self.authority._intent(connection, row, writing=False),
                    )
                return ActionReceipt(
                    operation_id=identifier, state=row["state"], provider_mode="oci", accepted_at=at
                )
            view = self.view(connection, row, principal)
            if command.revision != row["revision"] or command.action not in view.available_actions:
                raise OrganizationConflict("ONBOARDING_PREVIEW_CHANGED")
            if command.action in {"retry_oci", "retry_creation"}:
                # Preflight retry starts the original never-dispatched request; other retries read
                # retained receipts. A fresh write must obey the current pause/grant guards.
                resumes_creation = command.action == "retry_creation"
                setup_preflight = not resumes_creation and self.setup_preflight_retry(
                    connection, row, self._steps(connection, row)
                )
                self.authority._intent(connection, row, writing=resumes_creation or setup_preflight)
                evidence(
                    connection,
                    row,
                    at,
                    OnboardingEvidence(
                        step="retry_creation" if resumes_creation else "inspect_bootstrap",
                        outcome="accepted",
                        safe_code="ONBOARDING_ACCEPTED",
                        client_request_key=command.client_request_key,
                        request_hash=digest,
                    ),
                    actor=principal.actor,
                )
                if resumes_creation:
                    self.authority.transition(
                        connection, row, at, "queued", "Prepare OCI bootstrap credential"
                    )
                elif row["wait_reason"] in {"oci_setup", "oci_finalize"}:
                    if not setup_preflight and not self.reconciliation_available(
                        connection, row, self._steps(connection, row)
                    ):
                        raise OrganizationConflict("OCI_READ_RECONCILIATION_REQUIRED")
                    retained_steps = self._steps(connection, row)
                    current_step = retained_steps.get(row["stage"])
                    # A fully verified known-effect prefix can admit the next new phase. Accepted
                    # writes stay in read-only reconciliation and retain their unknown effect.
                    resumable = setup_preflight or bool(
                        current_step
                        and current_step["state"] == "verified"
                        and current_step["effect_knowledge"] == "known"
                        and row["effect_knowledge"] == "known"
                        and not any(
                            step.get("effect_knowledge") == "unknown"
                            for step in retained_steps.values()
                        )
                    )
                    self.authority.transition(
                        connection,
                        row,
                        at,
                        "queued" if resumable else "running",
                        row["stage"],
                        row["wait_reason"],
                    )
                elif row["wait_reason"] == "oci_registry":
                    self.authority.transition(
                        connection, row, at, "queued", "Register observed OCI child", "oci_registry"
                    )
                else:
                    self.authority.transition(
                        connection, row, at, "waiting", "Observe OCI creation", "oci_creation"
                    )
                self.enqueuer.enqueue(connection, identifier, deduplicate=True)
                return ActionReceipt(
                    operation_id=identifier,
                    state="queued" if resumes_creation or setup_preflight else "waiting",
                    provider_mode="oci",
                    accepted_at=at,
                )
            if command.action == "finalize_setup":
                intent = self.authority._intent(connection, row)
                approval, handoff = approved_context(connection, workspace, row, intent)
                if not self.finalization_enabled or not approval.cleanup_confirmed:
                    raise OrganizationConflict("OCI_FINALIZATION_CONSENT_REQUIRED")
                save_step(
                    connection,
                    row,
                    "retire_temporary",
                    at,
                    state="running",
                    inputs={
                        "command": command.model_dump(mode="json"),
                        "tenancy_ocid": handoff.scope.tenancy_ocid,
                        "baseline_id": str(intent.baseline.id),
                    },
                    payload=OnboardingEvidence(
                        step="retire_temporary",
                        outcome="accepted",
                        safe_code="ONBOARDING_ACCEPTED",
                        client_request_key=command.client_request_key,
                        request_hash=digest,
                    ),
                    actor=principal.actor,
                )
                self.authority.transition(
                    connection,
                    row,
                    at,
                    "queued",
                    "Verify finalization prerequisites",
                    "oci_finalize",
                )
            elif command.action in {"verify_handoff", "refresh_import_inventory"}:
                intent = self.authority._intent(connection, row, writing=False)
                supplied = ChildBootstrapHandoff.model_validate(
                    (command.handoff or view.submitted_handoff).model_dump()
                )
                if supplied.tenancy_ocid != view.created_tenancy_ocid or (
                    supplied.activation_user_ocid is None
                ) != (intent.oci_import_child is not None):
                    raise OrganizationConflict("ONBOARDING_TARGET_CHANGED")
                previous = self.handoff_proof(connection, row, self._steps(connection, row))
                if previous is not None and supplied != previous[1].handoff:
                    raise OrganizationConflict("ONBOARDING_TARGET_CHANGED")
                save_step(
                    connection,
                    row,
                    "handoff",
                    at,
                    inputs={"handoff": supplied.model_dump(mode="json")},
                    payload=OnboardingEvidence(
                        step="handoff",
                        outcome="accepted",
                        safe_code="ONBOARDING_ACCEPTED",
                        client_request_key=command.client_request_key,
                        request_hash=digest,
                        handoff=OnboardingHandoff.model_validate(supplied.model_dump()),
                    ),
                    actor=principal.actor,
                )
                self.authority.transition(
                    connection, row, at, "queued", "Verify OCI child handoff", "oci_handoff"
                )
            else:
                if not (command.confirm_setup or command.confirm_cleanup):
                    raise OrganizationConflict("OCI_SETUP_CONFIRMATION_REQUIRED")
                intent = self.authority._intent(connection, row)
                settings = self.settings_loader()
                observed, result = self.handoff_proof(connection, row, self._steps(connection, row))
                if (
                    settings.recovery_console is None
                    or settings.recovery_console.fingerprint != intent.recovery_console_fingerprint
                ):
                    raise OrganizationConflict("RECOVERY_POLICY_CHANGED")
                manifest = None
                if import_adoption.enabled(intent):
                    state = registry_state(connection, workspace)
                    manifest = import_adoption.plan(
                        state, row, intent, result.import_inventory, command.import_adoption
                    )
                elif command.import_adoption is not None:
                    raise OrganizationConflict("IMPORT_MANIFEST_REVIEW_REQUIRED")
                payload = OciSetupApproval(
                    import_manifest=manifest,
                    cleanup_confirmed=command.confirm_cleanup,
                    operation_id=identifier,
                    intent_event_id=row["current_intent_event_id"],
                    baseline_id=intent.baseline.id,
                    handoff_event_id=observed["id"],
                    handoff_hash=observed["data_hash"],
                    recovery_policy_fingerprint=settings.recovery_console.fingerprint,
                    operation_revision=row["revision"],
                    client_request_key=command.client_request_key,
                    request_hash=digest,
                )
                data = payload.model_dump(mode="json")
                connection.execute(
                    audit_event.insert().values(
                        id=uuid4(),
                        workspace_id=workspace,
                        operation_id=identifier,
                        actor=principal.actor.key,
                        actor_subject=principal.actor.key,
                        actor_snapshot=principal.actor.model_dump(mode="json"),
                        kind="onboarding_action",
                        at=at,
                        contract_version=payload.contract_version,
                        data=data,
                        data_hash=canonical_hash(data),
                    )
                )
                if manifest is not None:
                    import_adoption.reserve(connection, state, row, intent, manifest, at)
                self.authority.transition(
                    connection, row, at, "queued", "Establish permanent OCI access", "oci_setup"
                )
            self.enqueuer.enqueue(connection, identifier, deduplicate=True)
            return ActionReceipt(
                operation_id=identifier, state="queued", provider_mode="oci", accepted_at=at
            )
