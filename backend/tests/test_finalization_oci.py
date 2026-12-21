"""OCI finalization requires consent, fresh readiness and atomic registry publication."""

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4, uuid5

import pytest
from test_management_registration_oci import registration_case
from test_onboarding_retirement_oci import retirement_case

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_retirement_oci import (
    RETIREMENT_KEYS,
    ChildRetirementInput,
    ChildRetirementReceipt,
    retirement_keys,
)
from otm.providers.signing_key_rotation import SigningKeyMaterial
from otm.tenancies.finalization_oci import OciChildFinalization, finalization_consent
from otm.tenancies.management_registration_oci import register_child_management
from otm.tenancies.onboarding_contracts import OnboardingCommand, OnboardingEvidence
from otm.tenancies.setup_oci import OciChildSetupSteps, RetirementReadinessExpired
from otm.tenancies.setup_oci_contracts import ChildSetupPlan
from otm.tenancies.signing_key_records import current_key


# Real registered metadata backs unit transitions; provider qualification and SQL role enforcement
# remain independently tested adapters and disposable PostgreSQL cases, respectively.
def finalization_case(monkeypatch):
    c = registration_case(monkeypatch)
    c.genesis, c.registration_event = register_child_management(
        c.steps, c.identifier, c.policy, c.enqueuer
    )
    c.key = current_key(c.tables["otm_signing_credential"][0])
    temporary = retirement_case(monkeypatch)
    c.handoff = temporary.proof.model_copy(
        update={
            "child": c.genesis.signer.child,
            "scope": c.genesis.signer.subject.scope,
            "bootstrap_scim_id": "8" * 32,
            "activation_scim_id": "9" * 32,
            "administrator_targets": temporary.proof.administrator_targets.model_copy(
                update={"scope": c.genesis.signer.subject.scope}
            ),
        }
    )
    c.owner = c.genesis.signer.subject.model_copy(
        update={
            "purpose": "owner",
            "scim_id": "f" * 32,
            "user_ocid": "ocid1.user.oc1..syntheticowner",
            "user_name": "otm-owner-synthetic",
            "external_id": "synthetic-owner-marker",
        }
    )
    c.baseline_keys = ("policy", "quota", "budget")
    c.facts = {"oci:user:owner": NS(receipt=c.owner)}
    c.child.update(
        baseline_version_id=c.intent.baseline.id, revision=1, last_operation_id=c.identifier
    )
    c.member = dict(
        id=c.intent.pending_association_id,
        workspace_id=c.worker.workspace,
        tenancy_id=c.genesis.tenancy_id,
        person_id=c.intent.target.person_id,
        operation_id=c.identifier,
        status="pending",
        role="owner",
        user_ocid=None,
        revision=1,
    )
    c.person = dict(
        id=c.intent.target.person_id,
        workspace_id=c.worker.workspace,
        pending_operation_id=c.identifier,
    )
    c.workspace = dict(id=c.worker.workspace, registry_revision=0)
    for table, value in (
        ("otm_tenancy_membership", c.member),
        ("org_person", c.person),
        ("org_workspace", c.workspace),
        ("otm_operation", c.row),
    ):
        c.tables[table].append(value)
    c.kernel = OciChildSetupSteps(c.worker)
    c.kernel.evidence = Mock(side_effect=lambda connection, step: step["proof"])
    c.kernel.authorize = Mock(return_value=c.intent)
    c.command = OnboardingCommand(
        client_request_key=uuid4(),
        revision=c.row["revision"],
        action="finalize_setup",
        confirm_cleanup=True,
    )
    c.row["revision"] += 1
    consent = OnboardingEvidence(
        step="retire_temporary",
        outcome="accepted",
        safe_code="ONBOARDING_ACCEPTED",
        client_request_key=c.command.client_request_key,
        request_hash=canonical_hash(c.command.model_dump(mode="json")),
    )
    event = dict(
        id=uuid4(),
        workspace_id=c.worker.workspace,
        operation_id=c.identifier,
        kind="onboarding_action",
        contract_version="onboarding-1",
        data=consent.model_dump(mode="json"),
        data_hash=canonical_hash(consent.model_dump(mode="json")),
        actor_subject=c.actor.key,
        actor_snapshot=c.actor.model_dump(mode="json"),
    )
    c.tables["audit_event"].append(event)
    c.consent = event
    c.consent_step = dict(
        step_key="retire_temporary",
        command_kind="onboarding",
        workspace_id=c.worker.workspace,
        operation_id=c.identifier,
        intent_event_id=c.row["current_intent_event_id"],
        intent_revision=c.row["current_intent_revision"],
        evidence_event_id=event["id"],
        contract_version="onboarding-1",
        inputs={
            "command": c.command.model_dump(mode="json"),
            "tenancy_ocid": c.handoff.scope.tenancy_ocid,
            "baseline_id": str(c.intent.baseline.id),
        },
    )
    c.tables["otm_operation_step"].append(c.consent_step)
    c.approval = NS(cleanup_confirmed=True)
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.approved_context",
        Mock(return_value=(c.approval, c.handoff)),
    )
    c.runtime = Mock(steps=c.kernel, vault=c.original.vault, clock=c.worker.clock)
    c.runtime.policy.return_value = NS(policy=c.policy)
    material = SigningKeyMaterial(
        c.key.version, c.original.material.private_pem, c.original.material.private_pem
    )
    c.runtime.signing.material.return_value = material
    c.users = Mock()
    c.runtime.clients.return_value = c.users
    c.finalizer = OciChildFinalization(c.runtime, Mock(), c.enqueuer)
    c.finalizer.observe_baseline = Mock(return_value=c.baseline_keys)
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.load_intent", Mock(return_value=NS(intent=c.intent))
    )
    c.real_facts = c.finalizer.facts
    c.finalizer.facts = Mock(return_value=(c.intent, c.handoff, c.facts))
    return c


