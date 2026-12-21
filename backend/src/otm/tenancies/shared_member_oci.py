"""Run one guarded OCI shared-member operation against the child's bound signer."""

from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import String, cast, select, update
from sqlalchemy.dialects.postgresql import insert

from otm.configuration.service import require_published_baseline
from otm.operations.contracts import canonical_hash
from otm.operations.responsibility import execution_authority
from otm.organization.review_rules import has_valid_accountability
from otm.providers import shared_member_policy_oci as access
from otm.providers.onboarding_identity_oci import ChildUserBinding, ChildUserRequest
from otm.providers.shared_compartments_oci import (
    child_compartments,
    create_member_compartment,
    verify_member_compartment,
)
from otm.providers.shared_member_retirement_oci import (
    delete_member_identity,
    require_member_identity,
    retire_adopted_member,
    verify_member_absent,
)
from otm.storage.tables import (
    administrator,
    audit_event,
    operation,
    operation_step,
    org_person,
    org_workspace,
    tenancy,
    tenancy_membership,
)
from otm.tenancies.contracts import OrganizationActionOutcome
from otm.tenancies.directory import registry_state
from otm.tenancies.member_enrollment_oci import member_enrollment
from otm.tenancies.onboarding import load_intent
from otm.tenancies.owner_transfer_source_oci import retained_owner_access
from otm.tenancies.owner_transfer_worker_oci import (
    prove_current_oci_owner,
    run_owner_transfer,
    run_retained_member_removal,
)
from otm.tenancies.signing_keys import signing_dispatch_allowed


# Another delivery owns the operation or a step; this delivery has no effect to report.
class SharedMemberClaimed(RuntimeError):
    pass


