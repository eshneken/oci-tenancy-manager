"""Concrete OCI setup retains bootstrap through users, recovery and the full baseline."""

from types import SimpleNamespace as NS
from unittest.mock import ANY, Mock

import pytest
from test_setup_oci_policy import approval_case

from otm.tenancies.setup_runner_oci import establish_child_setup

MODULE = "otm.tenancies.setup_runner_oci."
ORDER = [
    "user:automation",
    "access:automation:group",
    "access:automation:role",
    "prepare:automation-key",
    "access:automation:key",
    "prepare:recovery-password",
    "user:recovery",
    "access:recovery:group",
    "access:recovery:role",
    "install-password",
    "console",
    "read-installation",
    "user:owner",
    "access:owner:group",
    "access:owner:role",
    "baseline",
    "fresh-password",
]


# Replace only the already separately tested phase entrypoints; retain actual frozen contracts.
def runner_case(monkeypatch, failure=None, *, permanent=False):
    c = approval_case(monkeypatch)
    c.row.update(state="queued", wait_reason="oci_setup")
    c.intent = c.intent.model_copy(update={"recovery_console_fingerprint": "a" * 64})
    c.authority = Mock(engine=c.engine, workspace=c.intent.workspace_id)
    c.authority._locked.return_value = c.row
    c.authority._intent.return_value = c.intent
    c.steps = Mock(authority=c.authority, engine=c.engine, workspace=c.intent.workspace_id)
    c.steps._step.return_value = (
        dict(state="verified", effect_knowledge="known") if permanent else None
    )
    c.steps.recovery_policy.return_value = NS(fingerprint="a" * 64)
    c.steps.observe_read.side_effect = lambda identifier, check: check()
    c.calls = []
    c.authenticate = Mock(side_effect=AssertionError("PASSWORD_AUTHENTICATION_NOT_REQUIRED"))
    monkeypatch.setattr(
        "otm.tenancies.identity_setup_oci.authenticate_recovery_password", c.authenticate
    )
    c.bootstrap_users, c.users, c.vault, c.oracle_mail, c.discovery, c.factory = (
        Mock() for _ in range(6)
    )
    c.subjects = {purpose: NS(purpose=purpose) for purpose in ("automation", "recovery", "owner")}
    c.key_prepared = NS(
        safe_code="OCI_BOOTSTRAP_VERIFIED",
        preparation=NS(public_key=NS(public_pem=c.proof.public_key)),
    )
    c.password.safe_code = "OCI_BOOTSTRAP_VERIFIED"
    c.password_proof = Mock()
    monkeypatch.setattr(MODULE + "approved_context", Mock(return_value=(c.approval, c.proof)))
    c.bootstrap_probe = Mock(return_value=(c.proof, c.bootstrap_users))
    monkeypatch.setattr(MODULE + "inspect_child_bootstrap", c.bootstrap_probe)

    # The ordered trace proves that no phase beyond a failed prerequisite is entered.
    def phase(key, value):
        c.calls.append(key)
        return None if key == failure else value

    # Parent Vault preparation remains separate from child API-key authority.
    def prepare(authority, vault, *, purpose="bootstrap-key"):
        value = c.password if purpose == "recovery-password" else c.key_prepared
        return Mock(
            _evidence=Mock(return_value=value),
            run=Mock(side_effect=lambda identifier: phase("prepare:" + purpose, value)),
        )

    monkeypatch.setattr(MODULE + "OciBootstrapPreparation", Mock(side_effect=prepare))

    # Every setup account uses the independently authenticated bootstrap writer.
    def user(steps, identifier, intent, users, purpose, **kwargs):
        assert users is c.bootstrap_users
        return phase("user:" + purpose, c.subjects[purpose])

    monkeypatch.setattr(MODULE + "establish_child_user", user)

    # Each role or group has a separate helper and cannot borrow another account's identity.
    def access(steps, identifier, users, frozen, subject, targets, kind, **kwargs):
        assert users is c.bootstrap_users
        assert (
            targets == c.proof.administrator_targets and frozen.request.purpose == subject.purpose
        )
        return phase("access:" + subject.purpose + ":" + kind, Mock())

    monkeypatch.setattr(MODULE + "grant_child_access", access)
    c.signer = Mock(side_effect=AssertionError("PERMANENT_SIGNER_BEFORE_FINALIZATION"))
    monkeypatch.setattr("otm.tenancies.signer_oci.OciAutomationSigner", c.signer)
    monkeypatch.setattr(
        MODULE + "apply_child_console",
        Mock(side_effect=lambda *args, **kwargs: phase("console", Mock())),
    )
    monkeypatch.setattr(
        MODULE + "install_recovery_credential",
        Mock(side_effect=lambda *args: phase("install-password", c.password_proof)),
    )
    monkeypatch.setattr(
        MODULE + "apply_child_baseline",
        Mock(side_effect=lambda *args: phase("baseline", {"policy": Mock()})),
    )

    # Installation metadata is checked before owner creation and again after the baseline.
    def read_installation(*args):
        key = "read-installation" if "read-installation" not in c.calls else "fresh-password"
        return phase(key, c.password_proof)

    c.fresh = Mock(side_effect=read_installation)
    monkeypatch.setattr(MODULE + "read_accepted_recovery_installation", c.fresh)
    return c


