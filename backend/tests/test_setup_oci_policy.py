"""Only exact human setup consent and fixed prerequisite receipts can authorize a child mutation."""

import json
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4, uuid5

import pytest
from test_creation_dispatch import creation_case, result
from test_onboarding_bootstrap_oci import handoff_case
from test_vault_writer_oci import writer_case

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_bootstrap_oci import inspect_child_bootstrap
from otm.secrets.vault_writer_oci import SecretBinding, SecretReference
from otm.tenancies.handoff_oci_contracts import OciHandoffEvidence, OciSetupApproval
from otm.tenancies.setup_oci_contracts import ChildSetupPlan
from otm.tenancies.setup_oci_policy import approved_context, require_fixed_plan, user_input


# Real typed handoff and approval bytes are retained behind separate immutable event hashes.
def approval_case(monkeypatch):
    c = creation_case()
    h = handoff_case(monkeypatch)
    proof, _ = inspect_child_bootstrap(
        h.child, h.handoff, h.prepared, h.vault, h.writer.mail_policy, h.discovery
    )
    c.password = NS(
        reference=SecretReference(
            binding=SecretBinding(
                workspace_id=c.intent.workspace_id,
                credential_id=uuid5(c.identifier, "recovery-credential"),
                purpose="recovery-password",
            ),
            secret_ocid=writer_case().secret.id,
            version_number=1,
        ),
        preparation=NS(material_digest="e" * 64),
    )
    c.proof = proof
    c.handoff = OciHandoffEvidence(operation_id=c.identifier, handoff=h.handoff, proof=proof)
    c.observed = dict(
        data=c.handoff.model_dump(mode="json"),
        actor_subject="otm-worker:oci-onboarding",
        actor_snapshot={"kind": "worker", "subject": "oci-onboarding"},
    )
    c.observed["data_hash"] = canonical_hash(c.observed["data"])
    c.approval = OciSetupApproval(
        operation_id=c.identifier,
        intent_event_id=c.row["current_intent_event_id"],
        baseline_id=c.intent.baseline.id,
        handoff_event_id=uuid4(),
        handoff_hash=c.observed["data_hash"],
        recovery_policy_fingerprint="a" * 64,
        client_request_key=uuid4(),
        request_hash="b" * 64,
    )
    data = c.approval.model_dump(mode="json")
    c.accepted = dict(
        data=data,
        data_hash=canonical_hash(data),
        actor_snapshot=c.actor.model_dump(mode="json"),
        actor_subject=c.actor.key,
    )
    c.connection.execute.side_effect = lambda statement: result(
        c.accepted
        if statement.compile().params.get("contract_version_1") == "oci-approval-1"
        else c.observed
    )
    return c


# Hash, actor, operation, intent and baseline pins all bind the same exact worker-observed child.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "approval_hash",
        "actor",
        "responsible",
        "operation",
        "intent",
        "baseline",
        "handoff_hash",
        "worker",
        "snapshot",
        "observation_hash",
    ],
)
def test_setup_approval_requires_exact_immutable_human_and_worker_links(monkeypatch, damage):
    c = approval_case(monkeypatch)
    if damage == "approval_hash":
        c.accepted["data_hash"] = "0" * 64
    elif damage == "actor":
        c.accepted["actor_subject"] = "actor:unrelated"
    elif damage == "responsible":
        c.row["responsible_actor_subject"] = "actor:unrelated"
    elif damage in {"operation", "intent", "baseline", "handoff_hash"}:
        field = {
            "operation": "operation_id",
            "intent": "intent_event_id",
            "baseline": "baseline_id",
            "handoff_hash": "handoff_hash",
        }[damage]
        c.accepted["data"][field] = "0" * 64 if damage == "handoff_hash" else str(uuid4())
        c.accepted["data_hash"] = canonical_hash(c.accepted["data"])
    elif damage == "worker":
        c.observed["actor_subject"] = "otm-worker:other"
    elif damage == "snapshot":
        c.observed["actor_snapshot"] = {"kind": "worker", "subject": "other"}
    elif damage == "observation_hash":
        c.observed["data_hash"] = "0" * 64
    if damage:
        with pytest.raises(ValueError):
            approved_context(c.connection, c.row["workspace_id"], c.row, c.intent)
    else:
        approval, proof = approved_context(c.connection, c.row["workspace_id"], c.row, c.intent)
        assert approval == c.approval and proof == c.proof
        query = c.connection.execute.call_args_list[0].args[0]
        assert "intent_revision IS NULL" in str(query)