# A guard must fence the caller's original signer before any private material or OCI read.
@pytest.mark.parametrize(
    "damage", ["revision", "intent", "state", "key", "key_state", "consent", "deadline"]
)
def test_read_guard_pins_original_snapshot_before_first_read(monkeypatch, damage):
    from otm.providers.read_backoff_oci import retry_read

    c = finalization_case(monkeypatch)
    expected = dict(c.row)
    key, consent = c.key, c.consent_step["evidence_event_id"]
    deadline = c.worker.clock() + timedelta(seconds=30)
    if damage == "revision":
        c.row["revision"] += 1
    elif damage == "intent":
        c.row["current_intent_event_id"] = uuid4()
    elif damage == "state":
        c.row["state"] = "cancelled"
    elif damage == "key":
        monkeypatch.setattr(
            "otm.tenancies.finalization_oci.current_key", Mock(return_value=object())
        )
    elif damage == "key_state":
        c.tables["otm_signing_credential"][0]["state"] = "retired"
    elif damage == "consent":
        c.consent_step["evidence_event_id"] = uuid4()
    elif damage == "deadline":
        deadline = c.worker.clock() - timedelta(seconds=1)
    guard = c.finalizer.read_guard(expected, key, consent, deadline=deadline)
    read = Mock()
    with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
        retry_read(read, guard=guard)
    read.assert_not_called()
    c.runtime.signing.material.assert_not_called()


# Each retry fences current authority and key without rescanning the full immutable setup graph.
def test_registered_read_guard_avoids_repeated_full_graph_scans(monkeypatch):
    c = finalization_case(monkeypatch)
    c.finalizer.registered = Mock(side_effect=AssertionError("redundant full graph scan"))
    guard = c.finalizer.read_guard(c.row, c.key, c.consent_step["evidence_event_id"])
    guard()
    guard()
    c.finalizer.registered.assert_not_called()


# A signer or consent change while waiting prevents the next read even after a transient response.
def test_read_guard_rechecks_unregistered_candidate_between_attempts(monkeypatch):
    from otm.providers.read_backoff_oci import retry_read

    c = finalization_case(monkeypatch)
    original = (object(), "approved-hash")
    selection = Mock(side_effect=[original, (object(), "new-hash")])
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.OciAutomationSigner",
        Mock(return_value=NS(selection=selection)),
    )
    guard = c.finalizer.read_guard(
        c.row, original, c.consent_step["evidence_event_id"], registered=False
    )
    read = Mock(side_effect=TimeoutError())
    with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
        retry_read(read, guard=guard)
    read.assert_called_once()
    assert selection.call_count == 2


# Genuine final consent binds current actor/intent, exact reviewed child and pinned baseline.
@pytest.mark.parametrize(
    "damage", [None, "consent", "actor", "hash", "intent", "child", "baseline"]
)
def test_finalization_consent_rejects_stale_or_retargeted_review(monkeypatch, damage):
    c = finalization_case(monkeypatch)
    if damage == "consent":
        c.approval.cleanup_confirmed = False
    elif damage == "actor":
        c.consent["actor_subject"] = "actor:other"
    elif damage == "hash":
        c.consent["data_hash"] = "0" * 64
    elif damage == "intent":
        c.consent_step["intent_event_id"] = uuid4()
    elif damage == "child":
        c.consent_step["inputs"]["tenancy_ocid"] = "ocid1.tenancy.oc1..other"
    elif damage == "baseline":
        c.consent_step["inputs"]["baseline_id"] = str(uuid4())
    if damage:
        with pytest.raises(ValueError):
            finalization_consent(c.kernel, c.connection, c.row, c.intent)
    else:
        assert finalization_consent(c.kernel, c.connection, c.row, c.intent) == c.handoff


# Exact finalization consent remains sufficient without a laptop-specific child setting.
def test_finalization_has_no_per_test_settings_dependency(monkeypatch):
    c = finalization_case(monkeypatch)
    assert c.real_facts(c.connection, c.row) == (c.intent, c.handoff, {})
    c.runtime.settings_loader.assert_not_called()


