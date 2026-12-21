"""Record verified activation ownership without sending an owner create or grant."""

from uuid import uuid4

from sqlalchemy import update

from otm.operations.contracts import canonical_hash
from otm.providers.activation_owner_oci import observe_activation_owner
from otm.storage.tables import operation_step
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan
from otm.tenancies.setup_oci_inputs import ChildAccessInput
from otm.tenancies.setup_oci_policy import approved_context, user_input


# Preserve the ordinary owner dependency graph so baseline, management and transfer use
# the same authenticated receipts. Only the user observation differs from a create plan.
def owner_plans(frozen, subject, targets):
    previous = ("oci:set_recovery_password", "oci:console:policy")
    for kind in ("user", "group", "role"):
        inputs = (
            frozen.model_copy(update={"activation": subject})
            if kind == "user"
            else ChildAccessInput(
                request=frozen.request, subject=subject, targets=targets, access_kind=kind
            )
        )
        key = "oci:user:owner" if kind == "user" else "oci:access:owner:" + kind
        yield ChildSetupPlan(
            step_key=key,
            scope=subject.scope,
            inputs=inputs,
            input_hash=canonical_hash(inputs.model_dump(mode="json")),
            prerequisites=previous,
        )
        previous = (key,)


# A prior rejected create is resolved only by positive proof of the already approved
# activation identity. No other unknown write can be superseded by this observation.
def rejected_create(proof, plan, frozen):
    return (
        proof.safe_code == "OCI_SETUP_UNCERTAIN"
        and proof.http_status == 409
        and proof.request_id_digest is not None
        and proof.receipt is None
        and plan.step_key == "oci:user:owner"
        and proof.plan
        == plan.model_copy(
            update={"inputs": frozen, "input_hash": canonical_hash(frozen.model_dump(mode="json"))}
        )
    )


# All three observations publish together under the original consent. The old 409 audit
# event is immutable. A separate observation attempt never claims a successful POST.
def adopt_activation_owner(steps, identifier, intent, users, handoff):
    frozen = user_input(intent, identifier, "owner")
    authority = steps.authority
    with steps.engine.begin() as db:
        revision = authority._locked(db, identifier)["revision"]

    # Revalidate the exact handoff and intent before every SDK read and at commit.
    def current(db):
        row = authority._locked(db, identifier)
        if (
            row["revision"] != revision
            or row["state"] != "queued"
            or row["wait_reason"] != "oci_setup"
            or authority._intent(db, row, writing=True) != intent
            or approved_context(db, steps.workspace, row, intent)[1] != handoff
        ):
            raise ValueError("OCI_ACTIVATION_OWNER_CHANGED")
        return row

    # Release SQL locks before network I/O, including throttling retries.
    def guard():
        with steps.engine.begin() as db:
            current(db)

    # Atomic publication makes any partial set invalid. Replays authenticate all three
    # receipts locally. Finalization independently proves live access with permanent custody.
    with steps.engine.begin() as db:
        row = current(db)
        prior = steps._step(db, identifier, "oci:user:owner")
        if prior and prior["state"] == "verified":
            subject = steps.evidence(db, prior).receipt
            for plan in owner_plans(frozen, subject, handoff.administrator_targets):
                prior = steps._step(db, identifier, plan.step_key)
                if (
                    not prior
                    or prior["state"] != "verified"
                    or prior["effect_knowledge"] != "known"
                    or prior["intent_event_id"] != row["current_intent_event_id"]
                    or prior["intent_revision"] != row["current_intent_revision"]
                ):
                    raise ValueError("OCI_SETUP_ATTEMPT_CHANGED")
                proof = steps.evidence(db, prior)
                if proof.plan != plan or proof.safe_code != "OCI_SETUP_VERIFIED":
                    raise ValueError("OCI_SETUP_ATTEMPT_CHANGED")
                steps.authorize(db, row, plan, writing=False)
            return subject
    observed = observe_activation_owner(users, frozen.request, handoff, guard)
    plans = tuple(owner_plans(frozen, observed[0], handoff.administrator_targets))
    with steps.engine.begin() as db:
        row = current(db)
        for plan, receipt in zip(plans, observed, strict=True):
            steps.authorize(db, row, plan)
            prior = steps._step(db, identifier, plan.step_key)
            if prior is not None:
                proof = steps.evidence(db, prior)
                if (
                    prior["intent_event_id"] != row["current_intent_event_id"]
                    or prior["intent_revision"] != row["current_intent_revision"]
                ):
                    raise ValueError("OCI_SETUP_ATTEMPT_CHANGED")
                if (
                    row["stage"] != plan.step_key
                    or prior["state"] != "needs_attention"
                    or prior["effect_knowledge"] != "unknown"
                    or not rejected_create(proof, plan, frozen)
                ):
                    raise ValueError("OCI_SETUP_ATTEMPT_CHANGED")
                statement = update(operation_step).where(
                    operation_step.c.workspace_id == steps.workspace,
                    operation_step.c.operation_id == identifier,
                    operation_step.c.step_key == plan.step_key,
                    operation_step.c.intent_revision == row["current_intent_revision"],
                    operation_step.c.current_attempt_id == proof.attempt_id,
                )
            else:
                if row["effect_knowledge"] == "unknown" and plan.step_key == "oci:user:owner":
                    raise ValueError("OCI_SETUP_ATTEMPT_CHANGED")
                statement = operation_step.insert().values(
                    workspace_id=steps.workspace,
                    operation_id=identifier,
                    intent_revision=row["current_intent_revision"],
                    intent_event_id=row["current_intent_event_id"],
                    step_key=plan.step_key,
                    command_kind="oci_onboarding",
                    contract_version="oci-setup-1",
                    execution_generation=1,
                    attempt_number=1,
                )
            verified = ChildSetupEvidence(
                safe_code="OCI_SETUP_VERIFIED",
                operation_id=identifier,
                attempt_id=uuid4(),
                operation_revision=revision + 1,
                plan=plan,
                receipt=receipt,
            )
            event = authority._audit(db, row, verified)
            # INSERT rowcount can be unknown. Require PostgreSQL to return the exact
            # attempt just published for both inserts and fenced conflict resolution.
            changed = db.execute(
                statement.values(
                    inputs=plan.model_dump(mode="json"),
                    state="verified",
                    effect_knowledge="known",
                    current_attempt_id=verified.attempt_id,
                    last_outcome=verified.model_dump(mode="json"),
                    evidence_event_id=event,
                    verified_at=authority.clock(),
                ).returning(operation_step.c.current_attempt_id)
            )
            if changed.scalar_one_or_none() != verified.attempt_id:
                raise ValueError("OCI_SETUP_ATTEMPT_CHANGED")
            if plan == plans[-1]:
                steps._project(db, row, verified, "queued", "known")
    return observed[0]