# Arbitrary operational names or contacts never reach privileged account creation.
@pytest.mark.parametrize(
    "purpose,prerequisite",
    [
        ("automation", ()),
        ("recovery", ("oci:access:automation:key",)),
        ("owner", ("oci:set_recovery_password", "oci:console:policy")),
    ],
)
def test_fixed_user_graph_and_nonsecret_frozen_inputs(monkeypatch, purpose, prerequisite):
    c = approval_case(monkeypatch)
    inputs = user_input(
        c.intent, c.identifier, purpose, preparation=c.password if purpose == "recovery" else None
    )
    plan = ChildSetupPlan(
        step_key="oci:user:" + purpose,
        scope=c.proof.scope,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        inputs=inputs,
        prerequisites=prerequisite,
    )
    require_fixed_plan(
        plan,
        c.intent,
        c.identifier,
        c.proof,
        Mock(),
        automation_public=Mock(),
        recovery_preparation=lambda: c.password,
    )
    assert inputs.request.contact == c.intent.email_contacts.owner
    assert '"password":' not in inputs.model_dump_json()
    changed = inputs.model_copy(
        update={"request": inputs.request.model_copy(update={"display_name": "unapproved"})}
    )
    bad = plan.model_copy(
        update={"inputs": changed, "input_hash": canonical_hash(changed.model_dump(mode="json"))}
    )
    with pytest.raises(ValueError):
        require_fixed_plan(
            bad,
            c.intent,
            c.identifier,
            c.proof,
            Mock(),
            automation_public=Mock(),
            recovery_preparation=lambda: c.password,
        )
    with pytest.raises(ValueError):
        require_fixed_plan(
            plan.model_copy(
                update={
                    "scope": plan.scope.model_copy(
                        update={"domain_ocid": "ocid1.domain.oc1..other"}
                    )
                }
            ),
            c.intent,
            c.identifier,
            c.proof,
            Mock(),
            automation_public=Mock(),
        )


# A missing frozen route is never substituted with a current employee or platform administrator.
def test_fixed_user_requires_frozen_contact():
    c = creation_case()
    with pytest.raises(ValueError):
        user_input(c.intent.model_copy(update={"email_contacts": None}), c.identifier, "automation")


# Each native group/role/key grant depends on the exact previously verified user and target role.
@pytest.mark.parametrize("kind", ["group", "role", "key"])
def test_fixed_access_graph_rejects_unreviewed_subject_targets_and_key(monkeypatch, kind):
    from test_onboarding_access_oci import access_case

    from otm.tenancies.setup_oci_inputs import ChildAccessInput

    c = approval_case(monkeypatch)
    a = access_case()
    request = user_input(c.intent, c.identifier, "automation").request
    inputs = ChildAccessInput(
        request=request,
        subject=a.binding,
        targets=c.proof.administrator_targets,
        access_kind=kind,
        public_key=a.pem if kind == "key" else None,
    )
    prerequisite = (
        "oci:user:automation"
        if kind == "group"
        else "oci:access:automation:group"
        if kind == "role"
        else "oci:access:automation:role"
    )
    plan = ChildSetupPlan(
        step_key="oci:access:automation:" + kind,
        scope=c.proof.scope,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        inputs=inputs,
        prerequisites=(prerequisite,),
    )
    lookup = Mock(return_value=a.binding)
    require_fixed_plan(
        plan, c.intent, c.identifier, c.proof, lookup, automation_public=lambda: a.pem
    )
    changed = inputs.model_copy(
        update={"subject": a.binding.model_copy(update={"user_ocid": "ocid1.user.oc1..unreviewed"})}
    )
    bad = plan.model_copy(
        update={"inputs": changed, "input_hash": canonical_hash(changed.model_dump(mode="json"))}
    )
    with pytest.raises(ValueError):
        require_fixed_plan(
            bad, c.intent, c.identifier, c.proof, lookup, automation_public=lambda: a.pem
        )
    if kind == "key":
        with pytest.raises(ValueError):
            require_fixed_plan(
                plan,
                c.intent,
                c.identifier,
                c.proof,
                lookup,
                automation_public=lambda: c.proof.public_key,
            )