# Registration replay preserves pending ownership, exact scope and the original key obligation.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "role",
        "member",
        "parent",
        "organization",
        "password",
        "exposed",
        "jobs",
        "expired",
        "source",
    ],
)
def test_finalization_registered_state_checks_current_owned_rows(monkeypatch, damage):
    c = finalization_case(monkeypatch)
    if damage == "role":
        c.member["role"] = "member"
    elif damage == "member":
        c.member["person_id"] = uuid4()
    elif damage == "parent":
        c.child["parent_tenancy_ocid"] = "ocid1.tenancy.oc1..other"
    elif damage == "organization":
        c.child["organization_id"] = "other-organization"
    elif damage == "password":
        c.tables["otm_credential"][0]["generation"] = 2
    elif damage == "exposed":
        c.tables["otm_credential"][0]["exposure_generation"] = 1
    elif damage == "jobs":
        c.connection.scalar.return_value = 0
    elif damage == "expired":
        c.worker.clock = Mock(return_value=c.key.retire_at)
    elif damage == "source":
        c.tables["audit_event"][1]["data_hash"] = "0" * 64
    if damage:
        with pytest.raises(ValueError):
            c.finalizer.registered(c.connection, c.row)
    else:
        result = c.finalizer.registered(c.connection, c.row)
        assert result[-1] == c.key and result[3] == c.genesis


# Exact receipts remain one-per-step; their independent actual absence checks are separate adapters.
def verified_retirement(c):
    protected = (c.genesis.signer.subject, c.genesis.recovery.subject, c.owner)
    for key in retirement_keys(c.handoff, protected):
        reference = c.genesis.signer.credential.model_copy(
            update={
                "binding": c.genesis.signer.credential.binding.model_copy(
                    update={
                        "purpose": "bootstrap-key",
                        "credential_id": uuid5(c.identifier, "bootstrap-credential"),
                    }
                )
            }
        )
        inputs = ChildRetirementInput(
            logical_key=key,
            handoff=c.handoff,
            protected=protected,
            reference=reference if key == "bootstrap_secret" else None,
            deletion_at=c.worker.clock() + timedelta(days=14)
            if key == "bootstrap_secret"
            else None,
        )
        plan = ChildSetupPlan(
            step_key="oci:retire:" + key,
            scope=c.handoff.scope,
            inputs=inputs,
            input_hash=canonical_hash(inputs.model_dump(mode="json")),
        )
        receipt = ChildRetirementReceipt(
            logical_key=key,
            scope=c.handoff.scope,
            resource_id=reference.secret_ocid if key == "bootstrap_secret" else "synthetic-target",
            deletion_at=inputs.deletion_at,
        )
        c.tables["otm_operation_step"].append(
            dict(
                workspace_id=c.worker.workspace,
                operation_id=c.identifier,
                step_key=plan.step_key,
                state="verified",
                effect_knowledge="known",
                contract_version="oci-setup-1",
                evidence_event_id=uuid4(),
                proof=NS(safe_code="OCI_SETUP_VERIFIED", plan=plan, receipt=receipt),
            )
        )


# Fresh readiness must recheck permanent access and reversible deletion scheduling on every resume.
@pytest.mark.parametrize("cancelled", [False, True])
def test_fresh_finalization_rechecks_completed_retirement_without_resending(monkeypatch, cancelled):
    c = finalization_case(monkeypatch)
    verified_retirement(c)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    retirement = Mock()
    retirement.absent.side_effect = (
        ValueError("schedule cancelled") if cancelled else lambda receipt, inputs: receipt
    )
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.ChildRetirementWriter", Mock(return_value=retirement)
    )
    if cancelled:
        with pytest.raises(ValueError, match="schedule cancelled"):
            c.finalizer.fresh(c.identifier)
        assert c.finalizer.ready_event_id is None
    else:
        users, handoff, facts, keys = c.finalizer.fresh(c.identifier)
        assert users is c.users and handoff == c.handoff and facts == c.facts
        assert keys == c.baseline_keys
        assert retirement.absent.call_count == 3
        assert [args.args[1].logical_key for args in retirement.absent.call_args_list] == [
            "bootstrap_user",
            "activation_user",
            "bootstrap_secret",
        ]
        assert c.finalizer.authorize_retirement(c.connection, c.row, c.intent, Mock()) is True
    retirement.retire.assert_not_called()