# Fresh and already-keyed setup both retain bootstrap and recheck recovery last.
@pytest.mark.parametrize("permanent", [False, True])
def test_setup_runner_retains_bootstrap_even_when_automation_key_is_already_verified(
    monkeypatch, permanent
):
    c = runner_case(monkeypatch, permanent=permanent)
    value = establish_child_setup(
        c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory
    )
    assert value[0] is c.bootstrap_users and value[1] is c.subjects["recovery"]
    assert value[2] is c.subjects["owner"] and value[3] is c.password_proof
    assert c.calls == ORDER
    c.bootstrap_probe.assert_called_once()
    c.signer.assert_not_called()
    assert c.fresh.call_count == 2
    c.authenticate.assert_not_called()


# Every downstream provider boundary receives bootstrap, including baseline factory construction.
def test_all_setup_boundaries_retain_bootstrap_and_never_construct_automation(monkeypatch):
    c = runner_case(monkeypatch, permanent=True)
    from otm.tenancies import setup_runner_oci as runner

    console = runner.apply_child_console
    password = runner.install_recovery_credential
    baseline = runner.apply_child_baseline
    assert (
        establish_child_setup(
            c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory
        )
        is not None
    )
    assert console.call_args.args[2] is c.bootstrap_users
    assert password.call_args.args[2] is c.bootstrap_users
    assert all(call.args[0] is c.bootstrap_users for call in c.fresh.call_args_list)
    factory = baseline.call_args.args[-1]
    factory("verified-child-scope", c.intent.baseline)
    c.factory.assert_called_once_with(c.bootstrap_users, "verified-child-scope", c.intent.baseline)
    c.signer.assert_not_called()


# Finalization or a cancelled setup cannot reacquire bootstrap credentials through the runner.
@pytest.mark.parametrize(
    "phase,state",
    [("oci_finalize", "queued"), ("oci_pilot", "waiting"), ("oci_setup", "cancelled")],
)
def test_bootstrap_is_unavailable_outside_active_setup(monkeypatch, phase, state):
    c = runner_case(monkeypatch, permanent=True)
    c.row.update(wait_reason=phase, state=state)
    with pytest.raises(ValueError, match="BOOTSTRAP_SETUP_PHASE_REQUIRED"):
        establish_child_setup(
            c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory
        )
    c.bootstrap_probe.assert_not_called()
    c.signer.assert_not_called()
    assert not c.calls


# Any unavailable effect halts the graph before owner/baseline effects or readiness can escape.
@pytest.mark.parametrize(
    "failure",
    [key for key in ORDER if key not in {"permanent", "fresh-password", "read-installation"}],
)
def test_setup_runner_stops_at_first_unverified_effect(monkeypatch, failure):
    c = runner_case(monkeypatch, failure)
    assert (
        establish_child_setup(
            c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory
        )
        is None
    )
    assert c.calls == ORDER[: ORDER.index(failure) + 1]
    assert c.fresh.call_count == (
        1 if ORDER.index(failure) > ORDER.index("read-installation") else 0
    )


# Installation acknowledgement cannot authorize owner creation after metadata no longer matches.
def test_setup_runner_stops_before_owner_when_installation_readback_changes(monkeypatch):
    c = runner_case(monkeypatch)
    c.fresh.side_effect = ValueError("OCI_RECOVERY_INSTALL_UNVERIFIED")
    with pytest.raises(ValueError, match="OCI_RECOVERY_INSTALL_UNVERIFIED"):
        establish_child_setup(
            c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory
        )
    assert "user:owner" not in c.calls and "baseline" not in c.calls
    c.authenticate.assert_not_called()


# A changed immutable handoff blocks even bootstrap inspection and all subsequent writes.
def test_setup_runner_rejects_changed_approved_handoff(monkeypatch):
    c = runner_case(monkeypatch)
    wrong = c.proof.model_copy(update={"home_region": "us-phoenix-1"})
    with pytest.raises(ValueError, match="OCI_SETUP_HANDOFF_CHANGED"):
        establish_child_setup(
            c.steps, c.identifier, wrong, c.vault, c.oracle_mail, c.discovery, c.factory
        )
    c.bootstrap_probe.assert_not_called()
    assert not c.calls