# Baseline ordering and tag ancestry are recomputed from the frozen recipe, never callback choices.
def test_fixed_baseline_graph_binds_every_exact_parent_and_reviewed_recipe(monkeypatch):
    from test_onboarding_baseline_oci import baseline_case

    from otm.tenancies.setup_oci_inputs import ChildBaselineInput

    c = approval_case(monkeypatch)
    b = baseline_case()
    c.intent = c.intent.model_copy(update={"baseline": b.writer.baseline})
    completed = {}

    # Only authenticated prior object receipts may provide a namespace or tag-definition parent.
    def receipt_for(step):
        return next(
            value
            for key, value in completed.items()
            if step == "oci:baseline:" + canonical_hash(key)
        )

    for index, key in enumerate(b.writer.keys()):
        parent_key = (
            "namespace"
            if key.startswith("tag:")
            else "tag:" + key.split(":", 1)[1]
            if key.startswith("default:")
            else None
        )
        parent = completed[parent_key] if parent_key else None
        inputs = ChildBaselineInput(
            scope=b.scope, baseline=b.writer.baseline, logical_key=key, parent=parent
        )
        previous = (
            "oci:baseline:" + canonical_hash(b.writer.keys()[index - 1])
            if index
            else "oci:access:owner:role"
        )
        plan = ChildSetupPlan(
            step_key="oci:baseline:" + canonical_hash(key),
            scope=c.proof.scope,
            input_hash=canonical_hash(inputs.model_dump(mode="json")),
            inputs=inputs,
            prerequisites=(previous,),
            baseline_id=b.writer.baseline.id,
        )
        require_fixed_plan(
            plan, c.intent, c.identifier, c.proof, receipt_for, automation_public=Mock()
        )
        if parent is not None:
            changed = inputs.model_copy(
                update={
                    "parent": parent.model_copy(update={"object_ocid": "ocid1.tag.oc1..foreign"})
                }
            )
            bad = plan.model_copy(
                update={
                    "inputs": changed,
                    "input_hash": canonical_hash(changed.model_dump(mode="json")),
                }
            )
            with pytest.raises(ValueError):
                require_fixed_plan(
                    bad, c.intent, c.identifier, c.proof, receipt_for, automation_public=Mock()
                )
        completed[key] = b.writer.create(key, c.identifier, parent=parent, before_send=Mock())
    invalid = inputs.model_copy(update={"logical_key": "unreviewed"})
    bad = plan.model_copy(
        update={
            "inputs": invalid,
            "step_key": "oci:baseline:" + canonical_hash("unreviewed"),
            "input_hash": canonical_hash(invalid.model_dump(mode="json")),
        }
    )
    with pytest.raises(ValueError):
        require_fixed_plan(
            bad, c.intent, c.identifier, c.proof, receipt_for, automation_public=Mock()
        )


# Recompute each payload from the approved environment, private settings and prior receipts.
@pytest.mark.parametrize("environment", ["development", "staging", "production"])
@pytest.mark.parametrize(
    "key",
    [
        "group",
        "perimeter",
        "subject",
        "network",
        "allow_conditions",
        "deny_conditions",
        "allow",
        "deny",
        "policy",
    ],
)
def test_console_plan_uses_exact_original_snapshot_and_private_policy(
    monkeypatch, key, environment
):
    from test_onboarding_console_oci import console_case

    from otm.providers.onboarding_console_oci import KEYS
    from otm.tenancies.setup_oci_inputs import ChildConsoleInput

    c, p = approval_case(monkeypatch), console_case(environment=environment)
    p.complete()
    snapshot = p.console.policy()
    c.intent = c.intent.model_copy(
        update={
            "recovery_console_fingerprint": p.console.desired.fingerprint,
            "oci_resource_environment": environment,
        }
    )
    index = len(KEYS) if key == "policy" else KEYS.index(key)
    previous = {name: p.receipts[name] for name in KEYS[:index]}
    payload = (
        p.console.compiled_assignment(snapshot, previous)
        if key == "policy"
        else p.console.payload(key, previous)
    )
    inputs = ChildConsoleInput(
        logical_key=key,
        recovery=p.binding,
        policy_fingerprint=p.console.desired.fingerprint,
        payload_hash=canonical_hash(payload),
        snapshot=snapshot,
        prior=tuple(previous.values()),
    )
    plan = ChildSetupPlan(
        step_key="oci:console:" + key,
        scope=p.scope,
        inputs=inputs,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        prerequisites=(
            ("oci:console:" + KEYS[index - 1],) if index else ("oci:set_recovery_password",)
        ),
    )
    receipts = {
        "oci:user:recovery": p.binding,
        **{"oci:console:" + name: value for name, value in previous.items()},
    }
    require_fixed_plan(
        plan,
        c.intent,
        c.identifier,
        c.proof,
        receipts.__getitem__,
        automation_public=Mock(),
        console_desired=p.console.desired,
        initial_console_snapshot=lambda: snapshot,
    )
    if key == "group":
        assert payload["displayName"] == f"otm-{environment}-recovery-console"
        other = "production" if environment == "staging" else "staging"
        with pytest.raises(ValueError):
            require_fixed_plan(
                plan,
                c.intent.model_copy(update={"oci_resource_environment": other}),
                c.identifier,
                c.proof,
                receipts.__getitem__,
                automation_public=Mock(),
                console_desired=p.console.desired,
            )
    assert all(cidr not in inputs.model_dump_json() for cidr in p.console.desired.allowed_cidrs)
    for change in (
        {"policy_fingerprint": "0" * 64},
        {"payload_hash": "0" * 64},
        *([{"snapshot": snapshot.model_copy(update={"version": "different"})}] if index else []),
    ):
        altered = inputs.model_copy(update=change)
        with pytest.raises(ValueError):
            require_fixed_plan(
                plan.model_copy(update={"inputs": altered}),
                c.intent,
                c.identifier,
                c.proof,
                receipts.__getitem__,
                automation_public=Mock(),
                console_desired=p.console.desired,
                initial_console_snapshot=lambda: snapshot,
            )