# Local completion cannot partly activate an owner or clear reservations before all four proofs.
@pytest.mark.parametrize("damage", [None, "retirement", "readiness", "state", "paused"])
def test_activation_requires_all_cleanup_and_updates_exact_rows_together(monkeypatch, damage):
    c = finalization_case(monkeypatch)
    verified_retirement(c)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    monkeypatch.setattr("otm.tenancies.finalization_oci.ChildRetirementWriter", Mock())
    c.finalizer.fresh(c.identifier)
    if damage == "retirement":
        c.tables["otm_operation_step"][-1]["state"] = "running"
    elif damage == "readiness":
        c.finalizer.selected_hash = None
    elif damage == "state":
        c.row["state"] = "needs_attention"
    elif damage == "paused":
        # Pause after readiness and all four verified receipts, before the atomic publication.
        def require_write(connection, row, *, writing=True):
            if writing:
                raise ValueError("OCI_CREATION_CONFIGURATION_CHANGED")
            return c.intent

        c.worker._intent = Mock(side_effect=require_write)
    if damage:
        with pytest.raises(ValueError):
            c.finalizer.activate(c.identifier)
        assert c.child["status"] == c.member["status"] == "pending"
        assert c.person["pending_operation_id"] == c.identifier
        return
    assert c.finalizer.activate(c.identifier) is True
    assert c.child["status"] == c.member["status"] == "active"
    assert c.child["operation_id"] is None and c.member["operation_id"] is None
    assert c.member["user_ocid"] == c.owner.user_ocid
    assert c.person["pending_operation_id"] is None and c.workspace["registry_revision"] == 1
    assert c.row["state"] == "succeeded"
    completed = [
        e for e in c.tables["audit_event"] if e["data"].get("safe_code") == "OCI_SETUP_COMPLETED"
    ]
    assert len(completed) == 1
    assert len(completed[0]["data"]["retirement_event_ids"]) == 4
    c.original.vault.stage_version.assert_not_called()


# A mutable succeeded projection alone cannot manufacture historical completion; later legitimate
# ownership/credential changes must not erase an authenticated completion transaction.
@pytest.mark.parametrize(
    "damage", [None, "later_changes", "missing", "actor", "hash", "intent", "retired"]
)
def test_completion_requires_protected_exact_history_not_current_entitlements(monkeypatch, damage):
    from otm.tenancies.finalization_oci import completed_finalization

    c = finalization_case(monkeypatch)
    verified_retirement(c)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    monkeypatch.setattr("otm.tenancies.finalization_oci.ChildRetirementWriter", Mock())
    c.finalizer.fresh(c.identifier)
    assert c.finalizer.activate(c.identifier)
    event = next(
        e for e in c.tables["audit_event"] if e["data"].get("safe_code") == "OCI_SETUP_COMPLETED"
    )
    if damage == "later_changes":
        c.child["status"] = "terminated"
        c.member["status"] = "revoked"
        c.tables["otm_signing_credential"][0]["generation"] = 2
    elif damage == "missing":
        c.consent_step["contract_version"] = "onboarding-1"
    elif damage == "actor":
        event["actor_subject"] = "actor:other"
    elif damage == "hash":
        event["data_hash"] = "0" * 64
    elif damage == "intent":
        c.row["current_intent_event_id"] = uuid4()
    elif damage == "retired":
        c.tables["otm_operation_step"][-1]["evidence_event_id"] = uuid4()
    if damage not in {None, "later_changes"}:
        with pytest.raises(ValueError):
            completed_finalization(c.kernel, c.connection, c.row, c.intent)
    else:
        proof = completed_finalization(c.kernel, c.connection, c.row, c.intent)
        assert proof.safe_code == "OCI_SETUP_COMPLETED"
        assert c.finalizer.run(c.identifier) is True
    c.runtime.clients.reset_mock()
    c.original.vault.stage_version.assert_not_called()


# Orchestration preserves held writes and orders a fresh final check before local activation.
@pytest.mark.parametrize("registered,retired", [(False, False), (False, True), (True, True)])
@pytest.mark.parametrize("age", [0, 19, 20, 31])
def test_finalizer_orchestrates_existing_worker_without_duplicate_setup(
    monkeypatch, registered, retired, age
):
    c = finalization_case(monkeypatch)
    if not registered:
        c.tables["audit_event"][:] = [
            e for e in c.tables["audit_event"] if e["contract_version"] != "oci-management-1"
        ]
    c.finalizer.fresh = Mock(return_value=(c.users, c.handoff, c.facts, c.baseline_keys))
    c.facts.update(
        {
            "oci:user:automation": NS(receipt=c.genesis.signer.subject),
            "oci:user:recovery": NS(receipt=c.genesis.recovery.subject),
        }
    )
    c.finalizer.provider_checks = Mock()
    c.finalizer.activate = Mock(return_value=True)
    c.finalizer.finish_reads = Mock()
    c.finalizer.registered = Mock(
        return_value=(c.intent, c.handoff, c.facts, c.genesis, c.registration_event, c.key)
    )
    c.finalizer.readiness = Mock(
        return_value=NS(operation_revision=c.row["revision"], checked_at=c.worker.clock())
    )
    register = Mock()
    monkeypatch.setattr("otm.tenancies.finalization_oci.register_child_management", register)
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.OciAutomationSigner",
        Mock(return_value=NS(selection=Mock(return_value=(c.genesis.signer, Mock())))),
    )
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.inspect_automation_signer",
        Mock(return_value=(Mock(), c.users)),
    )

    # Refresh callback must succeed before the retirement runner reports its exact receipts.
    def retire(*args, **kwargs):
        c.finalizer.readiness.return_value.checked_at = c.worker.clock() - timedelta(seconds=age)
        assert kwargs["verify_management"]() is True
        assert c.finalizer.fresh.call_count == 1 + int(age >= 20)
        c.finalizer.readiness.return_value.checked_at = c.worker.clock()
        assert kwargs["verify_management"]() is True
        return (Mock(),) if retired else None

    mutation = Mock(side_effect=retire)
    monkeypatch.setattr("otm.tenancies.finalization_oci.retire_child_access", mutation)
    assert c.finalizer.run(c.identifier) is retired
    assert register.call_count == (0 if registered else 1)
    assert c.finalizer.activate.call_count == int(retired)
    assert c.finalizer.fresh.call_count == 1 + int(age >= 20)
    assert c.finalizer.finish_reads.call_count == int(retired)