# Cancelling during bootstrap propagation backoff prevents another signer/Vault probe or user write.
@pytest.mark.parametrize("change", ["revision", "phase", "intent", "state"])
def test_bootstrap_retry_rechecks_context_before_reusing_credentials(monkeypatch, change):
    c = runner_case(monkeypatch)
    c.bootstrap_probe.side_effect = TimeoutError()

    # A concurrent operator command supersedes the approved operation before its next read.
    def cancel(seconds):
        if change == "revision":
            c.row["revision"] += 1
        elif change == "phase":
            c.row["wait_reason"] = "oci_finalize"
        elif change == "intent":
            from uuid import uuid4

            c.row["current_intent_event_id"] = uuid4()
        else:
            c.row["state"] = "cancelled"

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", cancel)
    with pytest.raises(ValueError, match="OCI_SETUP_HANDOFF_CHANGED"):
        establish_child_setup(
            c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory
        )
    c.bootstrap_probe.assert_called_once()
    assert c.calls == []


# Re-prove the approved human inventory before any setup effect and never create its owner.
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("kind", ["individual", "shared"])
@pytest.mark.parametrize("resumed", [None, "verified", "receipted", "mismatched"])
def test_import_runner_preserves_human_accounts_and_blocks_changed_inventory(
    monkeypatch, changed, kind, resumed
):
    from otm.operations.contracts import canonical_hash
    from otm.providers.creation_contracts import ImportedChildBinding

    c = runner_case(monkeypatch)
    child = ImportedChildBinding.model_validate(
        c.proof.child.model_dump(exclude={"work_request_id"})
    )
    c.proof = c.proof.model_copy(
        update={
            "child": child,
            "activation_user_ocid": None,
            "activation_scim_id": None,
        }
    )
    c.intent = c.intent.model_copy(
        update={
            "action": "import_tenancy",
            "oci_creation_request": None,
            "oci_import_child": child,
            "import_adoption_contract": "import-adoption-1",
            "tenancy_kind": kind,
        }
    )
    c.authority._intent.return_value = c.intent
    c.approval = c.approval.model_copy(update={"import_manifest": NS(inventory=("approved",))})
    monkeypatch.setattr(MODULE + "approved_context", Mock(return_value=(c.approval, c.proof)))
    monkeypatch.setattr(MODULE + "apply_child_baseline", Mock(return_value={"policy": Mock()}))
    c.bootstrap_probe.return_value = (c.proof, c.bootstrap_users)
    policy = Mock()
    if resumed:
        verified = resumed == "verified"
        policy_step = {
            "state": "verified" if verified or resumed == "mismatched" else "running",
            "effect_knowledge": "known" if verified else "unknown",
        }
        c.steps._step.side_effect = lambda connection, identifier, key: (
            policy_step if key == "oci:baseline:" + canonical_hash("policy") else None
        )
        c.steps.evidence.return_value = NS(
            safe_code="OCI_SETUP_VERIFIED" if verified else "OCI_SETUP_RECEIPTED",
            receipt=policy,
            plan=Mock(),
        )
        c.factory.return_value.marker.return_value = "exact-baseline-marker"

    # A resumed inspection proves the exact acknowledged policy and still rejects drift.
    def inventory(users, handoff, guard, *, protected, **observation):
        assert users is c.bootstrap_users and handoff == c.proof and protected == ()
        assert observation == (
            {"baseline_policy": (policy, "exact-baseline-marker"), "reviewed": ("approved",)}
            if resumed
            else {}
        )
        guard()
        return ("changed",) if changed else ("approved",)

    inspect = Mock(side_effect=inventory)
    monkeypatch.setattr("otm.providers.import_access_oci.observe_import_access", inspect)
    args = (c.steps, c.identifier, c.proof, c.vault, c.oracle_mail, c.discovery, c.factory)
    if resumed == "mismatched":
        with pytest.raises(ValueError, match="IMPORT_BASELINE_POLICY_UNVERIFIED"):
            establish_child_setup(*args)
        inspect.assert_not_called()
        assert not c.calls
        return
    if changed:
        with pytest.raises(ValueError, match="IMPORT_INVENTORY_CHANGED"):
            establish_child_setup(*args)
        assert not c.calls
    else:
        result = establish_child_setup(*args)
        assert result[2] is None
        assert "user:owner" not in c.calls and all("access:owner:" not in call for call in c.calls)
        from otm.tenancies import setup_runner_oci

        assert setup_runner_oci.apply_child_baseline.call_args.kwargs["owner_adopted"]
    if resumed:
        c.steps.authorize.assert_called_once_with(
            ANY,
            c.row,
            c.steps.evidence.return_value.plan,
            writing=False,
        )
