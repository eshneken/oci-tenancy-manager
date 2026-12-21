"""Bind child setup to human approval, immutable handoff and the server-owned step graph."""

import json
from types import SimpleNamespace

from sqlalchemy import select

from otm.email_policy import EmailRoute
from otm.operations.contracts import ActorIdentity, canonical_hash
from otm.operations.responsibility import approval_actor_matches
from otm.providers.onboarding_baseline_oci import ChildBaselineWriter
from otm.providers.onboarding_console_oci import ChildConsoleWriter
from otm.providers.onboarding_identity_oci import ChildUserRequest
from otm.providers.onboarding_retirement_oci import ChildRetirementInput, retirement_keys
from otm.storage.tables import audit_event
from otm.tenancies import import_adoption
from otm.tenancies.directory import registry_state
from otm.tenancies.handoff_oci_contracts import OciHandoffEvidence, OciSetupApproval
from otm.tenancies.setup_oci_inputs import (
    ChildAccessInput,
    ChildBaselineInput,
    ChildConsoleInput,
    ChildPasswordCheckInput,
    ChildUserInput,
)


# Authenticate the approved handoff and its consenting administrator, including after takeover.
def approved_context(connection, workspace, row, intent):
    event = (
        connection.execute(
            select(audit_event)
            .where(
                audit_event.c.workspace_id == workspace,
                audit_event.c.operation_id == row["id"],
                audit_event.c.kind == "onboarding_action",
                audit_event.c.contract_version == "oci-approval-1",
                audit_event.c.intent_revision.is_(None),
                audit_event.c.data["intent_event_id"].astext == str(row["current_intent_event_id"]),
            )
            .order_by(audit_event.c.at.desc(), audit_event.c.id.desc())
            .limit(1)
        )
        .mappings()
        .one()
    )
    approval = OciSetupApproval.model_validate_json(json.dumps(event["data"]))
    actor = ActorIdentity.model_validate(event["actor_snapshot"])
    if (
        canonical_hash(event["data"]) != event["data_hash"]
        or actor.key != event["actor_subject"]
        or not approval_actor_matches(connection, row, actor, approval.operation_revision)
        or approval.operation_id != row["id"]
        or approval.intent_event_id != row["current_intent_event_id"]
        or approval.baseline_id != intent.baseline.id
    ):
        raise ValueError("OCI_SETUP_APPROVAL_CHANGED")
    observed = (
        connection.execute(
            select(audit_event).where(
                audit_event.c.workspace_id == workspace,
                audit_event.c.operation_id == row["id"],
                audit_event.c.id == approval.handoff_event_id,
                audit_event.c.kind == "onboarding_outcome",
                audit_event.c.contract_version == "oci-handoff-1",
            )
        )
        .mappings()
        .one()
    )
    proof = OciHandoffEvidence.model_validate_json(json.dumps(observed["data"]))
    if (
        canonical_hash(observed["data"]) != observed["data_hash"]
        or observed["data_hash"] != approval.handoff_hash
        or observed["actor_subject"] != "otm-worker:oci-onboarding"
        or observed["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
        or proof.operation_id != row["id"]
        or proof.safe_code != "OCI_HANDOFF_VERIFIED"
    ):
        raise ValueError("OCI_SETUP_HANDOFF_CHANGED")
    if import_adoption.enabled(intent):
        manifest = approval.import_manifest
        if manifest is None or manifest.inventory != proof.import_inventory:
            raise ValueError("IMPORT_MANIFEST_EVIDENCE_INVALID")
        if row["state"] not in {"succeeded", "failed", "cancelled"}:
            import_adoption.validate_participants(
                registry_state(connection, workspace), intent, manifest, row["id"]
            )
    elif approval.import_manifest is not None:
        raise ValueError("IMPORT_MANIFEST_EVIDENCE_INVALID")
    return approval, proof.proof


# Oracle requires an external account contact; preserve intended owner identity and use only the
# frozen activation policy for Oracle notices. Atlas invitation routing remains separate.
def identity_contact(contacts):
    activation, owner = contacts.activation, contacts.owner
    return EmailRoute(
        original_email=owner.original_email,
        effective_email=activation.effective_email
        if activation.redirected
        else owner.original_email,
        environment=activation.environment,
        policy_hash=activation.policy_hash,
        redirected=activation.redirected,
    )


# Operational names stay fixed; new owner login and profile derive from the original frozen intent.
def user_input(intent, identifier, purpose, *, preparation=None):
    if intent.email_contacts is None:
        raise ValueError("OCI_SETUP_CONTACT_REQUIRED")
    names = {
        "automation": "otm-automation",
        "recovery": "otm-recovery",
        "owner": "otm-owner-" + intent.target.person_id.hex[:12],
    }
    labels = {
        "automation": "Application automation",
        "recovery": "Recovery administrator",
        "owner": intent.target.display_name,
    }
    owner_profile = intent.oci_owner_profile if purpose == "owner" else None
    if owner_profile is not None:
        names["owner"] = intent.email_contacts.owner.original_email
        if names["owner"] is None:
            raise ValueError("OCI_OWNER_EMAIL_REQUIRED")
    request = ChildUserRequest(
        workspace_id=intent.workspace_id,
        operation_id=identifier,
        purpose=purpose,
        user_name=names[purpose],
        display_name=labels[purpose],
        contact=identity_contact(intent.email_contacts),
        owner_profile=owner_profile,
    )
    return ChildUserInput(
        request=request,
        credential=preparation.reference if preparation is not None else None,
        material_digest=preparation.preparation.material_digest
        if preparation is not None
        else None,
    )


# Recompute inputs and dependencies from trusted context and prior authenticated receipts, not a
# callback.
def require_fixed_plan(
    plan,
    intent,
    identifier,
    handoff,
    receipt_for,
    *,
    automation_public,
    console_desired=None,
    recovery_preparation=None,
    initial_console_snapshot=None,
    console_recipe=None,
    bootstrap_reference=None,
    cleanup_approved=False,
):
    if plan.scope != handoff.scope:
        raise ValueError("OCI_SETUP_HANDOFF_CHANGED")
    key, inputs = plan.step_key, plan.inputs
    adopted = import_adoption.enabled(intent)
    core = ("automation", "recovery")
    owner_ready = "oci:console:policy" if adopted else "oci:access:owner:role"
    if isinstance(inputs, ChildUserInput):
        purpose = inputs.request.purpose
        if adopted and purpose == "owner":
            raise ValueError("IMPORT_EXISTING_OWNER_REQUIRED")
        expected = user_input(
            intent,
            identifier,
            purpose,
            preparation=recovery_preparation()
            if purpose == "recovery" and recovery_preparation
            else None,
        )
        prerequisites = {
            "automation": (),
            "recovery": ("oci:access:automation:key",),
            "owner": ("oci:set_recovery_password", "oci:console:policy"),
        }[purpose]
        if inputs.activation is not None:
            from otm.providers.activation_owner_oci import activation_matches
            from otm.providers.onboarding_retirement_oci import retained_activation

            if (
                not retained_activation(handoff, inputs.activation)
                or not activation_matches(expected.request)
                or inputs.activation.user_name != expected.request.user_name
                or inputs.activation.external_id is not None
                or intent.email_contacts.activation.effective_email.casefold()
                != expected.request.user_name.casefold()
            ):
                raise ValueError("OCI_ACTIVATION_OWNER_CHANGED")
            expected = expected.model_copy(update={"activation": inputs.activation})
        valid = inputs == expected
    elif isinstance(inputs, ChildAccessInput):
        purpose, kind = inputs.subject.purpose, inputs.access_kind
        subject_key = "oci:user:" + purpose
        subject = receipt_for(subject_key)
        previous = {
            "group": subject_key,
            "role": f"oci:access:{purpose}:group",
            "key": f"oci:access:{purpose}:role",
        }[kind]
        prerequisites = (previous,)
        expected_user = user_input(
            intent,
            identifier,
            purpose,
            preparation=recovery_preparation()
            if purpose == "recovery" and recovery_preparation
            else None,
        )
        valid = (
            inputs.request == expected_user.request
            and inputs.subject == subject
            and inputs.targets == handoff.administrator_targets
        )
        if kind == "key":
            valid = valid and inputs.public_key == automation_public()
    elif isinstance(inputs, ChildPasswordCheckInput):
        if recovery_preparation is None:
            raise ValueError("OCI_RECOVERY_CUSTODY_REQUIRED")
        expected = user_input(intent, identifier, "recovery", preparation=recovery_preparation())
        valid = inputs.user == expected and inputs.subject == receipt_for("oci:user:recovery")
        prerequisites = (
            ("oci:access:recovery:role",)
            if inputs.kind == "password_install"
            else ("oci:console:policy",)
        )
    elif isinstance(inputs, ChildConsoleInput):
        expected_recipe = console_recipe() if console_recipe is not None else None
        if inputs.ownerless is not expected_recipe:
            raise ValueError("OCI_CONSOLE_RECIPE_CHANGED")
        if (
            console_desired is None
            or console_desired.fingerprint != intent.recovery_console_fingerprint
            or inputs.policy_fingerprint != console_desired.fingerprint
        ):
            raise ValueError("OCI_CONSOLE_POLICY_CHANGED")
        recovery = receipt_for("oci:user:recovery")
        writer = ChildConsoleWriter(
            SimpleNamespace(scope=plan.scope, client=None),
            recovery,
            console_desired,
            # Rebuild the exact names used by the approved setup before comparing payloads.
            environment=intent.oci_resource_environment,
            ownerless=inputs.ownerless,
            temporary_owner=handoff.bootstrap_scim_id,
        )
        index = (
            len(writer.keys)
            if inputs.logical_key == "policy"
            else writer.keys.index(inputs.logical_key)
        )
        prior = {name: receipt_for("oci:console:" + name) for name in writer.keys[:index]}
        payload = (
            writer.compiled_assignment(inputs.snapshot, prior)
            if inputs.logical_key == "policy"
            else writer.payload(inputs.logical_key, prior)
        )
        prerequisites = (
            ("oci:console:" + writer.keys[index - 1],) if index else ("oci:set_recovery_password",)
        )
        if index and (
            initial_console_snapshot is None or inputs.snapshot != initial_console_snapshot()
        ):
            raise ValueError("OCI_CONSOLE_SNAPSHOT_CHANGED")
        valid = (
            inputs.recovery == recovery
            and inputs.prior == tuple(prior.values())
            and inputs.payload_hash == canonical_hash(payload)
            and {r.value for r in inputs.snapshot.rules}
            == {"OciConsoleAdminMFARule", "OciConsoleMFANonAdminRule"}
        )
    elif isinstance(inputs, ChildRetirementInput):
        from otm.providers.onboarding_baseline_oci import ChildBaselineScope

        if cleanup_approved is not True or bootstrap_reference is None:
            raise ValueError("OCI_TEMPORARY_RETIREMENT_NOT_APPROVED")
        protected = tuple(
            receipt_for("oci:user:" + p) for p in (core if adopted else (*core, "owner"))
        )
        keys = retirement_keys(handoff, protected)
        index = keys.index(inputs.logical_key)
        writer = ChildBaselineWriter(
            ChildBaselineScope(
                parent_tenancy_ocid=handoff.scope.parent_tenancy_ocid,
                tenancy_ocid=handoff.scope.tenancy_ocid,
                environment=intent.oci_resource_environment,
                billing_currency=intent.oci_billing_currency,
            ),
            intent.baseline,
            None,
            None,
            None,
            None,
        )
        prerequisites = (
            ("oci:retire:" + keys[index - 1],)
            if index
            else tuple("oci:baseline:" + canonical_hash(k) for k in writer.keys())
            + ("oci:set_recovery_password", "oci:console:policy")
            + (() if adopted else (owner_ready,))
        )
        valid = (
            inputs.handoff == handoff
            and inputs.protected == protected
            and key == "oci:retire:" + inputs.logical_key
            and (
                inputs.logical_key != "bootstrap_secret"
                or inputs.reference == bootstrap_reference()
            )
        )
    else:
        if not isinstance(inputs, ChildBaselineInput) or inputs.baseline != intent.baseline:
            raise ValueError("OCI_SETUP_BASELINE_CHANGED")
        writer = ChildBaselineWriter(inputs.scope, inputs.baseline, None, None, None, None)
        keys = writer.keys()
        if inputs.logical_key not in keys:
            raise ValueError("OCI_SETUP_BASELINE_CHANGED")
        index = keys.index(inputs.logical_key)
        prerequisites = (
            ("oci:baseline:" + canonical_hash(keys[index - 1]),) if index else (owner_ready,)
        )
        parent_key = (
            "namespace"
            if inputs.logical_key.startswith("tag:")
            else "tag:" + inputs.logical_key.split(":", 1)[1]
            if inputs.logical_key.startswith("default:")
            else None
        )
        parent = receipt_for("oci:baseline:" + canonical_hash(parent_key)) if parent_key else None
        valid = (
            inputs.parent == parent
            and inputs.scope.tenancy_ocid == handoff.scope.tenancy_ocid
            and inputs.scope.parent_tenancy_ocid == handoff.scope.parent_tenancy_ocid
            and inputs.scope.billing_currency == intent.oci_billing_currency
            and inputs.scope.environment == intent.oci_resource_environment
            and key == "oci:baseline:" + canonical_hash(inputs.logical_key)
        )
    if not valid or plan.prerequisites != prerequisites:
        raise ValueError("OCI_SETUP_PLAN_CHANGED")
