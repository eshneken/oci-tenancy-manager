"""Create-only OCI admission over the existing organization locks, review and operation history."""

import re
from uuid import uuid4

from sqlalchemy import select, update

from otm.configuration.service import current_baseline, require_published_baseline
from otm.operations.contracts import IntentEventData, canonical_hash
from otm.organization.review_rules import has_valid_accountability
from otm.providers.baseline_oci import OciBaselineQualifier
from otm.providers.creation_contracts import ChildCreationRequest
from otm.providers.discovery_oci import DiscoverySnapshot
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
)
from otm.tenancies.contracts import ActionReceipt, LifecycleTarget, OrganizationIntent
from otm.tenancies.directory import person_workflow, registry_state
from otm.tenancies.workflows import OrganizationWorkflows, require_context


# Existing organization/feed decisions remain shared; OCI import, deletion and other writes stay
# unmounted.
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
        if (
            not profile.enabled
            or not profile.allow_oracle_security_notices
            or settings.recovery_console is None
            or profile.billing_currency is None
        ):
            return result.model_copy(
                update={"actions": tuple(x for x in result.actions if x != "create_tenancy")}
            )
        return result.model_copy(update={"creation_regions": snapshot.regions})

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
                connection, state, (person.id,), "create_tenancy", at, operation_id=identifier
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
                name_availability_checked=True,
            )
            self._audit_decision(connection, state, command, principal.actor, at, person, receipt)
            return receipt

    # No inherited simulator executor can admit another real OCI lifecycle operation.
    def _admit(self, *args, **kwargs):
        raise OrganizationConflict("LIFECYCLE_PROVIDER_UNAVAILABLE")

    # Public progress is a local evidence read; it cannot create a key or call OCI.
    def onboarding(self, principal, identifier):
        return self.onboarding_service.get(principal, identifier)

    # Explicit human handoff/setup actions retain the existing authenticated routing and CSRF
    # boundary.
    def onboarding_action(self, principal, identifier, command):
        return self.onboarding_service.act(principal, identifier, command)