# All permanent identities, exact single key, unchanged password, Console graph and baseline must
# pass independent reads before any temporary account can be selected for destructive retirement.
@pytest.mark.parametrize(
    "damage,refresh",
    [
        (damage, refresh)
        for damage in (None, "adopted", "extra_key", "network", "material")
        for refresh in (False, True)
    ]
    + [("quota", False), ("budget", False)],
)
def test_provider_readiness_reads_complete_permanent_configuration(monkeypatch, damage, refresh):
    from otm.providers.onboarding_console_oci import KEYS

    c = finalization_case(monkeypatch)
    c.runtime.settings_loader.return_value.recovery_console = NS(
        fingerprint=c.intent.recovery_console_fingerprint if damage != "network" else "changed"
    )
    facts = {
        "oci:user:" + p: NS(receipt=Mock(), plan=Mock())
        for p in ("automation", "recovery", "owner")
    }
    for p in ("automation", "recovery", "owner"):
        for k in ("group", "role"):
            facts[f"oci:access:{p}:{k}"] = NS(receipt=Mock(), plan=Mock())
    for k in KEYS + ("policy",):
        facts["oci:console:" + k] = NS(receipt=Mock(), plan=Mock())
    facts["oci:set_recovery_password"] = NS(receipt=Mock(), plan=Mock())
    facts["oci:access:automation:key"] = NS(receipt=Mock(), plan=Mock())
    for key in c.baseline_keys:
        facts["oci:baseline:" + canonical_hash(key)] = NS(receipt=NS(logical_key=key))
    access = Mock()
    access._keys.return_value = [NS(fingerprint=c.key.version.fingerprint)] * (
        2 if damage == "extra_key" else 1
    )
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.ChildAccessWriter", Mock(return_value=access)
    )
    password = Mock()
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.read_accepted_recovery_installation", password
    )
    console = Mock()
    console.keys = (
        "group",
        "perimeter",
        "subject",
        "network",
        "allow_conditions",
        "deny_conditions",
        "allow",
        "deny",
    )
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.ChildConsoleWriter", Mock(return_value=console)
    )
    baseline = Mock()
    baseline.keys.return_value = c.baseline_keys
    c.finalizer.baseline_factory = Mock(return_value=baseline)
    if damage in {"quota", "budget"}:
        # A failed permanent read of either service stops the actual finalizer before retirement.
        def check_baseline(bindings, **kwargs):
            assert damage in {binding.logical_key for binding in bindings}
            raise ValueError("BASELINE_OBJECT_UNVERIFIED")

        baseline.read_many.side_effect = check_baseline
        c.finalizer.observe_baseline = OciChildFinalization.observe_baseline.__get__(c.finalizer)
        c.finalizer.facts.return_value = (c.intent, c.handoff, facts)
        retirement = Mock()
        monkeypatch.setattr("otm.tenancies.finalization_oci.retire_child_access", retirement)
        with pytest.raises(ValueError, match="BASELINE_OBJECT_UNVERIFIED"):
            c.finalizer.run(c.identifier)
        retirement.assert_not_called()
        assert c.finalizer.ready_event_id is None
        return
    adopted = damage == "adopted"
    if adopted:
        damage = None
        owner = c.owner.model_copy(
            update={
                "adopted": True,
                "user_ocid": c.handoff.activation_user_ocid,
                "scim_id": c.handoff.activation_scim_id,
                "external_id": None,
            }
        )
        facts["oci:user:owner"].receipt = owner
        monkeypatch.setattr(
            "otm.providers.activation_owner_oci.activation_subject", Mock(return_value=owner)
        )
    if damage == "material":
        from dataclasses import replace

        original = c.runtime.signing.material.return_value
        c.runtime.signing.material.return_value = replace(
            original, version=original.version.model_copy(update={"secret_version": "other"})
        )
    if damage:
        with pytest.raises(ValueError):
            c.finalizer.provider_checks(
                c.users, c.intent, c.handoff, facts, managed_key=c.key, verify_baseline=not refresh
            )
        baseline.read_many.assert_not_called()
    else:
        assert (
            c.finalizer.provider_checks(
                c.users, c.intent, c.handoff, facts, managed_key=c.key, verify_baseline=not refresh
            )
            == c.baseline_keys
        )
        if adopted:
            access.read_administrator_assignments.assert_called_once_with(
                owner,
                tuple(facts[f"oci:access:owner:{kind}"].receipt for kind in ("group", "role")),
            )
            assert c.users.inspect.call_count == 2 and access.read.call_count == 5
        else:
            assert c.users.inspect.call_count == 3 and access.read.call_count == 7
        password.assert_called_once()
        console.applied.assert_called_once()
        if refresh:
            baseline.read_many.assert_not_called()
            baseline.read.assert_called_once_with(
                facts["oci:baseline:" + canonical_hash("policy")].receipt
            )
        else:
            baseline.read_many.assert_called_once_with(
                tuple(
                    facts["oci:baseline:" + canonical_hash(key)].receipt for key in c.baseline_keys
                )
            )
        c.users.create.assert_not_called()


