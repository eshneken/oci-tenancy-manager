"""OCI admission over the existing organization locks, review and operation history."""

import re
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import oci
from oci.regions import REGIONS
from sqlalchemy import select, update

from otm.auth.service import SessionFailure
from otm.configuration.service import current_baseline, require_published_baseline
from otm.operations.contracts import IntentEventData, canonical_hash
from otm.organization.review_rules import has_valid_accountability
from otm.providers.baseline_oci import OciBaselineQualifier
from otm.providers.creation_contracts import ChildCreationRequest, ImportedChildBinding
from otm.providers.discovery_oci import DiscoverySnapshot
from otm.providers.import_invitation_oci import (
    ImportInvitationAccessRequired,
    ensure_import_invitation,
)
from otm.providers.import_parent_oci import observe_import_parent
from otm.providers.inspection_contracts import InspectionTarget
from otm.providers.name_availability_oci import NameAvailabilityUnavailable
from otm.secrets.names import TENANCY_NAME_PATTERN
from otm.storage.organization import OrganizationConflict
from otm.storage.read_snapshot import read_snapshot
from otm.storage.tables import (
    administrator,
    audit_event,
    operation,
    operation_step,
    org_person,
    org_workspace,
    tenancy,
)
from otm.tenancies.contracts import (
    ActionReceipt,
    FrozenAssociation,
    ImportConnectionRequest,
    ImportDestination,
    LifecycleTarget,
    OrganizationIntent,
)
from otm.tenancies.directory import person_workflow, registry_state
from otm.tenancies.member_enrollment_oci import member_enrollment
from otm.tenancies.owner_transfer_plan_oci import freeze_owner_transfer
from otm.tenancies.owner_transfer_source_oci import retained_owner_access
from otm.tenancies.signing_keys import require_signing_admission
from otm.tenancies.workflows import OrganizationWorkflows, require_context

SHARED_MEMBER_PROFILE = "consolidated-admin-3"


