"""Recovery replacement verifies complete custody and preserves unrelated accounts and rules."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4, uuid5

import oci
import pytest
from test_onboarding_console_oci import console_case
from test_onboarding_password_oci import password_case

from otm.providers import recovery_replacement_oci as replacement_module
from otm.providers.onboarding_access_oci import ChildAccessReceipt
from otm.providers.onboarding_password_oci import (
    ChildRecoveryPasswordInstalled,
    ChildRecoveryPasswordProof,
)
from otm.providers.recovery_replacement_oci import (
    OciRecoveryReplacement,
    RecoveryReplacementPlan,
    RecoveryReplacementResult,
)
from otm.providers.recovery_user_cutover_oci import RecoveryUserCutover
from otm.tenancies.recovery_replacement_steps import (
    RecoveryReplacementSteps,
    ReplacementReceiptRequired,
)


# Produce synthetic registration and exact replacement receipts with distinct account IDs.
def replacement_case(*, ownerless=None):
    c = console_case(ownerless=ownerless)
    p = password_case()
    owner = c.binding.model_copy(update={"purpose": "owner", "scim_id": "d" * 32})
    group = ChildAccessReceipt(
        kind="group",
        subject=owner,
        targets=c.targets,
        provider_id="ocid1.groupmembership.oc1..test",
    )
    role = ChildAccessReceipt(kind="role", subject=owner, targets=c.targets, provider_id="e" * 32)
    automation = c.binding.model_copy(update={"purpose": "automation", "scim_id": "a" * 32})
    c.provider = OciRecoveryReplacement(
        c.writer,
        p.vault,
        c.console.desired,
        "development",
        automation,
        (owner, group, role),
        p.clock,
        Mock(),
    )
    c.complete()
    snapshot = c.console.policy()
    initial = c.console.apply(snapshot, c.receipts, before_write=Mock(), capture_receipt=Mock())
    old_rules = tuple(rule.value for rule in initial.rules[:2])
    request = c.request.model_copy(update={"operation_id": uuid4()})
    c.plan = RecoveryReplacementPlan(
        registration_id=c.request.operation_id,
        request=request,
        previous=p.inputs.credential,
        cutover=RecoveryUserCutover(subject=c.binding, revision="original-revision"),
        policy=c.console.policy(retiring_rules=old_rules),
        retiring_rules=old_rules,
        desired_hash=c.console.desired.fingerprint,
    )
    c.subject = c.binding.model_copy(
        update={
            "scim_id": "f" * 32,
            "user_ocid": "ocid1.user.oc1..replacement",
            "external_id": request.marker,
        }
    )
    writer = c.provider.console_writer(c.subject, request.operation_id, reading=True)
    c.console_result, c.new_console = (
        initial.model_copy(update={"rules": initial.rules}),
        tuple(c.receipts.values()),
    )
    assert writer.resource_prefix.endswith(request.operation_id.hex[:16] + "-")
    c.reference = p.inputs.credential.model_copy(update={"version_number": 2})
    c.password = p.password
    c.auth = ChildRecoveryPasswordProof(
        reference=c.reference,
        subject=c.subject,
        material_digest=p.inputs.material_digest,
        checked_at=p.clock(),
        password_set_at=p.clock(),
    )
    c.installed = ChildRecoveryPasswordInstalled(
        reference=c.reference,
        subject=c.subject,
        material_digest=p.inputs.material_digest,
        previous_version="revision-1",
        revision="revision-2",
        checked_at=p.clock(),
        previous_password_set_at=p.clock() - timedelta(seconds=1),
        password_set_at=p.clock(),
    )
    c.group, c.role = (result.model_copy(update={"subject": c.subject}) for result in (group, role))
    return c


# The real Console adapter rebuilds scoped objects and uses one guarded policy PATCH.
def test_replacement_rebuilds_console_with_unique_scoped_reads():
    c = replacement_case(ownerless=True)
    start = len(c.calls)
    guards = c.provider.guard
    c.identity.get_domain.reset_mock()

    # Execute the real provider adapters while retaining only their typed receipts in memory.
    def step(name, mutate, verify, **kwargs):
        accepted = []
        mutate(lambda: True, accepted.append)
        assert len(accepted) == 1
        return verify(accepted[0])

    applied, objects = c.provider.rebuild_console(c.plan, c.subject, step)
    assert applied.revision == "version-3"
    assert not set(c.plan.retiring_rules).intersection(rule.value for rule in applied.rules)
    assert len(objects) == 9
    calls = c.calls[start:]
    assert [endpoint for endpoint, method, _ in calls if method == "PATCH"] == [
        "Groups",
        "Policies",
    ]
    assert sum(method == "POST" for _, method, _ in calls) == 8
    assert guards.call_count >= sum(method == "GET" for _, method, _ in calls)
    c.identity.get_domain.assert_not_called()


# Delayed OCI visibility repeats only the just-written resource read, never another mutation.
def test_replacement_console_retries_exact_pending_reads(monkeypatch):
    c = replacement_case(ownerless=True)
    sleep = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", sleep)
    send = c.client.base_client.call_api.side_effect
    delayed = {}
    posts = []
    patches = []

    # Capture the old exact revision once, then allow each affected provider GET to catch up.
    def call(path, method, **kwargs):
        parts = path.split("/")
        if method == "GET" and path in delayed:
            before = delayed.pop(path)
            if before is None:
                raise oci.exceptions.ServiceError(404, "Synthetic", {}, "pending")
            return before
        if method == "PATCH":
            patches.append(path)
            previous = deepcopy(c.objects[tuple(parts[3:])])
            delayed[path] = NS(data=previous, headers={"etag": previous["meta"]["version"]})
        result = send(path, method, **kwargs)
        if method == "POST":
            posts.append(path)
            if path.endswith("NetworkPerimeters"):
                delayed[path + "/" + result.data["id"]] = None
        return result

    c.client.base_client.call_api.side_effect = call

    # Deliver provider acknowledgements once with independent simulated readback.
    def step(name, mutate, verify, **kwargs):
        captured = []
        mutate(lambda: True, captured.append)
        return verify(captured[0])

    applied, _ = c.provider.rebuild_console(c.plan, c.subject, step)
    assert len(posts) == 8 and len(patches) == 2 and sleep.call_count == 3
    assert applied.revision == "version-3"
    assert not delayed


# A foreign rule receipt, account or registration cannot authorize the old cutover.
@pytest.mark.parametrize("fault", [None, "rule", "subject", "unverified"])
def test_replacement_preflight_uses_only_qualified_previous_rules(monkeypatch, fault):
    c = replacement_case()
    p, plan = c.provider, c.plan
    monkeypatch.setattr(
        replacement_module, "prove_recovery_cutover", Mock(return_value=plan.cutover)
    )
    namespace = Mock()
    monkeypatch.setattr(replacement_module, "check_console_names", namespace)
    evidence = NS(
        safe_code="unverified" if fault == "unverified" else "OCI_SETUP_VERIFIED",
        receipt=c.console_result.model_copy(update={"rules": c.console_result.rules[1:]})
        if fault == "rule"
        else c.console_result,
        plan=NS(
            inputs=NS(prior=c.new_console, recovery=c.subject if fault == "subject" else c.binding)
        ),
    )
    if fault:
        with pytest.raises(ValueError, match="CONSOLE_CHANGED"):
            p.prepare(plan.registration_id, plan.request, c.binding, plan.previous, evidence)
    else:
        prepared = p.prepare(plan.registration_id, plan.request, c.binding, plan.previous, evidence)
        assert prepared.policy == plan.policy
        assert prepared.retiring_rules == plan.retiring_rules
        assert prepared.owned_perimeter == c.receipts["perimeter"]
        assert prepared.stable_perimeter and prepared.canonical_console
        namespace.assert_called_once()


# Expiry during the database fence must still prevent the exact old DELETE from reaching OCI.
@pytest.mark.parametrize("fault", ["before_fence", "after_fence", "revision", "policy"])
def test_recovery_retirement_rejects_changed_or_expired_authority(monkeypatch, fault):
    c = replacement_case()
    p, plan = c.provider, c.plan
    checked = p.clock()
    expired = checked + timedelta(seconds=30)
    p.clock = Mock(side_effect=[checked, expired if fault == "before_fence" else checked, expired])
    revision = (
        plan.cutover.model_copy(update={"revision": "changed"})
        if fault == "revision"
        else plan.cutover
    )
    monkeypatch.setattr(replacement_module, "prove_recovery_cutover", Mock(return_value=revision))
    if fault == "policy":
        c.objects["Policies", "OciConsolePolicy"]["meta"]["version"] = "changed"
    egress = Mock()

    # The test transport can send only once the original proof and real callback both pass.
    def retire(users, cutover, guard, before_send, capture):
        assert before_send()
        egress()

    # This phase deliberately does not reconcile a pre-send authority failure.
    def step(name, mutate, verify, **kwargs):
        return mutate(fence, Mock())

    monkeypatch.setattr(replacement_module, "retire_recovery_user", retire)
    fence = Mock(return_value=True)
    with pytest.raises(ValueError, match="EXPIRED|CHANGED"):
        p.retire(plan, step)
    assert fence.call_count == int(fault == "after_fence")
    egress.assert_not_called()


# A different Vault CURRENT must stop before creating or retiring any account.
def test_replacement_rejects_unexpected_current():
    c = replacement_case()
    c.provider.vault.current_material.side_effect = ValueError(
        "OCI_RECOVERY_REPLACEMENT_CURRENT_UNVERIFIED"
    )
    step = Mock()
    with pytest.raises(ValueError, match="CURRENT_UNVERIFIED"):
        c.provider.run(c.plan, step)
    step.assert_not_called()
    c.provider.vault.reference.assert_not_called()


# A receipt from the old account or an unrelated grant cannot advance the replacement.
def test_replacement_rejects_reused_account_and_unrelated_grant():
    c = replacement_case()
    with pytest.raises(ValueError, match="REUSED_SUBJECT"):
        c.provider.create(c.plan, Mock(return_value=c.binding))

    # Replay a readback path with an accepted receipt scoped to the retiring account.
    def readback(name, mutate, verify):
        return verify(c.group.model_copy(update={"subject": c.binding}))

    with pytest.raises(ValueError, match="GRANT_CHANGED"):
        c.provider.grant(c.plan, c.subject, "group", readback)


# Repair verifies installation and the unchanged Vault pointer without probing authentication.
@pytest.mark.parametrize(
    "case", ["present", "absent", "install_failed", "replay", "changed_password"]
)
def test_replacement_provider_orders_all_steps(case, monkeypatch):
    c = replacement_case(ownerless=True)
    p = c.provider
    plan = c.plan
    if case == "absent":
        plan = plan.model_copy(
            update={"cutover": plan.cutover.model_copy(update={"revision": None})}
        )
    monkeypatch.setattr(
        replacement_module, "prove_recovery_cutover", Mock(return_value=plan.cutover)
    )
    gone = Mock()
    monkeypatch.setattr(replacement_module, "verify_recovery_user_retired", gone)

    # A synthetic provider retains the exact old SCIM ID and requires a committed send fence.
    def retire(users, cutover, guard, fence, capture):
        assert cutover == plan.cutover and fence()
        capture(cutover.subject.scim_id)

    monkeypatch.setattr(replacement_module, "retire_recovery_user", Mock(side_effect=retire))

    p.vault.reference.return_value = plan.previous
    c.installed = c.installed.model_copy(update={"reference": plan.previous})
    p.vault.current_material.return_value = c.password
    p.users.inspect = Mock(return_value=c.subject)

    # Only the later installation gets CURRENT, using the same split as onboarding.
    def create(request, *, password, before_send, capture_receipt, attempt_key, **kwargs):
        assert request == plan.request and password is None and before_send()
        assert attempt_key == uuid5(plan.request.operation_id, "recovery-create-without-password")
        capture_receipt(c.subject)

    p.users.create = Mock(side_effect=create)
    access = Mock()
    monkeypatch.setattr(replacement_module, "ChildAccessWriter", Mock(return_value=access))

    # Only the replacement subject can get either direct administrator assignment.
    def grant(kind, subject, identifier, targets, *, before_send, capture_receipt):
        assert subject == c.subject and targets == p.targets and before_send()
        capture_receipt(c.group if kind == "group" else c.role)

    access.grant_verified_administrator.side_effect = grant

    # The synthetic install records the supplied CURRENT material once.
    def install(*args, before_send, capture_receipt, candidate, **kwargs):
        assert before_send() and candidate == c.password
        capture_receipt(c.installed)

    install_call = Mock(side_effect=install)
    monkeypatch.setattr(replacement_module, "install_recovery_password", install_call)
    monkeypatch.setattr(
        replacement_module,
        "read_installed_recovery_password",
        Mock(side_effect=ValueError("synthetic install verification failure"))
        if case == "install_failed"
        else Mock(return_value=c.installed),
    )
    read_state = Mock(
        return_value=(
            c.installed.previous_password_set_at
            if case == "changed_password"
            else c.installed.password_set_at
        )
    )
    monkeypatch.setattr(replacement_module, "_read_password_state", read_state)
    order = []

    # A replay loads the retained installation without resending its write.
    def step(name, mutate, verify, **kwargs):
        receipts = []
        order.append(name)
        if name == "install" and case in {"replay", "changed_password"}:
            return c.installed
        mutate(lambda: True, receipts.append)
        assert len(receipts) == 1
        return verify(receipts[0])

    if case in {"install_failed", "changed_password"}:
        with pytest.raises(ValueError, match="install verification failure|INSTALLATION_CHANGED"):
            p.run(plan, step)
    else:
        result = p.run(plan, step)
        assert result.subject == c.subject and result.current == plan.previous
        assert result.authentication is None
        assert order.index("grant_group") < order.index("install") < order.index("console_policy")
        assert order[-1] == "console_policy"
    p.vault.stage_version.assert_not_called()
    p.vault.promote.assert_not_called()
    p.vault.current_material.assert_called_once_with(plan.previous, read_guard=p.guard)
    assert p.vault.reference.call_count == (
        0 if case in {"install_failed", "changed_password"} else 1
    )
    assert ("retire" in order) is (case != "absent")
    assert not {"stage", "promote", "authenticate"}.intersection(order)
    assert read_state.call_count == int(case in {"replay", "changed_password"})
    assert install_call.call_count == int(case not in {"replay", "changed_password"})
    gone.assert_called_once()


# A different credential UUID or incomplete child proof cannot authorize promoting the candidate.
@pytest.mark.parametrize("damage", [None, "grant", "digest", "scope", "secret"])
def test_complete_recovery_replacement_proof_requires_exact_components(damage):
    c = replacement_case()
    if damage == "secret":
        changed = c.plan.previous.binding.model_copy(
            update={"credential_id": uuid5(c.plan.request.operation_id, "recovery-credential")}
        )
        with pytest.raises(ValueError, match="SCOPE_CHANGED"):
            RecoveryReplacementPlan.model_validate(
                c.plan.model_copy(
                    update={"previous": c.plan.previous.model_copy(update={"binding": changed})}
                )
            )
        return
    args = dict(
        subject=c.subject,
        group=c.group,
        role=c.role,
        console=c.console_result,
        console_objects=c.new_console,
        installation=c.installed,
        authentication=c.auth,
        current=c.reference,
    )
    if damage == "grant":
        args["group"] = c.group.model_copy(update={"subject": c.binding})
    if damage == "digest":
        args["authentication"] = c.auth.model_copy(update={"material_digest": "f" * 64})
    if damage == "scope":
        args["console"] = c.console_result.model_copy(
            update={
                "scope": c.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..unexpected"})
            }
        )
    if damage:
        with pytest.raises(ValueError, match="RESULTS_CHANGED"):
            RecoveryReplacementResult(**args)
    else:
        assert RecoveryReplacementResult(**args).current == c.reference


# A lost ACK permits only the phase's scoped readback. A verified phase is never repeated.
@pytest.mark.parametrize("reconciliation", [True, False])
def test_replacement_step_never_resends_a_fenced_attempt(reconciliation):
    c = replacement_case()
    identifier = c.plan.request.operation_id
    service = RecoveryReplacementSteps(None, "test", identifier, None, None)
    attempt = uuid4()
    service._claim = Mock(
        side_effect=[
            (attempt, "none", "running", None),
            (attempt, "unknown", "running", None),
            (attempt, "unknown", "running", None),
            (attempt, "verified", "verified", c.reference),
        ]
    )
    service._publish = Mock(return_value=c.reference)
    service._send = Mock(return_value=True)
    provider = Mock()
    verify = Mock(return_value=c.reference)

    # Model a dropped response after one actual OCI call and before the receipt is recorded.
    def mutate(fence, capture):
        assert fence()
        provider()
        raise ConnectionError("synthetic dropped acknowledgement")

    if reconciliation:
        assert service.run("stage", mutate, verify, reconcile=True) == c.reference
        assert service.run("stage", mutate, verify, reconcile=True) == c.reference
        verify.assert_called_once_with(None)
    else:
        with pytest.raises(ConnectionError):
            service.run("stage", mutate, verify)
        with pytest.raises(ReplacementReceiptRequired):
            service.run("stage", mutate, verify)
        verify.assert_not_called()
    provider.assert_called_once()


# A throttled successor first checks both the username and original marker in the exact domain.
@pytest.mark.parametrize("occupied", [True, False])
def test_recovery_create_after_throttle_checks_the_exact_name_and_marker(monkeypatch, occupied):
    c = replacement_case(ownerless=True)
    c.provider.users.create = Mock()
    inventory = Mock(
        side_effect=ValueError("OCI_RECOVERY_NAME_NOT_AVAILABLE") if occupied else None
    )
    monkeypatch.setattr(replacement_module, "require_recovery_name_available", inventory)
    fence = Mock(return_value=True)

    # Run only the exact create phase before asking OCI to provide an independently read receipt.
    def step(name, mutate, verify):
        return mutate(fence, Mock())

    if occupied:
        with pytest.raises(ValueError, match="OCI_RECOVERY_NAME_NOT_AVAILABLE"):
            c.provider.create(c.plan, step, throttled=True)
        c.provider.users.create.assert_not_called()
    else:
        c.provider.create(c.plan, step, throttled=True)
        c.provider.users.create.assert_called_once()
    inventory.assert_called_once_with(
        c.provider.users, c.provider.guard, request_marker=c.plan.request.marker
    )