# Historical machine-login deprecation is narrowly exempted; every other setup failure still holds.
@pytest.mark.parametrize("mode", ["verified", "obsolete", "retired", "unknown", "failed"])
def test_finalization_facts_preserve_only_explicit_obsolete_exception(monkeypatch, mode):
    c = finalization_case(monkeypatch)
    key = (
        "oci:verify_recovery"
        if mode == "obsolete"
        else "oci:retire:bootstrap_key"
        if mode == "retired"
        else "oci:user:automation"
    )
    step = dict(
        workspace_id=c.worker.workspace,
        operation_id=c.identifier,
        contract_version="oci-setup-1",
        step_key=key,
        state="failed" if mode == "failed" else "verified",
        effect_knowledge="unknown" if mode == "unknown" else "known",
        proof=NS(
            safe_code="OCI_SETUP_NOT_REQUIRED" if mode == "obsolete" else "OCI_SETUP_VERIFIED",
            plan=Mock(),
        ),
    )
    c.tables["otm_operation_step"].append(step)
    if mode in {"unknown", "failed"}:
        with pytest.raises(ValueError, match="INCOMPLETE"):
            c.real_facts(c.connection, c.row)
    else:
        facts = c.real_facts(c.connection, c.row)[-1]
        assert set(facts) == ({key} if mode == "verified" else set())


# Readiness is short lived and cannot migrate to another consent, key, worker or operation revision.
@pytest.mark.parametrize(
    "damage", ["missing", "actor", "hash", "age", "future", "revision", "consent", "key"]
)
def test_retirement_egress_rejects_stale_or_substituted_readiness(monkeypatch, damage):
    c = finalization_case(monkeypatch)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    c.finalizer.fresh(c.identifier)
    event = c.tables["audit_event"][-1]
    if damage == "missing":
        c.finalizer.ready_event_id = None
    elif damage == "actor":
        event["actor_subject"] = "actor:other"
    elif damage == "hash":
        event["data_hash"] = "0" * 64
    elif damage == "age":
        c.worker.clock = Mock(return_value=c.worker.clock() + timedelta(seconds=31))
    elif damage == "future":
        c.worker.clock = Mock(return_value=c.worker.clock() - timedelta(seconds=1))
    elif damage == "revision":
        c.row["revision"] += 2
    elif damage == "consent":
        c.consent_step["evidence_event_id"] = uuid4()
    elif damage == "key":
        c.finalizer.selected_hash = "0" * 64
    assert c.finalizer.authorize_retirement(c.connection, c.row, c.intent, Mock()) is False


# Access refresh preserves the original baseline observation and fails closed on anchor changes.
@pytest.mark.parametrize("changed", [False, True])
def test_access_refresh_retains_once_per_run_baseline_evidence(monkeypatch, changed):
    c = finalization_case(monkeypatch)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    c.finalizer.fresh(c.identifier)
    original = c.tables["audit_event"][-1]
    c.worker.clock = Mock(return_value=c.worker.clock() + timedelta(seconds=31))
    if changed:
        c.finalizer.baseline_anchor = "changed"
        with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
            c.finalizer.fresh(c.identifier)
        assert c.finalizer.provider_checks.call_count == 1
    else:
        c.finalizer.fresh(c.identifier)
        latest = c.tables["audit_event"][-1]["data"]
        assert latest["baseline_event_id"] == str(original["id"])
        assert latest["baseline_checked_at"] == original["data"]["baseline_checked_at"]
        assert latest["checked_at"] != latest["baseline_checked_at"]
        assert [
            call.kwargs["verify_baseline"] for call in c.finalizer.provider_checks.call_args_list
        ] == [False, False]
        c.finalizer.observe_baseline.assert_called_once()