# The existing organization queue dispatches this graph only for a frozen OCI member intent.
class OciSharedMemberWorker:
    # Reuse the OCI lifecycle lock order and the permanent child signing runtime.
    def __init__(self, authority, runtime):
        self.authority, self.runtime = authority, runtime
        self.engine, self.workspace, self.clock = (
            authority.engine,
            authority.workspace,
            authority.clock,
        )

    # Classify immutable organization jobs before the creation workflow can handle them.
    def handles(self, identifier):
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(operation).where(
                        operation.c.workspace_id == self.workspace,
                        operation.c.id == identifier,
                        operation.c.kind == "organization_action",
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return False
            intent = load_intent(connection, row, onboarding_only=False).intent
            return intent.oci_shared_member is not None or intent.oci_owner_transfer is not None

    # Lock the operation and authenticate its original immutable request before reading steps.
    def _locked(self, connection, identifier):
        row = self.authority._locked(connection, identifier)
        if row["state"] not in {"queued", "running"}:
            raise SharedMemberClaimed()
        frozen = load_intent(connection, row, onboarding_only=False)
        if getattr(
            frozen.intent, "oci_owner_transfer", None
        ) is None and frozen.intent.oci_shared_member not in {
            "workload-1",
            "compartment-admin-2",
            "consolidated-admin-3",
            "consolidated-remove-1",
        }:
            raise SharedMemberClaimed()
        return row, frozen

    # Recheck current administrative authority, feed person, child reservation and signer.
    def _context(self, connection, identifier):
        row, frozen = self._locked(connection, identifier)
        intent = frozen.intent
        admin_id, revision, actor = execution_authority(connection, row, frozen)
        admin = (
            connection.execute(
                select(administrator).where(
                    administrator.c.workspace_id == self.workspace,
                    administrator.c.id == admin_id,
                )
            )
            .mappings()
            .one()
        )
        policy = self.runtime.policy()
        if (
            admin["status"] != "active"
            or admin["authorization_revision"] != revision
            or (admin["issuer"], admin["subject"]) != (actor.issuer, actor.subject)
            or policy.execution_paused
            or policy.policy.policy_revision != intent.policy_revision
            or policy.policy.organization_id != intent.organization_id
            or policy.policy.parent_tenancy_ocid != intent.parent_tenancy_ocid
        ):
            raise ValueError("OCI_SHARED_AUTHORITY_CHANGED")
        require_published_baseline(connection, self.workspace, mode="oci")
        state = registry_state(connection, self.workspace)
        person = state.people.get(intent.target.person_id)
        child = state.tenancies.get(intent.pending_tenancy_id)
        # Multiple child jobs can reserve the same people only inside the same offboarding plan.
        offboarding_parent = getattr(intent, "oci_offboarding_parent", None)
        reservation = offboarding_parent or identifier
        if offboarding_parent:
            from otm.tenancies.offboarding_oci import require_offboarding_child

            require_offboarding_child(connection, state, intent, identifier)
        if (
            state.controls.get(intent.target.person_id, {}).get("pending_operation_id")
            != reservation
            or child is None
            or child["operation_id"] != identifier
            or child["provider_mode"] != "oci"
            or child["status"] != "active"
            or child["kind"] != getattr(intent, "tenancy_kind", "shared")
            or child["tenancy_ocid"] != intent.target.tenancy_ocid
            or child["home_region"] != intent.home_region
            or child["organization_id"] != intent.organization_id
            or child["parent_tenancy_ocid"] != intent.parent_tenancy_ocid
            or not signing_dispatch_allowed(connection, self.workspace, child["id"], self.clock())
        ):
            raise ValueError("OCI_SHARED_TARGET_CHANGED")
        links = state.associations(person=intent.target.person_id, tenant=child["id"])
        if intent.action == "remove_member":
            self._removal_link(state, intent, child, links)
        elif intent.action == "transfer_owner":
            self._transfer_links(state, intent, child, links, reservation)
        else:
            contact = intent.email_contacts.owner
            self.runtime.oracle_mail().guard(contact)
            profile = self.runtime.settings_loader().oci_creation
            if (
                profile is None
                or not profile.allow_oracle_security_notices
                or person is None
                or person.email != contact.original_email
                or person.profile != "employee"
                or person.email not in state.supplied
                or person.absence_review
                or state.controls[person.id]["directory_status"] != "included"
                or not has_valid_accountability(person, state.config)
                or links
            ):
                raise ValueError("OCI_SHARED_TARGET_CHANGED")
        return row, intent, child

    # The accepted personal account must not serve another local member, owner or shared identity.
    def _removal_link(self, state, intent, child, links):
        if len(links) != 1:
            raise ValueError("OCI_SHARED_TARGET_CHANGED")
        (link,) = links
        (frozen,) = intent.associations
        if (
            link["id"] != frozen.id
            or link["status"] != "active"
            or link["role"] != "member"
            or link.get("imported_access")
            != (
                frozen.imported_access.model_dump(mode="json")
                if getattr(frozen, "imported_access", None)
                else None
            )
            or link["operation_id"] is not None
            or link["user_ocid"] != frozen.user_ocid
            or link["compartment_ocid"] != frozen.compartment_ocid
            or child["revision"] != frozen.tenancy_revision
            or any(
                other["id"] != link["id"] and other["user_ocid"] == link["user_ocid"]
                for other in state.associations(tenant=child["id"])
            )
        ):
            raise ValueError("OCI_SHARED_TARGET_CHANGED")
        return link

    # Neither a feed change, reused account nor a different association can redirect a transfer.
    def _transfer_links(self, state, intent, child, links, identifier):
        (plan,) = intent.associations
        if len(links) != 1 or child["revision"] != plan.tenancy_revision:
            raise ValueError("OCI_OWNER_TRANSFER_TARGET_CHANGED")
        (former,) = links
        recipient_id = plan.recipient_person_id
        recipient_links = state.associations(tenant=child["id"], person=recipient_id)
        if (
            former["id"] != plan.id
            or former["role"] != "owner"
            or former["status"] != "active"
            or former["operation_id"] is not None
            or former["compartment_ocid"] != plan.compartment_ocid
            or former["user_ocid"] != plan.user_ocid
            or former.get("imported_access")
            != (
                plan.imported_access.model_dump(mode="json")
                if getattr(plan, "imported_access", None)
                else None
            )
            or not state.eligible(recipient_id, operation_id=identifier)
            or not has_valid_accountability(state.people[recipient_id], state.config)
            or any(
                a["id"] != former["id"] and a["user_ocid"] == former["user_ocid"]
                for a in state.associations(tenant=child["id"])
            )
        ):
            raise ValueError("OCI_OWNER_TRANSFER_TARGET_CHANGED")
        if plan.recipient_association_id is not None:
            if len(recipient_links) != 1:
                raise ValueError("OCI_OWNER_TRANSFER_TARGET_CHANGED")
            (recipient,) = recipient_links
            if (
                recipient["id"] != plan.recipient_association_id
                or recipient["user_ocid"] != plan.recipient_user_ocid
                or recipient["role"] != "member"
                or recipient["status"] != "active"
                or recipient["operation_id"] is not None
                or recipient["compartment_ocid"] != plan.recipient_compartment_ocid
                or any(
                    link["id"] != recipient["id"] and link["user_ocid"] == recipient["user_ocid"]
                    for link in state.associations(tenant=child["id"])
                )
                or recipient.get("imported_access")
                != (
                    plan.recipient_imported_access.model_dump(mode="json")
                    if getattr(plan, "recipient_imported_access", None)
                    else None
                )
            ):
                raise ValueError("OCI_OWNER_TRANSFER_TARGET_CHANGED")
        else:
            if (
                recipient_links
                or intent.email_contacts.owner.original_email != state.people[recipient_id].email
                or not self.runtime.settings_loader().oci_creation.allow_oracle_security_notices
            ):
                raise ValueError("OCI_OWNER_TRANSFER_TARGET_CHANGED")
            self.runtime.oracle_mail().guard(intent.email_contacts.owner)

    # The protected logical step holds send fences and acknowledgements across native deliveries.
    def _step(self, connection, row):
        return (
            connection.execute(
                select(operation_step).where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == row["id"],
                    operation_step.c.intent_revision == row["current_intent_revision"],
                    operation_step.c.intent_event_id == row["current_intent_event_id"],
                    operation_step.c.command_kind == "organization_action",
                    operation_step.c.contract_version == "organization-action-1",
                    operation_step.c.step_key == "apply_lifecycle",
                )
            )
            .mappings()
            .one_or_none()
        )

    # Only the currently owned checkpoint can advance; receipt capture survives changed authority.
    def _checkpoint(self, identifier, phase, previous, value, *, sending=False):
        with self.engine.begin() as connection:
            if sending:
                row, intent, _ = self._context(connection, identifier)
            else:
                row, frozen = self._locked(connection, identifier)
                intent = frozen.intent
            step = self._step(connection, row)
            inputs = dict(step["inputs"]) if step else {"child": str(intent.pending_tenancy_id)}
            if inputs.get(phase) != previous:
                raise SharedMemberClaimed()
            inputs[phase] = value
            statement = insert(operation_step).values(
                workspace_id=self.workspace,
                operation_id=identifier,
                intent_revision=row["current_intent_revision"],
                intent_event_id=row["current_intent_event_id"],
                command_kind="organization_action",
                contract_version="organization-action-1",
                step_key="apply_lifecycle",
                state="running",
                inputs=inputs,
                execution_generation=1,
                attempt_number=1,
                current_attempt_id=uuid4(),
                effect_knowledge="none",
            )
            changed = connection.scalar(
                statement.on_conflict_do_update(
                    index_elements=[
                        operation_step.c.workspace_id,
                        operation_step.c.operation_id,
                        operation_step.c.intent_revision,
                        operation_step.c.step_key,
                    ],
                    set_={"inputs": inputs},
                    where=operation_step.c.intent_event_id == row["current_intent_event_id"],
                ).returning(operation_step.c.current_attempt_id)
            )
            if changed is None:
                raise SharedMemberClaimed()
            if sending:
                connection.execute(
                    update(operation)
                    .where(operation.c.id == identifier)
                    .values(
                        state="running",
                        stage=(
                            "Transferring tenancy ownership"
                            if intent.action == "transfer_owner"
                            else "Removing shared tenancy member"
                            if intent.action == "remove_member"
                            else "Adding shared tenancy member"
                        ),
                        effect_knowledge="unknown",
                        revision=operation.c.revision + 1,
                        updated_at=self.clock(),
                    )
                )

    # Rebuild the whole policy from worker-published active bindings and its exact previous OCID.
    def _previous(self, connection, tenancy_id, *, consolidated=False):
        shared_profiles = (
            ("workload-1", "consolidated-admin-3", "consolidated-remove-1")
            if consolidated
            else ("workload-1",)
        )
        member_profiles = (
            (*shared_profiles, "compartment-admin-2") if consolidated else shared_profiles
        )
        verified_binding = (
            select(operation_step.c.operation_id)
            .join(audit_event, audit_event.c.id == operation_step.c.intent_event_id)
            .where(
                operation_step.c.workspace_id == tenancy_membership.c.workspace_id,
                operation_step.c.inputs["binding"]["association_id"].astext
                == cast(tenancy_membership.c.id, String),
                operation_step.c.inputs["binding"]["user_ocid"].astext
                == tenancy_membership.c.user_ocid,
                operation_step.c.inputs["binding"]["compartment_ocid"].astext
                == tenancy_membership.c.compartment_ocid,
                operation_step.c.step_key == "apply_lifecycle",
                operation_step.c.state == "verified",
                audit_event.c.kind == "operation_intent",
                audit_event.c.data["intent"]["oci_shared_member"].astext.in_(member_profiles),
            )
            .exists()
        )
        # A former owner kept with existing permissions has no scoped shared-policy grant.
        retained_owner = (
            select(operation_step.c.operation_id)
            .join(
                operation,
                (operation.c.id == operation_step.c.operation_id)
                & (operation.c.workspace_id == operation_step.c.workspace_id)
                & (operation.c.current_intent_event_id == operation_step.c.intent_event_id)
                & (operation.c.current_intent_revision == operation_step.c.intent_revision),
            )
            .join(audit_event, audit_event.c.id == operation_step.c.intent_event_id)
            .where(
                operation_step.c.workspace_id == tenancy_membership.c.workspace_id,
                operation_step.c.inputs["kept_owner"].astext
                == cast(tenancy_membership.c.id, String),
                operation_step.c.step_key == "apply_lifecycle",
                operation_step.c.state == "verified",
                operation.c.state == "succeeded",
                audit_event.c.data["intent"]["oci_owner_transfer"].astext == "owner-transfer-1",
                audit_event.c.data["intent"]["pending_tenancy_id"].astext == str(tenancy_id),
            )
            .exists()
        )
        bindings = connection.execute(
            select(
                tenancy_membership.c.user_ocid,
                tenancy_membership.c.compartment_ocid,
                verified_binding.label("verified"),
            ).where(
                tenancy_membership.c.workspace_id == self.workspace,
                tenancy_membership.c.tenancy_id == tenancy_id,
                tenancy_membership.c.role == "member",
                tenancy_membership.c.status == "active",
                ~retained_owner,
                tenancy_membership.c.imported_access.is_(None),
            )
        ).all()
        if consolidated and any(not verified for _, _, verified in bindings):
            raise ValueError("OCI_SHARED_MEMBER_BINDING_UNVERIFIED")
        grants = tuple((user, compartment) for user, compartment, verified in bindings if verified)
        result = connection.execute(
            select(operation_step.c.inputs["policy"]["ack"].astext)
            .join(
                operation,
                (operation.c.id == operation_step.c.operation_id)
                & (operation.c.workspace_id == operation_step.c.workspace_id)
                & (operation.c.current_intent_event_id == operation_step.c.intent_event_id)
                & (operation.c.current_intent_revision == operation_step.c.intent_revision),
            )
            .join(audit_event, audit_event.c.id == operation_step.c.intent_event_id)
            .where(
                operation_step.c.workspace_id == self.workspace,
                operation_step.c.inputs["child"].astext == str(tenancy_id),
                operation_step.c.inputs["policy"]["ack"].astext.is_not(None),
                audit_event.c.kind == "operation_intent",
                (
                    audit_event.c.data["intent"]["oci_shared_member"].astext.in_(shared_profiles)
                    | (
                        (
                            audit_event.c.data["intent"]["oci_owner_transfer"].astext
                            == "owner-transfer-1"
                        )
                        & operation_step.c.inputs["policy"]["ack"].astext.is_not(None)
                    )
                ),
                audit_event.c.data["intent"]["pending_tenancy_id"].astext == str(tenancy_id),
                operation_step.c.command_kind == "organization_action",
                operation_step.c.contract_version == "organization-action-1",
                operation_step.c.step_key == "apply_lifecycle",
                operation_step.c.state == "verified",
                operation.c.state == "succeeded",
            )
            .order_by(operation.c.completed_at.desc(), operation.c.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        return grants, result

    # Share only the same exact, currently authorized assignment across reads and send fences.
    def run(self, identifier):
        try:
            self._run(identifier)
        except SharedMemberClaimed:
            return
        except Exception:
            self._hold(identifier)

    # Reuse acknowledged IDs on redelivery; a send without an ID never causes a second mutation.
    def _run(self, identifier):
        with self.engine.begin() as connection:
            row, intent, child = self._context(connection, identifier)
            step = self._step(connection, row)
            receipts = dict(step["inputs"]) if step else {}
            retained_removal = getattr(intent, "oci_retained_member_removal", False)
            adopted_removal = (
                getattr(intent.associations[0], "imported_access", None)
                if intent.action == "remove_member"
                else None
            )
            if intent.action == "transfer_owner":
                state = registry_state(connection, self.workspace)
                (plan,) = intent.associations
                (former,) = state.associations(person=plan.person_id, tenant=child["id"])
                recipient, retained = None, None
                if plan.recipient_association_id is not None:
                    (link,) = state.associations(
                        person=plan.recipient_person_id, tenant=child["id"]
                    )
                    if getattr(plan, "recipient_retained_owner", False):
                        retained = retained_owner_access(connection, self.workspace, child, link)
                        if retained is None:
                            raise ValueError("OCI_OWNER_TRANSFER_TARGET_CHANGED")
                        recipient, _, _ = retained
                    elif getattr(plan, "recipient_imported_access", None) is None:
                        _, recipient = member_enrollment(connection, self.workspace, child, link)
                    if recipient is not None and recipient.scim_id != plan.recipient_scim_id:
                        raise ValueError("OCI_OWNER_TRANSFER_TARGET_CHANGED")
                grants, policy_id = self._previous(connection, child["id"], consolidated=True)
            elif intent.action == "remove_member":
                source = (
                    connection.execute(
                        select(tenancy_membership).where(
                            tenancy_membership.c.workspace_id == self.workspace,
                            tenancy_membership.c.id == intent.pending_association_id,
                        )
                    )
                    .mappings()
                    .one()
                )
                if retained_removal or adopted_removal is not None:
                    state = registry_state(connection, self.workspace)
                    owners = tuple(
                        a
                        for a in state.associations(tenant=child["id"])
                        if a["role"] == "owner" and a["status"] == "active"
                    )
                    if len(owners) != 1:
                        raise ValueError("OCI_SHARED_TARGET_CHANGED")
                    (owner,) = owners
                    if retained_removal:
                        retained = retained_owner_access(connection, self.workspace, child, source)
                        if retained is None:
                            raise ValueError("OCI_SHARED_TARGET_CHANGED")
                else:
                    enrollment, binding = member_enrollment(
                        connection, self.workspace, child, source
                    )
                    if enrollment != intent.oci_member_enrollment_operation:
                        raise ValueError("OCI_SHARED_TARGET_CHANGED")
            if (
                intent.action != "transfer_owner"
                and not retained_removal
                and adopted_removal is None
            ):
                per_member = intent.oci_shared_member == "compartment-admin-2"
                consolidated = intent.oci_shared_member in {
                    "consolidated-admin-3",
                    "consolidated-remove-1",
                }
                prior_grants, policy_ocid = (
                    ((), None)
                    if per_member
                    else self._previous(connection, child["id"], consolidated=consolidated)
                )
        if intent.action == "transfer_owner":
            supports_retained = {"retained": retained} if retained else {}
            run_owner_transfer(
                self,
                identifier,
                intent,
                child,
                former,
                recipient,
                receipts,
                grants,
                policy_id,
                **supports_retained,
            )
            return
        if retained_removal:
            run_retained_member_removal(self, identifier, child, owner, retained, receipts)
            return
        assignment = SimpleNamespace(**child, tenancy_id=child["id"])

        # Recheck local authority and exact accepted assignment outside every provider call.
        def guard():
            with self.engine.begin() as connection:
                self._context(connection, identifier)

        identity, users, current = self.runtime.shared_member_clients(
            assignment, guard, domain=True
        )
        if adopted_removal is not None:
            genesis, _ = self.runtime.source(self.runtime._configuration_signer(assignment))
            current_owner = prove_current_oci_owner(self, owner, genesis, identity, users, current)
            protected = (genesis.signer.subject, genesis.recovery.subject, current_owner)

            # Reuse the normal exact-account fence and reconcile any possible prior delete.
            def fence_adopted():
                current()
                self._checkpoint(identifier, "user", None, {"sent": True}, sending=True)

            # Capture the exact removed user's SCIM ID before independent absence is published.
            def capture_adopted(value):
                self._checkpoint(identifier, "user", {"sent": True}, {"ack": value})

            binding = retire_adopted_member(
                users,
                adopted_removal,
                protected,
                receipts.get("user"),
                current,
                fence_adopted,
                capture_adopted,
                purpose="member",
            )
            self._publish_removal(identifier, binding, None)
            return
        if intent.action == "remove_member":
            self._remove(
                identifier,
                intent,
                binding,
                identity,
                users,
                prior_grants,
                policy_ocid,
                receipts,
                current,
            )
            return
        request = ChildUserRequest(
            workspace_id=self.workspace,
            operation_id=identifier,
            purpose="member",
            user_name=intent.email_contacts.owner.original_email,
            display_name=intent.target.display_name,
            contact=intent.email_contacts.owner,
            member_full_capabilities=True if per_member or consolidated else None,
        )
        paths = child_compartments(identity, child["tenancy_ocid"], child["name"], current)
        choices = {path.ocid: (path.name, parent) for path, parent in paths}
        selected = intent.existing_compartment_ocid or intent.parent_compartment_ocid
        if selected not in choices:
            raise ValueError("OCI_COMPARTMENT_SCOPE_UNVERIFIED")
        # Accepted legacy work retains its original consolidated workload grant and capacity check.
        previous, etag, policy_options = (), None, {}
        if per_member:
            policy_options = {
                "name": access.member_policy_name(intent.pending_association_id),
                "description": access.MEMBER_DESCRIPTION,
            }
        else:
            # Check policy capacity before creating a compartment or identity.
            if consolidated:
                if len(prior_grants) >= 50:
                    raise ValueError("OCI_SHARED_POLICY_LIMIT")
                previous = (
                    access.VACANT_STATEMENTS
                    if policy_ocid and not prior_grants
                    else access.consolidated_statements(prior_grants)
                )
            else:
                previous = access.workload_statements(prior_grants)
                scopes = {compartment for _, compartment in prior_grants}
                scope_count = (
                    len(scopes) + 1
                    if intent.existing_compartment_ocid is None
                    else len(scopes | {selected})
                )
                if scope_count * len(access.FAMILIES) > 50:
                    raise ValueError("OCI_SHARED_POLICY_LIMIT")
            if not receipts.get("policy"):
                etag = access.preflight_policy(
                    identity, child["tenancy_ocid"], policy_ocid, previous, current
                )

        # A stable signer is verified immediately before recording the committed send fence.
        def fence(phase):
            current()
            self._checkpoint(identifier, phase, None, {"sent": True}, sending=True)

        # Store the provider acknowledgement before any independent verification reads.
        def capture(phase, result):
            self._checkpoint(identifier, phase, {"sent": True}, {"ack": result})

        compartment = intent.existing_compartment_ocid
        if compartment:
            name, parent = choices[compartment]
        else:
            name, parent = intent.compartment_name, intent.parent_compartment_ocid
            compartment = self._ack(receipts, "compartment") or create_member_compartment(
                identity,
                identifier,
                paths,
                parent,
                name,
                before_send=lambda: fence("compartment"),
                capture=lambda result: capture("compartment", result),
            )
            verify_member_compartment(identity, identifier, compartment, parent, name, current)
        member = self._ack(receipts, "user")
        binding = (
            ChildUserBinding.model_validate(member)
            if member
            else users.create(
                request,
                scope_verified=True,
                before_send=lambda: fence("user"),
                capture_receipt=lambda result: capture("user", result.model_dump(mode="json")),
            )
        )
        users.inspect(binding, request, read_guard=current, acknowledged_create=True)
        grants = (*prior_grants, (binding.user_ocid, compartment))
        if per_member:
            statements = access.member_statements(binding.user_ocid, compartment)
        elif consolidated:
            statements = access.consolidated_statements(grants)
        else:
            statements = access.workload_statements(grants)
        policy = self._ack(receipts, "policy") or access.write_policy(
            identity,
            child["tenancy_ocid"],
            identifier,
            policy_ocid,
            statements,
            etag,
            lambda: fence("policy"),
            lambda result: capture("policy", result),
            **policy_options,
        )
        access.verify_policy(
            identity,
            child["tenancy_ocid"],
            policy,
            statements,
            previous,
            current,
            acknowledged_create=policy_ocid is None,
            **policy_options,
        )
        current()
        self._publish(identifier, binding.user_ocid, compartment, parent, name)

    # Revoke the exact shared statement before sending the account deletion.
    def _remove(
        self, identifier, intent, binding, identity, users, grants, policy_ocid, receipts, current
    ):
        member = (binding.user_ocid, intent.associations[0].compartment_ocid)
        child = intent.target.tenancy_ocid
        if not policy_ocid or grants.count(member) != 1 or users.scope != binding.scope:
            raise ValueError("OCI_SHARED_TARGET_CHANGED")
        previous = access.consolidated_statements(grants)
        desired = (
            access.consolidated_statements(grant for grant in grants if grant != member)
            or access.VACANT_STATEMENTS
        )
        policy_receipt = receipts.get("policy")
        user_receipt = receipts.get("user")
        if not user_receipt:
            require_member_identity(users, binding, current)

        # Recheck the current scope immediately before each new durable send fence.
        def fence(phase):
            current()
            self._checkpoint(identifier, phase, None, {"sent": True}, sending=True)

        # Retain the exact provider target before independent readback.
        def capture(phase, result):
            self._checkpoint(identifier, phase, {"sent": True}, {"ack": result})

        if policy_receipt is None:
            etag = access.preflight_policy(identity, child, policy_ocid, previous, current)
            access.write_policy(
                identity,
                child,
                identifier,
                policy_ocid,
                desired,
                etag,
                lambda: fence("policy"),
                lambda result: capture("policy", result),
            )
        elif policy_receipt.get("ack", policy_ocid) != policy_ocid:
            raise ValueError("OCI_SHARED_POLICY_BINDING_CHANGED")
        access.verify_policy(identity, child, policy_ocid, desired, previous, current)
        if policy_receipt == {"sent": True}:
            capture("policy", policy_ocid)
        if user_receipt is None:
            etag = require_member_identity(users, binding, current)
            delete_member_identity(
                users,
                binding,
                etag,
                lambda: fence("user"),
                lambda identifier: capture("user", identifier),
            )
        elif user_receipt.get("ack", binding.scim_id) != binding.scim_id:
            raise ValueError("OCI_SHARED_TARGET_CHANGED")
        verify_member_absent(users, binding, current)
        if user_receipt == {"sent": True}:
            capture("user", binding.scim_id)
        current()
        self._publish_removal(identifier, binding, policy_ocid)

    # Preserve compartment and person history while retiring the exact verified association.
    def _publish_removal(self, identifier, binding, policy_ocid):
        with self.engine.begin() as connection:
            row, intent, _ = self._context(connection, identifier)
            step = self._step(connection, row)
            receipts = step["inputs"]
            if getattr(intent, "oci_retained_member_removal", False):
                valid = receipts.get("outgoing") == {"ack": binding.scim_id} and (
                    binding.adopted is True
                    and binding.purpose == "owner"
                    or bool(receipts.get("former_group", {}).get("ack"))
                    and bool(receipts.get("former_role", {}).get("ack"))
                )
            elif getattr(intent.associations[0], "imported_access", None) is not None:
                valid = receipts.get("user") == {"ack": binding.scim_id}
            else:
                valid = receipts.get("policy") == {"ack": policy_ocid} and receipts.get("user") == {
                    "ack": binding.scim_id
                }
            if not valid:
                raise ValueError("OCI_SHARED_REMOVAL_ACK_UNVERIFIED")
            stamp = self.clock()
            evidence_id, outcome = self._outcome(
                connection, identifier, stamp, "OCI_SHARED_MEMBER_VERIFIED", action=intent.action
            )
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "apply_lifecycle",
                )
                .values(
                    state="verified",
                    effect_knowledge="known",
                    verified_at=stamp,
                    last_outcome=outcome,
                    evidence_event_id=evidence_id,
                    inputs={**step["inputs"], "removed": str(intent.pending_association_id)},
                )
            )
            connection.execute(
                update(tenancy_membership)
                .where(
                    tenancy_membership.c.workspace_id == self.workspace,
                    tenancy_membership.c.id == intent.pending_association_id,
                )
                .values(
                    status="removed",
                    cleanup_required=True,
                    updated_at=stamp,
                    revision=tenancy_membership.c.revision + 1,
                )
            )
            self._release(connection, row, intent, stamp, succeeded=True)

    # Publish an exact owner handoff in one transaction after worker-held administrator evidence.
    def _publish_transfer(self, identifier, subject, root_policy):
        with self.engine.begin() as connection:
            row, intent, _ = self._context(connection, identifier)
            step = self._step(connection, row)
            (plan,) = intent.associations
            receipts = step["inputs"]
            keep = plan.former_owner_disposition == "keep_member"
            if (
                receipts.get("recipient") != {"ack": subject.model_dump(mode="json")}
                or not receipts.get("group", {}).get("ack")
                or not receipts.get("role", {}).get("ack")
                or (
                    plan.recipient_association_id
                    and not getattr(plan, "recipient_retained_owner", False)
                    and getattr(plan, "recipient_imported_access", None) is None
                    and not receipts.get("policy", {}).get("ack")
                )
                or (not keep and not receipts.get("outgoing", {}).get("ack"))
            ):
                raise ValueError("OCI_OWNER_TRANSFER_EVIDENCE_REQUIRED")
            if (
                keep
                and (
                    getattr(plan, "recipient_retained_owner", False)
                    or getattr(plan, "recipient_imported_access", None) is not None
                )
                and row["state"] == "queued"
            ):
                # Both grants already exist. Advance locally so publication can use the worker
                # guard without recording a provider mutation that never occurred.
                connection.execute(
                    update(operation)
                    .where(operation.c.id == identifier, operation.c.state == "queued")
                    .values(
                        state="running", revision=operation.c.revision + 1, updated_at=self.clock()
                    )
                )
            stamp = self.clock()
            evidence_id, outcome = self._outcome(
                connection, identifier, stamp, "OCI_OWNER_TRANSFER_VERIFIED", action=intent.action
            )
            evidence = {
                **receipts,
                "new_owner": str(plan.new_association_id),
                "kept_owner": str(plan.id) if keep else None,
                "root_policy": root_policy,
            }
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "apply_lifecycle",
                )
                .values(
                    state="verified",
                    effect_knowledge="known",
                    verified_at=stamp,
                    last_outcome=outcome,
                    evidence_event_id=evidence_id,
                    inputs=evidence,
                )
            )
            # Remove the prior owner from the unique ownership slot before inserting its successor.
            connection.execute(
                update(tenancy_membership)
                .where(
                    tenancy_membership.c.workspace_id == self.workspace,
                    tenancy_membership.c.id == plan.id,
                )
                .values(
                    role="member" if keep else "owner",
                    status="active" if keep else "removed",
                    cleanup_required=not keep,
                    updated_at=stamp,
                    revision=tenancy_membership.c.revision + 1,
                )
            )
            if plan.recipient_association_id is not None:
                connection.execute(
                    update(tenancy_membership)
                    .where(
                        tenancy_membership.c.workspace_id == self.workspace,
                        tenancy_membership.c.id == plan.recipient_association_id,
                    )
                    .values(
                        status="removed",
                        updated_at=stamp,
                        revision=tenancy_membership.c.revision + 1,
                    )
                )
            connection.execute(
                tenancy_membership.insert().values(
                    workspace_id=self.workspace,
                    id=plan.new_association_id,
                    tenancy_id=plan.tenancy_id,
                    person_id=plan.recipient_person_id,
                    role="owner",
                    status="active",
                    user_ocid=subject.user_ocid,
                    compartment_ocid=plan.tenancy_ocid,
                    compartment_name="Root compartment",
                    imported_access=(
                        plan.recipient_imported_access.model_dump(mode="json")
                        if getattr(plan, "recipient_imported_access", None) is not None
                        else None
                    ),
                    created_at=row["accepted_at"],
                    updated_at=stamp,
                )
            )
            self._release(connection, row, intent, stamp, succeeded=True)

    # Without an exact acknowledged identifier, only an operator can settle an uncertain send.
    def _ack(self, receipts, phase):
        receipt = receipts.get(phase)
        if receipt and not receipt.get("ack"):
            raise ValueError("OCI_SHARED_WRITE_UNCERTAIN")
        return receipt["ack"] if receipt else None

    # Final local bindings and release are atomic after all independent readbacks pass.
    def _publish(self, identifier, user, compartment, parent, name):
        with self.engine.begin() as connection:
            row, intent, child = self._context(connection, identifier)
            step = self._step(connection, row)
            stamp = self.clock()
            result = dict(
                user_ocid=user,
                compartment_ocid=compartment,
                parent_compartment_ocid=parent,
                compartment_name=name,
                association_id=str(intent.pending_association_id),
            )
            evidence_id, outcome = self._outcome(
                connection,
                identifier,
                stamp,
                "OCI_SHARED_MEMBER_VERIFIED",
            )
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "apply_lifecycle",
                )
                .values(
                    state="verified",
                    effect_knowledge="known",
                    verified_at=stamp,
                    last_outcome=outcome,
                    evidence_event_id=evidence_id,
                    inputs={**step["inputs"], "binding": result},
                )
            )
            if not step["inputs"]["policy"].get("ack"):
                raise ValueError("OCI_SHARED_POLICY_ACK_UNVERIFIED")
            connection.execute(
                tenancy_membership.insert().values(
                    workspace_id=self.workspace,
                    id=intent.pending_association_id,
                    tenancy_id=child["id"],
                    person_id=intent.target.person_id,
                    role="member",
                    status="active",
                    user_ocid=user,
                    compartment_ocid=compartment,
                    parent_compartment_ocid=parent,
                    compartment_name=name,
                    operation_id=None,
                    created_at=row["accepted_at"],
                    updated_at=stamp,
                )
            )
            self._release(connection, row, intent, stamp, succeeded=True)

    # Definite preflight failure releases the reservations; partial or unknown effects stay held.
    def _hold(self, identifier):
        with self.engine.begin() as connection:
            try:
                row, frozen = self._locked(connection, identifier)
            except SharedMemberClaimed:
                return
            step = self._step(connection, row)
            stamp = self.clock()
            if step is None:
                self._outcome(
                    connection,
                    identifier,
                    stamp,
                    "OCI_OWNER_TRANSFER_FAILED"
                    if frozen.intent.action == "transfer_owner"
                    else "OCI_SHARED_MEMBER_FAILED",
                    action=frozen.intent.action,
                )
                self._release(connection, row, frozen.intent, stamp, succeeded=False)
                return
            evidence_id, outcome = self._outcome(
                connection,
                identifier,
                stamp,
                "OCI_OWNER_TRANSFER_UNVERIFIED"
                if frozen.intent.action == "transfer_owner"
                else "OCI_SHARED_MEMBER_UNVERIFIED",
                action=frozen.intent.action,
            )
            connection.execute(
                update(operation)
                .where(operation.c.id == identifier)
                .values(
                    state="needs_attention",
                    stage=(
                        "Owner transfer needs verification"
                        if frozen.intent.action == "transfer_owner"
                        else "Shared member removal needs verification"
                        if frozen.intent.action == "remove_member"
                        else "Shared member setup needs verification"
                    ),
                    revision=operation.c.revision + 1,
                    updated_at=stamp,
                )
            )
            connection.execute(
                update(operation_step)
                .where(
                    operation_step.c.workspace_id == self.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == "apply_lifecycle",
                )
                .values(
                    state="needs_attention", last_outcome=outcome, evidence_event_id=evidence_id
                )
            )

            notifications = getattr(self.authority, "notifications", None)
            if notifications is not None:
                notifications.stage_operation(connection, row, stamp)

    # Publish a sanitized audit outcome; private OCI IDs remain in the protected step inputs.
    def _outcome(self, connection, identifier, stamp, code, *, action="join_shared"):
        data = OrganizationActionOutcome(
            action=action,
            provider_mode="oci",
            safe_code=code,
            verified_at=stamp
            if code in {"OCI_SHARED_MEMBER_VERIFIED", "OCI_OWNER_TRANSFER_VERIFIED"}
            else None,
        ).model_dump(mode="json")
        evidence_id = uuid4()
        worker = "otm-worker:organization"
        connection.execute(
            audit_event.insert().values(
                id=evidence_id,
                workspace_id=self.workspace,
                operation_id=identifier,
                actor=worker,
                actor_subject=worker,
                actor_snapshot={"kind": "worker", "subject": "organization"},
                kind="organization_action_outcome",
                at=stamp,
                contract_version="organization-action-1",
                data=data,
                data_hash=canonical_hash(data),
            )
        )
        return evidence_id, data

    # Only this operation's person and child reservations may be released.
    def _release(self, connection, row, intent, stamp, *, succeeded):
        identifier = row["id"]
        removing = intent.action == "remove_member"
        transferring = intent.action == "transfer_owner"
        stage = (
            (
                "Tenancy owner transfer verified"
                if succeeded
                else "Tenancy owner transfer failed before changes"
            )
            if transferring
            else "Shared member removal verified"
            if succeeded and removing
            else "Shared member access verified"
            if succeeded
            else "Shared member removal failed before changes"
            if removing
            else "Shared member setup failed before changes"
        )
        connection.execute(
            update(operation)
            .where(operation.c.id == identifier)
            .values(
                state="succeeded" if succeeded else "failed",
                stage=stage,
                effect_knowledge="known" if succeeded else "none",
                completed_at=stamp,
                revision=operation.c.revision + 1,
                updated_at=stamp,
            )
        )
        notifications = getattr(self.authority, "notifications", None)
        if notifications is not None:
            notifications.stage_operation(connection, row, stamp)
        connection.execute(
            update(tenancy)
            .where(
                tenancy.c.workspace_id == self.workspace,
                tenancy.c.id == intent.pending_tenancy_id,
                tenancy.c.operation_id == identifier,
            )
            .values(operation_id=None, updated_at=stamp)
        )
        connection.execute(
            update(org_person)
            .where(
                org_person.c.workspace_id == self.workspace,
                org_person.c.id.in_(
                    (intent.target.person_id, intent.associations[0].recipient_person_id)
                    if transferring
                    else (intent.target.person_id,)
                ),
                org_person.c.pending_operation_id == identifier,
            )
            .values(
                pending_operation_id=None,
                **(
                    {"setup_required": False}
                    if succeeded and not removing and not transferring
                    else {}
                ),
            )
        )
        connection.execute(
            update(org_workspace)
            .where(org_workspace.c.id == self.workspace)
            .values(
                registry_revision=org_workspace.c.registry_revision + 1,
            )
        )
