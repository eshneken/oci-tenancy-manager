"""Exact retirement contracts and durable claims fence destructive writes."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_onboarding_retirement_oci import retirement_case
from test_setup_oci import setup_case

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_retirement_oci import RETIREMENT_KEYS, ChildRetirementReceipt
from otm.tenancies.retirement_oci import retire_child_access
from otm.tenancies.setup_oci import ChildSetupBlocked, OciChildSetupSteps
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan
from otm.tenancies.setup_oci_policy import require_fixed_plan


# Accepted deletion acknowledgements reconcile through the same no-resend kernel as setup writes.
@pytest.mark.parametrize("key", RETIREMENT_KEYS)
def test_retirement_receipt_reconciles_without_second_delete(monkeypatch, key):
    c, r = setup_case(), retirement_case(monkeypatch, key)
    c.row["wait_reason"] = "oci_finalize"
    c.plan = ChildSetupPlan(
        step_key="oci:retire:" + key,
        scope=r.scope,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
        inputs=r.inputs,
    )
    c.receipt = ChildRetirementReceipt(
        logical_key=key,
        scope=r.scope,
        resource_id=r.retirement.target(r.inputs),
        deletion_at=r.inputs.deletion_at,
    )
    c.verify.side_effect = TimeoutError()
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    assert c.row["effect_knowledge"] == "unknown"
    c.verify.side_effect = lambda receipt: receipt
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) == c.receipt
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) == c.receipt
    c.mutate.assert_called_once()


# Scope, exact ID, schedule and input commitments stay fixed even when a provider returns success.
@pytest.mark.parametrize("damage", ["key", "target", "schedule", "scope", "hash"])
def test_retirement_acknowledgement_rejects_changed_target(monkeypatch, damage):
    c, r = setup_case(), retirement_case(monkeypatch, "bootstrap_secret")
    c.row["wait_reason"] = "oci_finalize"
    plan = ChildSetupPlan(
        step_key="oci:retire:bootstrap_secret",
        scope=r.scope,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
        inputs=r.inputs,
    )
    receipt = ChildRetirementReceipt(
        logical_key="bootstrap_secret",
        scope=r.scope,
        resource_id=r.inputs.reference.secret_ocid,
        deletion_at=r.inputs.deletion_at,
    )
    if damage == "key":
        receipt = receipt.model_copy(update={"logical_key": "activation_user"})
    elif damage == "target":
        receipt = receipt.model_copy(update={"resource_id": "unrelated"})
    elif damage == "schedule":
        receipt = receipt.model_copy(update={"deletion_at": None})
    elif damage == "scope":
        receipt = receipt.model_copy(
            update={
                "scope": r.scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
            }
        )
    else:
        plan = plan.model_copy(update={"input_hash": "0" * 64})
    with pytest.raises(ValueError):
        ChildSetupEvidence.model_validate_json(
            ChildSetupEvidence.model_construct(
                safe_code="OCI_SETUP_RECEIPTED",
                operation_id=c.identifier,
                attempt_id=c.identifier,
                operation_revision=2,
                plan=plan,
                receipt=receipt,
            ).model_dump_json()
        )


# Cleanup consent is checked by fixed authorization, not a provider closure's consent argument.
def test_retirement_policy_requires_explicit_human_cleanup_consent(monkeypatch):
    c, r = setup_case(), retirement_case(monkeypatch)
    c.row["wait_reason"] = "oci_finalize"
    plan = ChildSetupPlan(
        step_key="oci:retire:bootstrap_key",
        scope=r.scope,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
        inputs=r.inputs,
    )
    with pytest.raises(ValueError, match="NOT_APPROVED"):
        require_fixed_plan(plan, c.intent, c.identifier, r.proof, Mock(), automation_public=Mock())


# Complete baseline verification precedes the first deletion; each later deletion has one parent.
@pytest.mark.parametrize("key", RETIREMENT_KEYS)
@pytest.mark.parametrize("damage", [None, "protected", "handoff", "prerequisite", "reference"])
def test_retirement_fixed_policy_binds_all_targets_and_order(monkeypatch, key, damage):
    from otm.providers.onboarding_baseline_oci import ChildBaselineScope, ChildBaselineWriter

    c, r = setup_case(), retirement_case(monkeypatch, key)
    c.row["wait_reason"] = "oci_finalize"
    values = {"oci:user:" + p.purpose: p for p in r.protected}
    writer = ChildBaselineWriter(
        ChildBaselineScope(
            parent_tenancy_ocid=r.scope.parent_tenancy_ocid,
            tenancy_ocid=r.scope.tenancy_ocid,
            environment=c.intent.oci_resource_environment,
            billing_currency=c.intent.oci_billing_currency,
        ),
        c.intent.baseline,
        None,
        None,
        None,
        None,
    )
    index = RETIREMENT_KEYS.index(key)
    prerequisites = (
        ("oci:retire:" + RETIREMENT_KEYS[index - 1],)
        if index
        else tuple("oci:baseline:" + canonical_hash(k) for k in writer.keys())
        + ("oci:set_recovery_password", "oci:console:policy", "oci:access:owner:role")
    )
    inputs, handoff, reference = r.inputs, r.proof, r.prepared.reference
    if damage == "protected":
        inputs = inputs.model_copy(update={"protected": tuple(reversed(r.protected))})
    elif damage == "handoff":
        handoff = handoff.model_copy(update={"activation_scim_id": "e" * 32})
    elif damage == "prerequisite":
        prerequisites = ()
    elif damage == "reference":
        reference = reference.model_copy(update={"secret_ocid": reference.secret_ocid + "other"})
    plan = ChildSetupPlan(
        step_key="oci:retire:" + key,
        scope=r.scope,
        inputs=inputs,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        prerequisites=prerequisites,
    )

    # Recompute dependencies through the production policy with independently selected receipts.
    def authorize():
        return require_fixed_plan(
            plan,
            c.intent,
            c.identifier,
            handoff,
            values.__getitem__,
            automation_public=Mock(),
            bootstrap_reference=lambda: reference,
            cleanup_approved=True,
        )

    if damage is None or damage == "reference" and key != "bootstrap_secret":
        authorize()
    else:
        with pytest.raises(ValueError, match="PLAN_CHANGED"):
            authorize()


# A restart keeps verified key absence and the original Vault deletion time without another DELETE.
def test_ordered_retirement_resume_keeps_verified_key_absence(monkeypatch):
    c, r = setup_case(), retirement_case(monkeypatch)
    c.row["wait_reason"] = "oci_finalize"
    c.kernel.bootstrap_reference = Mock(return_value=r.prepared.reference)
    fractional_now = c.authority.clock().replace(microsecond=123456)
    c.authority.clock = lambda: fractional_now
    writer, calls = Mock(), []

    # Acknowledgements persist before independent absence checks can fail or the process exits.
    def retire(frozen, *, consent, before_send, capture_receipt):
        assert consent is True
        calls.append(frozen.logical_key)
        before_send()
        capture_receipt(
            ChildRetirementReceipt(
                logical_key=frozen.logical_key,
                scope=r.scope,
                resource_id=r.retirement.target(frozen),
                deletion_at=frozen.deletion_at,
            )
        )

    writer.retire.side_effect = retire
    writer.absent.side_effect = lambda receipt, frozen: receipt
    monkeypatch.setattr(
        "otm.tenancies.retirement_oci.ChildRetirementWriter", Mock(return_value=writer)
    )
    management = Mock(return_value=True)
    args = (c.kernel, c.identifier, r.writer, r.proof, r.protected, r.vault, {"policy": Mock()})
    result = retire_child_access(*args, verify_management=management)
    assert list(result) == list(RETIREMENT_KEYS)
    schedule = result["bootstrap_secret"].deletion_at
    assert schedule.microsecond == 0
    replay = retire_child_access(*args, verify_management=management)
    assert replay["bootstrap_secret"].deletion_at == schedule
    assert calls == list(RETIREMENT_KEYS)
    assert management.call_count == 8


# Management failure stops before a retirement claim or any destructive provider request.
def test_retirement_management_failure_preserves_every_temporary_target(monkeypatch):
    c, r = setup_case(), retirement_case(monkeypatch)
    c.row["wait_reason"] = "oci_finalize"
    with pytest.raises(RuntimeError, match="management unavailable"):
        retire_child_access(
            c.kernel,
            c.identifier,
            r.writer,
            r.proof,
            r.protected,
            r.vault,
            {},
            verify_management=Mock(side_effect=RuntimeError("management unavailable")),
        )
    assert not c.steps and not c.writes


# False, absent and truthy nonboolean results cannot accidentally authorize destructive cleanup.
@pytest.mark.parametrize("result", [False, None, "ready"])
def test_retirement_requires_positive_management_result(monkeypatch, result):
    c, r = setup_case(), retirement_case(monkeypatch)
    c.row["wait_reason"] = "oci_finalize"
    with pytest.raises(ValueError, match="MANAGEMENT_NOT_VERIFIED"):
        retire_child_access(
            c.kernel,
            c.identifier,
            r.writer,
            r.proof,
            r.protected,
            r.vault,
            {},
            verify_management=Mock(return_value=result),
        )
    assert not c.steps and not c.writes


# A direct kernel caller cannot bypass the finalization-only readiness transaction.
@pytest.mark.parametrize("mode", ["missing", "false", "wrong_phase", "ready"])
def test_retirement_kernel_requires_owned_ready_finalization(monkeypatch, mode):
    c, r = setup_case(), retirement_case(monkeypatch)
    c.row["wait_reason"] = "oci_finalize"
    c.authority._intent.return_value = c.intent
    c.row["wait_reason"] = "oci_setup" if mode == "wrong_phase" else "oci_finalize"
    approval = SimpleNamespace(
        cleanup_confirmed=True, recovery_policy_fingerprint=c.intent.recovery_console_fingerprint
    )
    monkeypatch.setattr(
        "otm.tenancies.setup_oci.approved_context", Mock(return_value=(approval, r.proof))
    )
    authorizer = Mock(return_value=mode != "false")
    c.kernel.retirement_authorizer = None if mode == "missing" else authorizer
    policy = Mock(side_effect=RuntimeError("reached fixed policy"))
    monkeypatch.setattr("otm.tenancies.setup_oci.require_fixed_plan", policy)
    plan = ChildSetupPlan(
        step_key="oci:retire:bootstrap_key",
        scope=r.scope,
        inputs=r.inputs,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
    )
    if mode == "ready":
        with pytest.raises(RuntimeError, match="reached fixed policy"):
            OciChildSetupSteps.authorize(c.kernel, c.connection, c.row, plan)
        authorizer.assert_called_once()
    else:
        with pytest.raises(ChildSetupBlocked, match="MANAGEMENT_NOT_VERIFIED"):
            OciChildSetupSteps.authorize(c.kernel, c.connection, c.row, plan)
        policy.assert_not_called()


# Original custody requires a verified known bootstrap step and its authenticated worker event.
@pytest.mark.parametrize("damage", [None, "missing", "purpose", "step", "state", "effect", "proof"])
def test_bootstrap_retirement_custody_cannot_use_unverified_projection(monkeypatch, damage):
    c, r = setup_case(), retirement_case(monkeypatch)
    c.row["wait_reason"] = "oci_finalize"
    preparation = Mock(purpose="bootstrap-key")
    step = {"state": "verified", "effect_knowledge": "known"}
    preparation._step.return_value = step
    preparation._evidence.return_value = r.prepared
    c.kernel.bootstrap_preparation = preparation
    if damage == "missing":
        c.kernel.bootstrap_preparation = None
    elif damage == "purpose":
        preparation.purpose = "automation-key"
    elif damage == "step":
        preparation._step.return_value = None
    elif damage == "state":
        step["state"] = "running"
    elif damage == "effect":
        step["effect_knowledge"] = "unknown"
    elif damage == "proof":
        preparation._evidence.return_value = SimpleNamespace(safe_code="OCI_BOOTSTRAP_DISPATCHED")
    if damage is None:
        assert c.kernel.bootstrap_reference(c.connection, c.identifier) == r.prepared.reference
    else:
        with pytest.raises(ChildSetupBlocked, match="CUSTODY_REQUIRED"):
            c.kernel.bootstrap_reference(c.connection, c.identifier)


# A corrected pre-egress refusal can retry only through a new queued finalization claim;
# every prior refusal stays immutable, and late callbacks cannot settle the replacement attempt.
@pytest.mark.parametrize("blocked", [None, "hold", "unknown", "authority", "plan"])
def test_not_sent_retirement_reclaims_only_with_current_finalization(monkeypatch, blocked):
    c, r = setup_case(), retirement_case(monkeypatch, "bootstrap_user")
    c.row.update(wait_reason="oci_finalize", state="queued", effect_knowledge="known")
    plan = ChildSetupPlan(
        step_key="oci:retire:bootstrap_user",
        scope=r.scope,
        input_hash=canonical_hash(r.inputs.model_dump(mode="json")),
        inputs=r.inputs,
    )
    original, _ = c.kernel.claim(c.identifier, plan)
    refused = c.kernel.failed(original, not_sent=True)
    prior_events = {k: canonical_hash(v["data"]) for k, v in c.events.items()}
    c.row.update(state="queued", effect_knowledge="none")
    if blocked == "hold":
        c.row["state"] = "needs_attention"
    elif blocked == "unknown":
        c.steps[plan.step_key]["last_outcome"] = original.model_dump(mode="json")
        event = c.steps[plan.step_key]["evidence_event_id"]
        c.events[event]["data"] = original.model_dump(mode="json")
        c.events[event]["data_hash"] = canonical_hash(c.events[event]["data"])
    elif blocked == "authority":
        c.guard.side_effect = ValueError("AUTHORITY_REVOKED")
    elif blocked == "plan":
        plan = plan.model_copy(update={"prerequisites": ("different",)})
    if blocked in {"authority", "plan"}:
        with pytest.raises((ValueError, ChildSetupBlocked)):
            c.kernel.claim(c.identifier, plan)
    else:
        proof, fresh = c.kernel.claim(c.identifier, plan)
        assert fresh is (blocked is None)
        if fresh:
            assert proof.attempt_id != refused.attempt_id and proof.plan == original.plan
            assert c.steps[plan.step_key]["attempt_number"] == 2
            with pytest.raises(ChildSetupBlocked):
                c.kernel.failed(original, not_sent=True)
            assert all(canonical_hash(c.events[k]["data"]) == v for k, v in prior_events.items())
    c.mutate.assert_not_called()


# A slow target inspection can exhaust the proof after claim. Exercise the actual step
# journal and provider error masking, counting only requests past the final send gate.
@pytest.mark.parametrize("mode", ["expiry", "read", "twice", "revoked", "unknown", "unrelated"])
def test_retirement_renews_only_unsent_expiry(monkeypatch, mode):
    from otm.tenancies.setup_oci import RetirementReadinessExpired

    c, r = setup_case(), retirement_case(monkeypatch)
    c.row.update(wait_reason="oci_finalize", state="queued")
    c.kernel.bootstrap_reference = Mock(return_value=r.prepared.reference)
    sends, inspections, renewals = [], [], []
    writer = Mock()
    original_gate = c.kernel.before_send

    # Expire only the bootstrap user gate, after a verified key retirement.
    def gate(expected):
        original_gate(expected)
        if expected.plan.inputs.logical_key == "bootstrap_user" and (
            not renewals or mode == "twice"
        ):
            if mode == "unrelated":
                raise ValueError("changed target")
            if mode != "unknown" or "bootstrap_user" in sends:
                raise RetirementReadinessExpired("expired")

    # Match the adapter's sanitized refusal and an ambiguous failure after egress.
    def retire(frozen, *, consent, before_send, capture_receipt):
        inspections.append(frozen.logical_key)
        try:
            if mode == "read":
                before_send.check_read()
            before_send()
            sends.append(frozen.logical_key)
            if mode == "unknown" and frozen.logical_key == "bootstrap_user":
                before_send()
        except Exception:
            raise RuntimeError("sanitized") from None
        capture_receipt(
            ChildRetirementReceipt(
                logical_key=frozen.logical_key,
                scope=r.scope,
                resource_id=r.retirement.target(frozen),
                deletion_at=frozen.deletion_at,
            )
        )

    # A new proof must observe the closed attempt and cannot ignore revocation.
    def renew(identifier):
        assert not c.in_transaction and identifier == c.identifier
        assert c.row["state"] == "queued" and c.row["effect_knowledge"] == "none"
        step = c.steps["oci:retire:bootstrap_user"]
        assert step["last_outcome"]["safe_code"] == "OCI_SETUP_NOT_SENT"
        renewals.append(identifier)
        if mode == "revoked":
            raise ValueError("revoked")

    c.kernel.before_send = gate
    writer.retire.side_effect = retire
    writer.absent.side_effect = lambda receipt, frozen: receipt
    monkeypatch.setattr(
        "otm.tenancies.retirement_oci.ChildRetirementWriter", Mock(return_value=writer)
    )
    args = (c.kernel, c.identifier, r.writer, r.proof, r.protected, r.vault, {"policy": Mock()})
    options = dict(verify_management=lambda: True, renew_readiness=renew)
    if mode in {"twice", "revoked"}:
        with pytest.raises(RetirementReadinessExpired if mode == "twice" else ValueError):
            retire_child_access(*args, **options)
        assert sends == ["bootstrap_key"]
    elif mode in {"unknown", "unrelated"}:
        assert retire_child_access(*args, **options) is None
        assert len(sends) == (2 if mode == "unknown" else 1)
        assert c.row["state"] == "needs_attention"
    else:
        assert retire_child_access(*args, **options)
        assert retire_child_access(*args, **options)
        assert sends == list(RETIREMENT_KEYS)
    assert len(renewals) == int(mode not in {"unknown", "unrelated"})
    assert inspections.count("bootstrap_user") == (2 if mode in {"expiry", "read", "twice"} else 1)