# A slow baseline retains its true observation time without consuming the access-read deadline.
@pytest.mark.parametrize("baseline_seconds,access_seconds", [(40, 5), (121, 0), (1, 31)])
def test_baseline_observation_and_access_have_separate_bounded_windows(
    monkeypatch, baseline_seconds, access_seconds
):
    c = finalization_case(monkeypatch)
    original = c.worker.clock()
    now = [original]
    c.worker.clock = lambda: now[0]

    # Advance the clock as provider reads would, preserving the exact bound operation context.
    def baseline(*args):
        now[0] += timedelta(seconds=baseline_seconds)
        args[-1]()
        return c.baseline_keys

    # Access observations begin only after baseline readback and still expire before publication.
    def access(*args, **kwargs):
        now[0] += timedelta(seconds=access_seconds)
        kwargs["read_guard"]()
        return c.baseline_keys

    c.finalizer.observe_baseline.side_effect = baseline
    c.finalizer.provider_checks = Mock(side_effect=access)
    if baseline_seconds > 120 or access_seconds > 30:
        with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
            c.finalizer.fresh(c.identifier)
        assert c.finalizer.ready_event_id is None
    else:
        c.finalizer.fresh(c.identifier)
        ready = c.tables["audit_event"][-1]["data"]
        assert ready["baseline_checked_at"] == original.isoformat().replace("+00:00", "Z")
        assert ready["checked_at"] == (
            original + timedelta(seconds=baseline_seconds)
        ).isoformat().replace("+00:00", "Z")
        assert c.finalizer.authorize_retirement(c.connection, c.row, c.intent, Mock())


# Only the exact two-transition deletion result carries READY, retaining its original timestamp.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "missing",
        "state",
        "proof",
        "plan",
        "phase",
        "revision",
        "claim",
        "stage",
        "order",
        "historical",
        "unproved_history",
        "ack",
        "bad_ack",
    ],
)
def test_ready_carry_requires_authenticated_ordered_own_progress(monkeypatch, damage):
    c = finalization_case(monkeypatch)
    c.row["effect_knowledge"] = "known"
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    c.finalizer.fresh(c.identifier)
    original = c.tables["audit_event"][-1]["data"]
    revision = c.row["revision"]
    verified_retirement(c)
    step = c.tables["otm_operation_step"][-4]
    plan = step["proof"].plan
    step["proof"].operation_revision = revision + 1
    step["proof"].attempt_id = uuid4()
    c.row.update(revision=revision + 2, stage=plan.step_key)
    previous = None
    if damage == "missing":
        c.tables["otm_operation_step"].remove(step)
    elif damage == "state":
        step["state"] = "needs_attention"
    elif damage == "proof":
        step["proof"].safe_code = "OCI_SETUP_RECEIPTED"
    elif damage == "plan":
        plan = plan.model_copy(update={"input_hash": "0" * 64})
    elif damage == "phase":
        c.row["state"] = "running"
    elif damage == "revision":
        c.row["revision"] += 1
    elif damage == "claim":
        step["proof"].operation_revision += 1
    elif damage == "stage":
        c.row["stage"] = "unrelated"
    elif damage == "order":
        step = c.tables["otm_operation_step"][-3]
        plan = step["proof"].plan
        step["proof"].operation_revision = revision + 1
        c.row["stage"] = plan.step_key
    elif damage in {"historical", "unproved_history"}:
        c.row["revision"] = revision
        previous = dict(step) if damage == "historical" else None
    elif damage in {"ack", "bad_ack"}:
        c.row["revision"] = revision + 1
        step["proof"].operation_revision = revision
        prior = NS(**vars(step["proof"]))
        prior.safe_code = "OCI_SETUP_RECEIPTED" if damage == "ack" else "OCI_SETUP_UNCERTAIN"
        previous = {**step, "proof": prior}
        c.finalizer.fresh = Mock()
    if damage not in {None, "historical", "ack"}:
        with pytest.raises(ValueError):
            c.finalizer.carry_ready(c.identifier, plan, previous)
    else:
        c.finalizer.carry_ready(c.identifier, plan, previous)
        if damage == "ack":
            c.finalizer.fresh.assert_called_once_with(c.identifier)
        elif damage is None:
            carried = c.tables["audit_event"][-1]["data"]
            assert carried["operation_revision"] == revision + 2
            assert carried["checked_at"] == original["checked_at"]
            assert carried["baseline_checked_at"] == original["baseline_checked_at"]