# Share organization decisions while selecting explicit OCI lifecycle handlers.
class OciOrganizationWorkflows(OrganizationWorkflows):
    # Configuration and discovery are server-owned; queue messages contain only the operation UUID.
    def __init__(
        self, store, settings_loader, discovery_factory, enqueuer, onboarding, *, name_check=None
    ):
        settings = settings_loader()
        super().__init__(store, enqueuer=enqueuer, mail_policy=settings.mail_policy())
        self.settings_loader, self.discovery_factory = settings_loader, discovery_factory
        self.onboarding_service, self.mode = onboarding, "oci"
        self.facade = self
        self.name_check = name_check
        self.import_organizations = None
        self.import_invitations = None
        self.shared_member_clients = None
        self.termination = None

    # Expose the existing confirmation only for a managed child with sealed OCI lineage.
    def _deletion_plan(self, connection, state, identifier):
        if self.termination is None:
            raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")
        return self.termination.plan(connection, state, identifier)

    # Old clients cannot authorize the extra OCI user deletion effects with stale confirmation.
    def _confirm_deletion(self, command):
        super()._confirm_deletion(command)
        if self.termination.users_enabled and command.confirm_oci_user_purge is not True:
            raise OrganizationConflict("TENANCY_DELETION_CONFIRMATION_REQUIRED")

    # Revalidate private controls without trusting any policy/profile fields from the browser.
    def profile(self, *, writing=False):
        settings = self.settings_loader()
        profile = settings.oci_creation
        if (
            settings.provider_mode != "oci"
            or profile is None
            or settings.oci is None
            or writing
            and (not profile.enabled or not profile.allow_oracle_security_notices)
            or writing
            and (settings.recovery_console is None or profile.billing_currency is None)
        ):
            raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")
        return settings, profile

    # Parent and organization are exact immutable bindings, including for authenticated
    # read-only menus.
    def snapshot(self, settings, profile):
        result = DiscoverySnapshot.model_validate(self.discovery_factory().discover())
        if (
            result.parent_tenancy_ocid != settings.oci.tenancy_ocid
            or result.organization_id != profile.organization_id
        ):
            raise OrganizationConflict("OCI_PARENT_CONTEXT_CHANGED")
        return result

    # Fetch subscribed regions outside the database snapshot, while preserving all existing UI
    # context.
    def preview(self, principal, identifier, review_id=None):
        self.store._principal(principal)
        settings, profile = self.profile()
        snapshot = self.snapshot(settings, profile)
        result = super().preview(principal, identifier, review_id)
        actions = result.actions
        changes = {}
        if (
            not profile.enabled
            or not profile.allow_oracle_security_notices
            or settings.recovery_console is None
            or profile.billing_currency is None
        ):
            actions = tuple(
                action for action in actions if action not in {"create_tenancy", "import_tenancy"}
            )
        else:
            changes["creation_regions"] = snapshot.regions
        if "import_tenancy" in actions:
            if self.import_organizations is None:
                actions = tuple(action for action in actions if action != "import_tenancy")
            else:
                changes["import_destination"] = ImportDestination(
                    parent_tenancy_ocid=settings.oci.tenancy_ocid,
                    region=settings.oci.region,
                )
        if actions != result.actions:
            changes["actions"] = actions
        return result.model_copy(update=changes)

    # Check the selected owner and exact child locally before each read or final dispatch.
    def _import_review(self, connection, workspace, identifier, command):
        state = registry_state(connection, workspace)
        require_context(state, command.context)
        view = person_workflow(state, identifier, mode="oci", review_id=command.review_id)
        require_published_baseline(connection, workspace, mode="oci")
        if "import_tenancy" not in view.actions or any(
            child["tenancy_ocid"] == command.tenancy_ocid for child in state.tenancies.values()
        ):
            raise OrganizationConflict("ORGANIZATION_ACTION_UNAVAILABLE")
        return state

    # Use only the configured parent signer, with an immutable audit reservation before egress.
    def import_invitation(self, principal, identifier, command):
        if self.import_invitations is None:
            raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")
        settings, profile = self.profile(writing=True)
        target = InspectionTarget(
            organization_id=profile.organization_id,
            parent_tenancy_ocid=settings.oci.tenancy_ocid,
            tenancy_ocid=command.tenancy_ocid,
        )
        if target.tenancy_ocid == target.parent_tenancy_ocid:
            raise OrganizationConflict("OCI_IMPORT_TARGET_REQUIRED")
        scope = target.model_dump(mode="json")

        # Recheck the write switch and current reviewed context before every provider attempt.
        def guard():
            workspace = self.store._principal(principal)
            if self.profile(writing=True) != (settings, profile):
                raise OrganizationConflict("OCI_PARENT_CONTEXT_CHANGED")
            with read_snapshot(self.store.engine) as connection:
                self._import_review(connection, workspace, identifier, command)

        # Correlate an immutable sender acknowledgement without putting provider IDs in audit.
        def receipt_digest(workspace, key, sender_id):
            return canonical_hash(
                dict(workspace=workspace, target=scope, key=str(key), sender_id=sender_id)
            )

        # Serialize one outstanding invitation per exact parent and child, across operators.
        def reserve(terminal_ids):
            with self.store._write(principal) as (connection, workspace, at):
                self.store._workspace(connection, workspace, lock=True)
                if self.profile(writing=True) != (settings, profile):
                    raise OrganizationConflict("OCI_PARENT_CONTEXT_CHANGED")
                state = self._import_review(connection, workspace, identifier, command)
                digest = canonical_hash(dict(workspace=workspace, target=scope))
                existing = (
                    connection.execute(
                        select(audit_event.c.data, audit_event.c.data_hash, audit_event.c.at)
                        .where(
                            audit_event.c.workspace_id == workspace,
                            audit_event.c.kind == "organization_review_decided",
                            audit_event.c.data["request_digest"].astext == digest,
                            audit_event.c.data["action"].astext == "send_import_invitation",
                        )
                        .order_by(audit_event.c.at.desc(), audit_event.c.id.desc())
                        .limit(1)
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing is not None:
                    if existing["data_hash"] != canonical_hash(existing["data"]):
                        raise OrganizationConflict("OCI_IMPORT_INVITATION_UNVERIFIED")
                    previous = UUID(existing["data"]["request_key"])
                    if not terminal_ids:
                        return None
                    acknowledged = (
                        connection.execute(
                            select(audit_event.c.data, audit_event.c.data_hash)
                            .where(
                                audit_event.c.workspace_id == workspace,
                                audit_event.c.kind == "organization_review_decided",
                                audit_event.c.data["action"].astext
                                == "acknowledge_import_invitation",
                                audit_event.c.data["request_digest"].astext.in_(
                                    receipt_digest(workspace, previous, sender_id)
                                    for sender_id in terminal_ids
                                ),
                            )
                            .limit(1)
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if acknowledged is None:
                        return None
                    if acknowledged["data_hash"] != canonical_hash(acknowledged["data"]):
                        raise OrganizationConflict("OCI_IMPORT_INVITATION_UNVERIFIED")
                    at = max(at, existing["at"] + timedelta(microseconds=1))
                key = uuid4()
                self.store._audit(
                    connection,
                    workspace,
                    principal.actor,
                    "organization_review_decided",
                    at,
                    state.config,
                    action="send_import_invitation",
                    person_id=identifier,
                    review_id=command.review_id,
                    request_key=key,
                    request_digest=digest,
                    applied_version_id=command.context.applied_version_id,
                )
                return key

        # Save the exact accepted sender ID correlation before asking OCI for independent readback.
        def acknowledge(key, sender_id):
            with self.store._write(principal) as (connection, workspace, at):
                state = self._import_review(connection, workspace, identifier, command)
                self.store._audit(
                    connection,
                    workspace,
                    principal.actor,
                    "organization_review_decided",
                    at,
                    state.config,
                    action="acknowledge_import_invitation",
                    person_id=identifier,
                    review_id=command.review_id,
                    request_key=uuid4(),
                    request_digest=receipt_digest(workspace, key, sender_id),
                    applied_version_id=command.context.applied_version_id,
                )

        guard()
        try:
            return ensure_import_invitation(
                self.import_invitations,
                target,
                guard,
                None if command.observe_only else reserve,
                acknowledge,
                tenancy_name=command.tenancy_name,
            )
        except ImportInvitationAccessRequired:
            raise OrganizationConflict("OCI_IMPORT_INVITATION_ACCESS_REQUIRED") from None
        except ValueError as error:
            code = str(error)
            if code == "OCI_IMPORT_INVITATION_NAME_REQUIRED":
                raise OrganizationConflict(code) from None
            raise OrganizationConflict("OCI_IMPORT_INVITATION_UNVERIFIED") from None
        except oci.exceptions.ServiceError:
            raise OrganizationConflict("OCI_IMPORT_INVITATION_UNVERIFIED") from None

    # Check membership using only the configured parent signer and a current eligible owner.
    def check_import_connection(self, principal, identifier, command):
        if self.import_organizations is None:
            raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")
        settings, profile = self.profile()
        target = InspectionTarget(
            organization_id=profile.organization_id,
            parent_tenancy_ocid=settings.oci.tenancy_ocid,
            tenancy_ocid=command.tenancy_ocid,
        )

        # Release the database snapshot before OCI I/O and repeat local authorization on retry.
        def authorize():
            workspace = self.store._principal(principal)
            if self.profile() != (settings, profile):
                raise OrganizationConflict("OCI_PARENT_CONTEXT_CHANGED")
            with read_snapshot(self.store.engine) as connection:
                self._import_review(connection, workspace, identifier, command)

        authorize()
        try:
            return observe_import_parent(
                self.import_organizations, target, authorize, self.store.clock
            )
        except ValueError:
            raise OrganizationConflict("OCI_IMPORT_ATTACHMENT_UNVERIFIED") from None

    # Separate the approved Oracle activation/account-contact exception from ordinary Atlas mail.
    def _email_contacts(self, connection, principal, owner_email, people=None):
        contacts = super()._email_contacts(connection, principal, owner_email, people)
        settings, _ = self.profile()
        return contacts.model_copy(
            update={
                "activation": settings.activation_mail_policy().route(
                    contacts.activation.original_email
                )
            }
        )

    # An accepted request replays locally before discovery; new creation rechecks all
    # authority in SQL.
    def act(self, principal, command):
        if command.action == "import_tenancy":
            return self._admit_import(principal, command)
        if command.action != "create_tenancy":
            return super().act(principal, command)
        workspace = self.store._principal(principal)
        with read_snapshot(self.store.engine) as connection:
            prior = self._replay(connection, workspace, principal.actor, command)
            if prior:
                return prior
        settings, profile = self.profile(writing=True)
        # Authorize the target/context and reject local conflicts before any public lookup.
        if (
            not isinstance(command.name, str)
            or re.fullmatch(TENANCY_NAME_PATTERN, command.name) is None
        ):
            raise OrganizationConflict("VALID_CREATE_NAME_REQUIRED")
        with read_snapshot(self.store.engine) as connection:
            current_state = registry_state(connection, workspace)
            require_context(current_state, command.context)
            current_view = person_workflow(
                current_state, command.person_id, mode="oci", review_id=command.review_id
            )
            if "create_tenancy" not in current_view.actions or not has_valid_accountability(
                current_state.people[command.person_id], current_state.config
            ):
                raise OrganizationConflict("ORGANIZATION_ACTION_UNAVAILABLE")
            if any(
                t["name"].casefold() == command.name.casefold()
                and t["status"] not in {"terminated", "cancelled"}
                for t in current_state.tenancies.values()
            ):
                raise OrganizationConflict("DISTINCT_TENANCY_NAME_REQUIRED")
        # No SQL transaction or OCI signer spans the candidate-only network request. Admission
        # below rechecks the live grant, context, configuration and uniqueness after this hint.
        try:
            if self.name_check is None:
                raise NameAvailabilityUnavailable("OCI_NAME_CHECK_UNAVAILABLE")
            available = self.name_check(command.name)
        except Exception:
            available = None
        # A concurrent identical submission may have committed while this public read was in flight.
        with read_snapshot(self.store.engine) as connection:
            prior = self._replay(connection, workspace, principal.actor, command)
            if prior:
                return prior
        if available is False:
            raise OrganizationConflict("DISTINCT_TENANCY_NAME_REQUIRED")
        if available is not True:
            raise OrganizationConflict("OCI_NAME_CHECK_UNAVAILABLE")
        snapshot = self.snapshot(settings, profile)
        with self.store._write(principal) as (connection, workspace, at):
            self.store._workspace(connection, workspace, lock=True)
            prior = self._replay(connection, workspace, principal.actor, command)
            if prior:
                return prior
            state = registry_state(connection, workspace)
            require_context(state, command.context)
            view = person_workflow(
                state, command.person_id, mode="oci", review_id=command.review_id
            )
            person = state.people[command.person_id]
            if "create_tenancy" not in view.actions or not has_valid_accountability(
                person, state.config
            ):
                raise OrganizationConflict("ORGANIZATION_ACTION_UNAVAILABLE")
            current, current_profile = self.profile(writing=True)
            if current != settings or current_profile != profile:
                raise OrganizationConflict("OCI_PARENT_CONTEXT_CHANGED")
            require_published_baseline(connection, workspace, mode="oci")
            baseline = current_baseline(connection, workspace)
            # Recheck historical publications against the current provider before any durable work.
            try:
                OciBaselineQualifier().qualify(baseline.content)
            except ValueError:
                raise OrganizationConflict("BASELINE_OCI_UNSUPPORTED") from None
            if baseline.content.budget_currency != current_profile.billing_currency:
                raise OrganizationConflict("BASELINE_BILLING_CURRENCY_MISMATCH")
            identifier, event_id = uuid4(), uuid4()
            contacts = self._email_contacts(connection, principal, person.email)
            current.activation_mail_policy().guard(contacts.activation)
            current.mail_policy().guard(contacts.owner)
            if contacts.owner.original_email is None:
                raise OrganizationConflict("OCI_OWNER_EMAIL_REQUIRED")
            try:
                request = ChildCreationRequest(
                    request_key=identifier,
                    name=command.name,
                    home_region=command.home_region,
                    activation=contacts.activation,
                )
            except ValueError:
                raise OrganizationConflict("VALID_CREATE_NAME_REQUIRED") from None
            if request.home_region not in {r.identifier for r in snapshot.regions}:
                raise OrganizationConflict("PARENT_SUBSCRIBED_REGION_REQUIRED")
            names = (
                connection.execute(
                    select(audit_event.c.data["intent"]["name"].astext)
                    .join(operation, operation.c.current_intent_event_id == audit_event.c.id)
                    .where(
                        operation.c.workspace_id == workspace,
                        operation.c.kind == "organization_action",
                        operation.c.state.not_in(("succeeded", "cancelled")),
                        ~(
                            (operation.c.state == "failed")
                            & operation.c.id.in_(
                                select(operation_step.c.operation_id).where(
                                    operation_step.c.workspace_id == workspace,
                                    operation_step.c.step_key == "oci:create_child",
                                    operation_step.c.contract_version == "oci-creation-1",
                                    operation_step.c.last_outcome["safe_code"].astext
                                    == "OCI_CREATE_NAME_TAKEN",
                                )
                            )
                        ),
                        audit_event.c.data["intent"]["onboarding_version"].astext == "5",
                    )
                )
                .scalars()
                .all()
            )
            if (
                request.name in names
                or any(
                    t["name"].casefold() == request.name.casefold()
                    and t["status"] not in {"terminated", "cancelled"}
                    for t in state.tenancies.values()
                )
                or any(t.name.casefold() == request.name.casefold() for t in snapshot.tenancies)
            ):
                raise OrganizationConflict("DISTINCT_TENANCY_NAME_REQUIRED")
            grant = (
                connection.execute(
                    select(administrator).where(
                        administrator.c.workspace_id == workspace,
                        administrator.c.issuer == principal.session.issuer,
                        administrator.c.subject == principal.session.subject,
                    )
                )
                .mappings()
                .one()
            )
            intent = OrganizationIntent(
                name_availability_checked=True,
                workspace_id=workspace,
                policy_revision=profile.policy_revision,
                organization_id=profile.organization_id,
                parent_tenancy_ocid=current.oci.tenancy_ocid,
                administrator_id=grant["id"],
                authorization_revision=grant["authorization_revision"],
                action="create_tenancy",
                target=LifecycleTarget(
                    person_id=person.id, display_name=person.full_name or person.email
                ),
                person_was_absent=person.absence_review,
                person_was_manager=person.known_manager,
                pending_tenancy_id=uuid4(),
                pending_association_id=uuid4(),
                onboarding_version=5,
                oci_owner_profile="email-1",
                oci_billing_currency=current_profile.billing_currency,
                oci_resource_environment=current_profile.resource_environment,
                oci_creation_request=request,
                oci_cleanup_rejected_bootstrap=True,
                baseline=baseline,
                email_contacts=contacts,
                activation_email=contacts.activation.effective_email,
                name=request.name,
                home_region=request.home_region,
                tenancy_kind=command.tenancy_kind,
                recovery_console_fingerprint=current.recovery_console.fingerprint,
            )
            return self._record_onboarding(
                connection, state, principal, command, intent, identifier, event_id, at
            )

    # Freeze a fresh destination observation under the workspace lock without creating an OCI child.
    def _admit_import(self, principal, command):
        workspace = self.store._principal(principal)
        with read_snapshot(self.store.engine) as connection:
            prior = self._replay(connection, workspace, principal.actor, command)
            if prior:
                return prior
        settings, profile = self.profile(writing=True)
        if (
            command.import_ocid is None
            or command.home_region not in REGIONS
            or command.name is not None
        ):
            raise OrganizationConflict("OCI_IMPORT_TARGET_REQUIRED")
        observed = self.check_import_connection(
            principal,
            command.person_id,
            ImportConnectionRequest(
                context=command.context,
                tenancy_ocid=command.import_ocid,
                review_id=command.review_id,
            ),
        )
        with self.store._write(principal) as (connection, workspace, at):
            self.store._workspace(connection, workspace, lock=True)
            prior = self._replay(connection, workspace, principal.actor, command)
            if prior:
                return prior
            if self.profile(writing=True) != (settings, profile) or (
                observed.parent_tenancy_ocid != settings.oci.tenancy_ocid
                or observed.organization_id != profile.organization_id
                or observed.tenancy_ocid != command.import_ocid
            ):
                raise OrganizationConflict("OCI_PARENT_CONTEXT_CHANGED")
            state = registry_state(connection, workspace)
            require_context(state, command.context)
            if "import_tenancy" not in person_workflow(
                state, command.person_id, mode="oci", review_id=command.review_id
            ).actions or any(
                t["tenancy_ocid"] == observed.tenancy_ocid for t in state.tenancies.values()
            ):
                raise OrganizationConflict("ORGANIZATION_ACTION_UNAVAILABLE")
            pending = connection.scalar(
                select(operation.c.id)
                .join(audit_event, audit_event.c.id == operation.c.current_intent_event_id)
                .where(
                    operation.c.workspace_id == workspace,
                    operation.c.state.not_in(("failed", "cancelled", "succeeded")),
                    audit_event.c.data["intent"]["oci_import_child"]["tenancy_ocid"].astext
                    == observed.tenancy_ocid,
                )
                .limit(1)
            )
            if pending is not None:
                raise OrganizationConflict("ORGANIZATION_ACTION_UNAVAILABLE")
            require_published_baseline(connection, workspace, mode="oci")
            baseline = current_baseline(connection, workspace)
            try:
                OciBaselineQualifier().qualify(baseline.content)
            except ValueError:
                raise OrganizationConflict("BASELINE_OCI_UNSUPPORTED") from None
            if baseline.content.budget_currency != profile.billing_currency:
                raise OrganizationConflict("BASELINE_BILLING_CURRENCY_MISMATCH")
            person = state.people[command.person_id]
            contacts = self._email_contacts(connection, principal, person.email)
            settings.activation_mail_policy().guard(contacts.activation)
            settings.mail_policy().guard(contacts.owner)
            grant = (
                connection.execute(
                    select(administrator).where(
                        administrator.c.workspace_id == workspace,
                        administrator.c.issuer == principal.session.issuer,
                        administrator.c.subject == principal.session.subject,
                    )
                )
                .mappings()
                .one()
            )
            identifier, event_id = uuid4(), uuid4()
            intent = OrganizationIntent(
                action="import_tenancy",
                workspace_id=workspace,
                policy_revision=profile.policy_revision,
                organization_id=profile.organization_id,
                parent_tenancy_ocid=settings.oci.tenancy_ocid,
                administrator_id=grant["id"],
                authorization_revision=grant["authorization_revision"],
                target=LifecycleTarget(
                    person_id=person.id,
                    tenancy_ocid=observed.tenancy_ocid,
                    display_name=person.full_name or person.email,
                ),
                name=observed.observed_name,
                home_region=command.home_region,
                tenancy_kind=command.tenancy_kind,
                pending_tenancy_id=uuid4(),
                pending_association_id=uuid4(),
                onboarding_version=5,
                person_was_absent=person.absence_review,
                person_was_manager=person.known_manager,
                oci_import_child=ImportedChildBinding(
                    **observed.model_dump(exclude={"observed_at"}),
                    request_key=identifier,
                    requested_home_region=command.home_region,
                ),
                oci_billing_currency=profile.billing_currency,
                oci_resource_environment=profile.resource_environment,
                import_adoption_contract="import-adoption-1",
                baseline=baseline,
                email_contacts=contacts,
                recovery_console_fingerprint=settings.recovery_console.fingerprint,
            )
            return self._record_onboarding(
                connection, state, principal, command, intent, identifier, event_id, at
            )

    # Reserve the owner and queue the lifecycle through the same atomic acceptance transaction.
    def _record_onboarding(
        self, connection, state, principal, command, intent, identifier, event_id, at
    ):
        workspace = state.workspace
        person = state.people[intent.target.person_id]
        data = IntentEventData(intent=intent, actor=principal.actor).model_dump(mode="json")
        connection.execute(
            operation.insert().values(
                id=identifier,
                workspace_id=workspace,
                kind="organization_action",
                initiating_actor_subject=principal.actor.key,
                initiating_actor_snapshot=principal.actor.model_dump(mode="json"),
                responsible_actor_subject=principal.actor.key,
                client_request_key=command.client_request_key,
                request_digest=canonical_hash(command.model_dump(mode="json")),
                current_intent_revision=1,
                current_intent_event_id=event_id,
                state="queued",
                stage="Prepare OCI bootstrap credential",
                effect_knowledge="none",
                revision=1,
                accepted_at=at,
                created_at=at,
                updated_at=at,
            )
        )
        connection.execute(
            audit_event.insert().values(
                id=event_id,
                workspace_id=workspace,
                operation_id=identifier,
                intent_revision=1,
                actor=principal.actor.key,
                actor_subject=principal.actor.key,
                actor_snapshot=principal.actor.model_dump(mode="json"),
                kind="operation_intent",
                at=at,
                contract_version="organization-action-1",
                data=data,
                data_hash=canonical_hash(data),
            )
        )
        connection.execute(
            update(org_person)
            .where(org_person.c.workspace_id == workspace, org_person.c.id == person.id)
            .values(pending_operation_id=identifier, setup_required=False)
        )
        self._close_related(
            connection, state, (person.id,), command.action, at, operation_id=identifier
        )
        connection.execute(
            update(org_workspace)
            .where(org_workspace.c.id == workspace)
            .values(registry_revision=org_workspace.c.registry_revision + 1)
        )
        self.enqueuer.enqueue(connection, identifier)
        receipt = ActionReceipt(
            operation_id=identifier,
            state="queued",
            provider_mode="oci",
            accepted_at=at,
            name_availability_checked=intent.name_availability_checked,
        )
        self._audit_decision(connection, state, command, principal.actor, at, person, receipt)
        return receipt

    # Ordinary details stay local; only the explicit picker loads the signed inventory.
    def tenancy_detail(self, principal, identifier, *, include_compartments=False):
        detail = super().tenancy_detail(principal, identifier)
        if not include_compartments:
            return detail
        from otm.providers.shared_compartments_oci import child_compartments

        workspace = self.store._principal(principal)
        view = detail.tenancy
        if self.shared_member_clients is None or view.kind != "shared" or view.status != "active":
            raise OrganizationConflict("AVAILABLE_SHARED_TENANCY_REQUIRED")

        # Inventory reads never lock the registry or retain a DB transaction across egress.
        def bound_row():
            with read_snapshot(self.store.engine) as connection:
                return dict(
                    connection.execute(
                        select(tenancy).where(
                            tenancy.c.workspace_id == workspace,
                            tenancy.c.id == identifier,
                            tenancy.c.provider_mode == "oci",
                            tenancy.c.status == "active",
                            tenancy.c.kind == "shared",
                            tenancy.c.operation_id.is_(None),
                        )
                    )
                    .mappings()
                    .one()
                )

        try:
            row = bound_row()
            assignment = SimpleNamespace(**row, tenancy_id=identifier)

            # A concurrent lifecycle reservation or assignment change invalidates the picker.
            def guard():
                self.store._principal(principal)
                current = bound_row()
                if any(
                    current[field] != row[field]
                    for field in (
                        "tenancy_ocid",
                        "home_region",
                        "parent_tenancy_ocid",
                        "organization_id",
                    )
                ):
                    raise ValueError("OCI_SHARED_TENANCY_CHANGED")

            identity, _, current_guard = self.shared_member_clients(assignment, guard, domain=False)
            paths = child_compartments(identity, row["tenancy_ocid"], row["name"], current_guard)
        except SessionFailure:
            raise
        except Exception:
            raise OrganizationConflict("OCI_COMPARTMENT_INVENTORY_UNAVAILABLE") from None
        return detail.model_copy(update={"compartment_parents": tuple(path for path, _ in paths)})

    # Reuse server-side person/context checks and reserve the exact child with one atomic queue.
    def _admit(
        self,
        connection,
        state,
        command,
        person,
        review,
        principal,
        at,
        *,
        deletion_plan=None,
        request_digest=None,
        offboarding_parent=None,
        operation_id=None,
    ):
        if command.action == "offboard_person":
            from otm.tenancies.offboarding_oci import admit_offboarding

            return admit_offboarding(self, connection, state, command, person, principal, at)
        if deletion_plan is not None and self.termination is not None:
            return self.termination.admit(
                connection,
                state,
                command,
                person,
                principal,
                at,
                plan=deletion_plan,
                request_digest=request_digest,
                offboarding_parent=offboarding_parent,
                operation_id=operation_id,
            )
        removing = command.action == "remove_member"
        transferring = command.action == "transfer_owner"
        if (
            command.action not in {"join_shared", "remove_member", "transfer_owner"}
            or self.shared_member_clients is None
            or deletion_plan is not None
            or request_digest is not None
        ):
            raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")
        settings, profile = self.profile()
        require_published_baseline(connection, state.workspace, mode="oci")
        child = state.tenancies.get(command.tenancy_id)
        if (
            child is None
            or child["status"] != "active"
            or (not transferring and child["kind"] != "shared")
            or child["provider_mode"] != "oci"
            or child["operation_id"] is not None
            or child["parent_tenancy_ocid"] != settings.oci.tenancy_ocid
            or child["organization_id"] != profile.organization_id
        ):
            raise OrganizationConflict("AVAILABLE_SHARED_TENANCY_REQUIRED")
        require_signing_admission(connection, state.workspace, child["id"], at)
        links = state.associations(person=person.id, tenant=child["id"])
        associations, enrollment, contacts, retained_removal = (), None, None, False
        if transferring:
            plan = freeze_owner_transfer(connection, state, command, person, child, links)
            associations = (plan,)
            if plan.recipient_association_id is None:
                contacts = self._oracle_member_contacts(
                    connection, principal, settings, profile, state.people[plan.recipient_person_id]
                )
        elif removing:
            if (
                not command.confirm_destructive
                or len(links) != 1
                or links[0]["status"] != "active"
                or links[0]["role"] != "member"
                or any(
                    (
                        command.compartment_name,
                        command.existing_compartment_ocid,
                        command.parent_compartment_ocid,
                    )
                )
            ):
                raise OrganizationConflict("EXACT_PERSONAL_IDENTITY_REQUIRED")
            (link,) = links
            from otm.tenancies.import_contracts import AdoptedIdentity, stored_import

            imported = (
                stored_import(AdoptedIdentity, link["imported_access"])
                if link.get("imported_access") is not None
                else None
            )
            if imported is None and link["compartment_ocid"] in (None, child["tenancy_ocid"]):
                retained_removal = (
                    retained_owner_access(connection, state.workspace, child, link) is not None
                )
            if imported is None and not retained_removal:
                enrollment, _ = member_enrollment(connection, state.workspace, child, link)
            associations = (
                FrozenAssociation(
                    id=link["id"],
                    tenancy_id=child["id"],
                    tenancy_revision=child["revision"],
                    role="member",
                    action="remove",
                    imported_access=imported,
                    person_id=person.id,
                    tenancy_ocid=child["tenancy_ocid"],
                    parent_tenancy_ocid=child["parent_tenancy_ocid"],
                    user_ocid=link["user_ocid"],
                    compartment_ocid=link["compartment_ocid"],
                ),
            )
        else:
            if links:
                raise OrganizationConflict("AVAILABLE_SHARED_TENANCY_REQUIRED")
            contacts = self._shared_join_contacts(
                connection, principal, settings, profile, person, command, child
            )
        grant = (
            connection.execute(
                select(administrator).where(
                    administrator.c.workspace_id == state.workspace,
                    administrator.c.issuer == principal.actor.issuer,
                    administrator.c.subject == principal.actor.subject,
                )
            )
            .mappings()
            .one()
        )
        identifier, event_id = operation_id or uuid4(), uuid4()
        intent = OrganizationIntent(
            oci_offboarding_parent=offboarding_parent,
            oci_shared_member=None
            if transferring
            else ("consolidated-remove-1" if removing else SHARED_MEMBER_PROFILE),
            oci_owner_transfer="owner-transfer-1" if transferring else None,
            oci_member_enrollment_operation=enrollment,
            oci_retained_member_removal=retained_removal,
            associations=associations,
            action=command.action,
            workspace_id=state.workspace,
            policy_revision=profile.policy_revision,
            organization_id=profile.organization_id,
            parent_tenancy_ocid=settings.oci.tenancy_ocid,
            administrator_id=grant["id"],
            authorization_revision=grant["authorization_revision"],
            target=LifecycleTarget(
                tenancy_ocid=child["tenancy_ocid"],
                person_id=person.id,
                display_name=person.full_name or person.email,
            ),
            person_was_absent=bool(offboarding_parent) or person.absence_review,
            person_was_manager=person.known_manager,
            pending_tenancy_id=child["id"],
            pending_association_id=associations[0].id if associations else uuid4(),
            tenancy_kind=child["kind"],
            home_region=child["home_region"],
            existing_compartment_ocid=command.existing_compartment_ocid,
            parent_compartment_ocid=command.parent_compartment_ocid,
            compartment_name=command.compartment_name,
            email_contacts=contacts,
        )
        data = IntentEventData(intent=intent, actor=principal.actor).model_dump(mode="json")
        connection.execute(
            operation.insert().values(
                id=identifier,
                workspace_id=state.workspace,
                kind="organization_action",
                initiating_actor_subject=principal.actor.key,
                initiating_actor_snapshot=principal.actor.model_dump(mode="json"),
                responsible_actor_subject=principal.actor.key,
                client_request_key=command.client_request_key,
                request_digest=canonical_hash(command.model_dump(mode="json")),
                current_intent_revision=1,
                current_intent_event_id=event_id,
                state="queued",
                stage=(
                    "Waiting to transfer tenancy ownership"
                    if transferring
                    else "Waiting to remove shared tenancy member"
                    if removing
                    else "Waiting to add shared tenancy member"
                ),
                effect_knowledge="none",
                revision=1,
                accepted_at=at,
                created_at=at,
                updated_at=at,
            )
        )
        connection.execute(
            audit_event.insert().values(
                id=event_id,
                workspace_id=state.workspace,
                operation_id=identifier,
                intent_revision=1,
                actor=principal.actor.key,
                actor_subject=principal.actor.key,
                actor_snapshot=principal.actor.model_dump(mode="json"),
                kind="operation_intent",
                at=at,
                contract_version="organization-action-1",
                data=data,
                data_hash=canonical_hash(data),
            )
        )
        connection.execute(
            update(org_person)
            .where(
                org_person.c.workspace_id == state.workspace,
                org_person.c.id.in_(
                    (person.id, associations[0].recipient_person_id)
                    if transferring
                    else (person.id,)
                ),
            )
            .values(pending_operation_id=offboarding_parent or identifier)
        )
        connection.execute(
            update(tenancy)
            .where(
                tenancy.c.workspace_id == state.workspace,
                tenancy.c.id == child["id"],
            )
            .values(operation_id=identifier, updated_at=at)
        )
        connection.execute(
            update(org_workspace)
            .where(
                org_workspace.c.id == state.workspace,
            )
            .values(registry_revision=org_workspace.c.registry_revision + 1)
        )
        self.enqueuer.enqueue(connection, identifier)
        receipt = ActionReceipt(
            operation_id=identifier, state="queued", provider_mode="oci", accepted_at=at
        )
        self._audit_decision(connection, state, command, principal.actor, at, person, receipt)
        return receipt

    # Only a new account requires an approved Oracle welcome route and new compartment syntax.
    def _shared_join_contacts(
        self, connection, principal, settings, profile, person, command, child
    ):
        if not profile.allow_oracle_security_notices:
            raise OrganizationConflict("EMAIL_CONTACT_CONFIGURATION_REQUIRED")
        selected = command.existing_compartment_ocid or command.parent_compartment_ocid
        if (
            not selected
            or command.existing_compartment_ocid == child["tenancy_ocid"]
            or (
                selected != child["tenancy_ocid"]
                and re.fullmatch(r"ocid1\.compartment\.oc[0-9]+\.[a-z0-9.-]{1,220}", selected)
                is None
            )
            or (
                command.existing_compartment_ocid is None
                and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", command.compartment_name or "") is None
            )
        ):
            raise OrganizationConflict("EXISTING_COMPARTMENT_REQUIRED")
        return self._oracle_member_contacts(connection, principal, settings, profile, person)

    # Freeze the explicit security-notice route for an account newly created by this operation.
    def _oracle_member_contacts(self, connection, principal, settings, profile, person):
        from otm.email_policy import EmailPolicyBlocked

        if not profile.allow_oracle_security_notices:
            raise OrganizationConflict("EMAIL_CONTACT_CONFIGURATION_REQUIRED")
        contacts = self._email_contacts(connection, principal, person.email)
        try:
            mail = settings.activation_mail_policy()
            member_contact = mail.route(person.email)
            mail.guard(member_contact)
        except EmailPolicyBlocked:
            raise OrganizationConflict("EMAIL_CONTACT_CONFIGURATION_REQUIRED") from None
        return contacts.model_copy(update={"owner": member_contact})

    # Public progress is a local evidence read; it cannot create a key or call OCI.
    def onboarding(self, principal, identifier):
        return self.onboarding_service.get(principal, identifier)

    # Explicit human handoff/setup actions retain the existing authenticated routing and CSRF
    # boundary.
    def onboarding_action(self, principal, identifier, command):
        return self.onboarding_service.act(principal, identifier, command)