# Oracle contacts use only the approved external route; Atlas email stays captured.
def test_identity_contact_separates_oracle_notices_from_application_mail():
    from otm.email_policy import EmailContacts, MailPolicy
    from otm.tenancies.setup_oci_policy import identity_contact

    oracle = MailPolicy(environment="local", email_override="pilot@example.com")
    atlas = MailPolicy(environment="local", email_override="capture@example.test")
    contacts = EmailContacts(
        activation=oracle.route("operator@example.test"), owner=atlas.route("owner@example.test")
    )
    route = identity_contact(contacts)
    assert oracle.guard(route) == "pilot@example.com"
    assert route.original_email == "owner@example.test"
    assert atlas.guard(contacts.owner) == "capture@example.test"
    c = creation_case()
    inputs = user_input(
        c.intent.model_copy(update={"email_contacts": contacts}), c.identifier, "automation"
    )
    assert inputs.request.contact == route


# Production account contact retains the intended owner's exact address without an override.
def test_production_identity_contact_preserves_intended_owner():
    from otm.email_policy import EmailContacts, MailPolicy
    from otm.tenancies.setup_oci_policy import identity_contact

    policy = MailPolicy(environment="production")
    contacts = EmailContacts(
        activation=policy.route("operator@example.com"), owner=policy.route("owner@example.com")
    )
    assert policy.guard(identity_contact(contacts)) == "owner@example.com"


# New server-admitted intents select email owners while omission preserves historical audit hashes.
def test_owner_profile_is_frozen_in_intent_and_never_retrofitted():
    c = creation_case()
    historical = c.intent.model_dump(mode="json")
    assert "oci_owner_profile" not in historical
    legacy = user_input(c.intent, c.identifier, "owner")
    assert legacy.request.user_name.startswith("otm-owner-")
    assert legacy.request.owner_profile is None
    assert (
        type(c.intent).model_validate_json(json.dumps(historical)).model_dump(mode="json")
        == historical
    )
    current = type(c.intent).model_validate_json(
        json.dumps({**historical, "oci_owner_profile": "email-1"})
    )
    request = user_input(current, c.identifier, "owner")
    assert request.request.user_name == current.email_contacts.owner.original_email
    assert request.request.owner_profile == "email-1"
    assert user_input(current, c.identifier, "automation").request.owner_profile is None
    invalid = {**current.model_dump(mode="json"), "onboarding_version": 4}
    with pytest.raises(ValueError):
        type(c.intent).model_validate_json(json.dumps(invalid))


# A follow-on plan cannot switch away from the recipe authenticated in the original group step.
def test_console_recipe_downgrade_is_rejected_before_provider_access(monkeypatch):
    from test_onboarding_console_oci import console_case

    from otm.tenancies.setup_oci_inputs import ChildConsoleInput

    c = approval_case(monkeypatch)
    p = console_case()
    snapshot = p.console.policy()
    inputs = ChildConsoleInput(
        logical_key="group",
        recovery=p.binding,
        policy_fingerprint=p.console.desired.fingerprint,
        payload_hash=canonical_hash(p.console.payload("group", {})),
        snapshot=snapshot,
    )
    plan = ChildSetupPlan(
        step_key="oci:console:group",
        scope=p.scope,
        inputs=inputs,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
    )
    with pytest.raises(ValueError, match="OCI_CONSOLE_RECIPE_CHANGED"):
        require_fixed_plan(
            plan,
            c.intent,
            c.identifier,
            c.proof,
            Mock(),
            automation_public=Mock(),
            console_desired=p.console.desired,
            console_recipe=lambda: True,
        )


# Ordinary setup consent cannot stand in for an explicit, owner-inclusive shared-import approval.
def test_shared_import_requires_manifest_before_any_setup(monkeypatch):
    c = approval_case(monkeypatch)
    intent = c.intent.model_copy(update={"import_adoption_contract": "import-adoption-1"})
    with pytest.raises(ValueError, match="IMPORT_MANIFEST_EVIDENCE_INVALID"):
        approved_context(c.connection, c.intent.workspace_id, c.row, intent)