# Final direct readbacks do not repeat the baseline; expired access triggers a separate refresh.
@pytest.mark.parametrize(
    "mode", ["direct", "expired", "expires_during_reads", "missing", "revision"]
)
def test_final_readbacks_use_uncached_retirement_clients(monkeypatch, mode):
    c = finalization_case(monkeypatch)
    verified_retirement(c)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    writer = Mock()
    monkeypatch.setattr(
        "otm.tenancies.finalization_oci.ChildRetirementWriter", Mock(return_value=writer)
    )
    c.finalizer.fresh(c.identifier)
    writer.absent.reset_mock()
    refresh = c.finalizer.fresh = Mock()
    if mode == "expired":
        c.worker.clock = Mock(return_value=c.worker.clock() + timedelta(seconds=31))
    elif mode == "expires_during_reads":
        writer.absent.side_effect = lambda *args: setattr(
            c.worker, "clock", Mock(return_value=c.worker.clock() + timedelta(seconds=11))
        )
    elif mode == "missing":
        c.tables["otm_operation_step"].pop()
    elif mode == "revision":
        c.row["revision"] += 1
    if mode in {"missing", "revision"}:
        with pytest.raises(ValueError):
            c.finalizer.finish_reads(c.identifier)
    else:
        c.finalizer.finish_reads(c.identifier)
        assert refresh.call_count == int(mode != "direct")
        assert writer.absent.call_count == (0 if mode == "expired" else 3)


# Permanent sign-in proves exact human inventory again before import publication.
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("existing_client", [False, True])
def test_shared_import_checks_human_inventory_before_final_publication(
    monkeypatch, changed, existing_client
):
    c = finalization_case(monkeypatch)
    c.facts.update(
        {
            "import_manifest": NS(inventory=("expected",)),
            "oci:user:automation": NS(receipt=c.genesis.signer.subject),
            "oci:user:recovery": NS(receipt=c.genesis.recovery.subject),
        }
    )
    policy = Mock()
    c.facts["oci:baseline:" + canonical_hash("policy")] = NS(receipt=policy)
    c.finalizer.registered = Mock(
        return_value=(c.intent, c.handoff, c.facts, c.genesis, c.registration_event, c.key)
    )
    c.finalizer.readiness = Mock(
        return_value=NS(
            retirement_checks=RETIREMENT_KEYS,
            operation_revision=c.row["revision"],
            checked_at=c.worker.clock() - timedelta(seconds=31),
            consent_event_id=c.consent["id"],
        )
    )
    c.finalizer.fresh = Mock()
    guard = Mock()
    c.finalizer.read_guard = Mock(return_value=guard)
    inspect = Mock(return_value=("changed",) if changed else ("expected",))
    monkeypatch.setattr("otm.tenancies.finalization_oci.observe_import_access", inspect)
    if changed:
        with pytest.raises(ValueError, match="IMPORT_INVENTORY_CHANGED"):
            c.finalizer.finish_reads(c.identifier, c.users if existing_client else None)
        c.finalizer.fresh.assert_not_called()
    else:
        c.finalizer.finish_reads(c.identifier, c.users if existing_client else None)
        c.finalizer.fresh.assert_called_once_with(c.identifier)
    inspect.assert_called_once_with(
        c.users,
        c.handoff,
        guard,
        protected=(
            c.genesis.signer.subject.user_ocid,
            c.genesis.recovery.subject.user_ocid,
        ),
        baseline_policy=(policy, c.finalizer.baseline_factory.return_value.marker.return_value),
        reviewed=c.facts["import_manifest"].inventory,
    )
    assert c.runtime.clients.call_count == int(not existing_client)


# Historical completion must agree with the three exact bootstrap retirements and registered owner.
def test_activation_owner_survives_finalization(monkeypatch):
    from otm.tenancies.finalization_oci import completed_finalization

    c = finalization_case(monkeypatch)
    c.owner = c.owner.model_copy(
        update={
            "adopted": True,
            "user_ocid": c.handoff.activation_user_ocid,
            "scim_id": c.handoff.activation_scim_id,
            "external_id": None,
        }
    )
    c.facts["oci:user:owner"].receipt = c.owner
    verified_retirement(c)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    monkeypatch.setattr("otm.tenancies.finalization_oci.ChildRetirementWriter", Mock())
    c.finalizer.fresh(c.identifier)
    assert c.finalizer.activate(c.identifier)
    assert c.member["user_ocid"] == c.handoff.activation_user_ocid
    completed = completed_finalization(c.kernel, c.connection, c.row, c.intent)
    assert completed.retirement_checks == ("bootstrap_key", "bootstrap_user", "bootstrap_secret")


# Only a current running retirement with intact consent can signal expiry for renewal.
def test_retirement_expiry_signal_requires_exact_claim(monkeypatch):
    c = finalization_case(monkeypatch)
    c.finalizer.provider_checks = Mock(return_value=c.baseline_keys)
    c.finalizer.fresh(c.identifier)
    plan = NS(step_key="oci:retire:bootstrap_user")
    c.row.update(state="running", stage=plan.step_key, revision=c.row["revision"] + 1)
    args = (c.connection, c.row, c.intent, plan)
    now = c.worker.clock()
    c.worker.clock = Mock(return_value=now + timedelta(seconds=30))
    assert c.finalizer.authorize_retirement(*args)
    c.worker.clock.return_value += timedelta(microseconds=1)
    with pytest.raises(RetirementReadinessExpired):
        c.finalizer.authorize_retirement(*args)
    c.consent_step["evidence_event_id"] = uuid4()
    assert not c.finalizer.authorize_retirement(*args)
