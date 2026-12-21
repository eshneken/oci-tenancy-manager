"""Per-resource setup receipts, transaction boundaries and no-resend reconciliation."""

from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import UUID

import pytest
from sqlalchemy.sql.dml import Insert, Update
from test_bootstrap_oci import bootstrap_case
from test_creation_dispatch import result
from test_onboarding_baseline_oci import baseline_case
from test_onboarding_identity_oci import identity_case

from otm.operations.contracts import canonical_hash
from otm.providers.creation_contracts import ChildCreationSubmission, CreatedChildBinding
from otm.tenancies.creation_contracts import OciCreationEvidence
from otm.tenancies.setup_oci import ChildSetupBlocked, OciChildSetupSteps
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan
from otm.tenancies.setup_oci_inputs import ChildBaselineInput, ChildUserInput


# Compiled SQL state doubles retain exact audit payloads without external calls or a saved database.
def setup_case():
    c = bootstrap_case()
    c.row.update(effect_knowledge="known", wait_reason="oci_setup")
    c.steps, c.writes = {}, []
    c.kernel = OciChildSetupSteps(c.authority)
    c.guard = Mock(return_value=c.intent)
    c.kernel.authorize = c.guard
    c.child = identity_case()
    c.receipt = c.child.writer._binding(c.child.user, c.child.request)
    c.plan = ChildSetupPlan(
        step_key="oci:user:automation",
        scope=c.child.scope,
        input_hash=canonical_hash(ChildUserInput(request=c.child.request).model_dump(mode="json")),
        inputs=ChildUserInput(request=c.child.request),
    )

    # Reflect real insert/update payloads and make provider doubles assert transactions are closed.
    def execute(statement):
        params = statement.compile().params
        if isinstance(statement, Insert):
            c.writes.append(params)
            c.steps[params["step_key"]] = dict(params)
            changed = Mock(rowcount=-1)
            if [d["name"] for d in statement.returning_column_descriptions] == [
                "current_attempt_id"
            ]:
                changed.scalar_one_or_none.return_value = params["current_attempt_id"]
            return changed
        if isinstance(statement, Update):
            if statement.table.name == "otm_operation":
                c.row.update(
                    {k: v for k, v in params.items() if k not in {"workspace_id_1", "id_1"}}
                )
            else:
                c.steps[params["step_key_1"]].update(
                    {
                        k: v
                        for k, v in params.items()
                        if k
                        not in {
                            "workspace_id_1",
                            "operation_id_1",
                            "intent_revision_1",
                            "step_key_1",
                        }
                    }
                )
            changed = Mock(rowcount=1)
            if [d["name"] for d in statement.returning_column_descriptions] == [
                "current_attempt_id"
            ]:
                changed.scalar_one_or_none.return_value = params["current_attempt_id"]
            return changed
        if statement.get_final_froms()[0].name == "audit_event":
            return result(c.events[params["id_1"]])
        return result(c.steps.get(params["step_key_1"]))

    c.connection.execute.side_effect = execute

    # A provider accepts one response and captures it before independent reads can fail.
    def mutate(inputs, *, before_send, capture_receipt):
        assert not c.in_transaction
        before_send()
        capture_receipt(c.receipt)
        return c.receipt

    c.mutate = Mock(side_effect=mutate)
    c.verify = Mock(side_effect=lambda receipt: receipt)
    return c


# Success retains one attempt across replay and never requires a second external mutation.
def test_setup_receipt_before_readback_and_idempotent_replay():
    c = setup_case()
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) == c.receipt
    assert c.row["state"] == "queued" and c.row["effect_knowledge"] == "known"
    c.verify.reset_mock()
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) == c.receipt
    c.mutate.assert_called_once()
    c.verify.assert_not_called()
    assert len(c.steps) == 1 and next(iter(c.steps.values()))["attempt_number"] == 1


# A committed ID survives a readback outage; restart resumes reads of that exact object only.
def test_setup_transient_readback_never_repeats_mutation():
    c = setup_case()
    c.verify.side_effect = TimeoutError()
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    assert c.row["effect_knowledge"] == "unknown"
    c.verify.side_effect = lambda receipt: receipt
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) == c.receipt
    c.mutate.assert_called_once()


# A response lost after egress remains unknown; definitive preflight failure is separately not sent.
@pytest.mark.parametrize("sent", [False, True])
def test_setup_lost_response_and_preflight_no_resend(sent):
    c = setup_case()

    # Model a request failure on either side of the final authority boundary without a response.
    def fail(inputs, *, before_send, capture_receipt):
        if sent:
            before_send()
        raise TimeoutError()

    c.mutate.side_effect = fail
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    step = c.steps[c.plan.step_key]
    assert step["effect_knowledge"] == ("unknown" if sent else "none")
    assert c.row["state"] == "needs_attention"
    assert step["last_outcome"]["safe_code"] == (
        "OCI_SETUP_UNCERTAIN" if sent else "OCI_SETUP_NOT_SENT"
    )
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    c.mutate.assert_called_once()
    c.verify.assert_not_called()


# Cancellation during egress retains the original response but cannot reopen local execution.
def test_setup_late_receipt_cannot_reopen_cancelled_operation():
    c = setup_case()
    original = c.mutate.side_effect

    # External response arrives after a newer operation state has already committed.
    def cancel(inputs, **kwargs):
        c.row.update(state="cancelled", revision=99)
        kwargs["capture_receipt"](c.receipt)

    c.mutate.side_effect = cancel
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    assert c.row["state"] == "cancelled" and c.row["revision"] == 99
    c.verify.assert_not_called()
    assert c.steps[c.plan.step_key]["last_outcome"]["safe_code"] == "OCI_SETUP_RECEIPTED"
    assert original is not None


# Baseline receipts preserve actual OCIDs and their immutable baseline while adopting verified
# ETags.
def test_baseline_setup_receipt_matches_pin_and_retains_readback_revision():
    from test_onboarding_baseline_oci import binding

    c, b = setup_case(), baseline_case()
    c.plan = ChildSetupPlan(
        step_key="oci:baseline:" + canonical_hash("policy"),
        scope=c.child.scope,
        input_hash=canonical_hash(
            ChildBaselineInput(
                scope=b.scope, baseline=b.writer.baseline, logical_key="policy"
            ).model_dump(mode="json")
        ),
        inputs=ChildBaselineInput(scope=b.scope, baseline=b.writer.baseline, logical_key="policy"),
        baseline_id=b.writer.baseline.id,
    )
    c.receipt = binding(b, "policy")
    c.verify.side_effect = lambda receipt: receipt.model_copy(update={"revision": "verified-etag"})
    assert (
        c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify).revision
        == "verified-etag"
    )
    c.mutate.assert_called_once()


# Tampered input/audit/attempt metadata blocks even a read-only reconciliation.
@pytest.mark.parametrize("damage", ["hash", "actor", "inputs", "attempt", "protocol", "plan"])
def test_setup_tampered_evidence_is_never_replayed(damage):
    c = setup_case()
    proof, _ = c.kernel.claim(c.identifier, c.plan)
    step = c.steps[c.plan.step_key]
    event = c.events[step["evidence_event_id"]]
    if damage == "hash":
        event["data_hash"] = "wrong"
    elif damage == "actor":
        event["actor_subject"] = "other"
    elif damage == "inputs":
        step["inputs"] = {}
    elif damage == "attempt":
        step["current_attempt_id"] = UUID(int=99)
    elif damage == "protocol":
        step["contract_version"] = "other"
    else:
        c.plan = c.plan.model_copy(update={"input_hash": "f" * 64})
    with pytest.raises((ChildSetupBlocked, ValueError)):
        c.kernel.claim(c.identifier, c.plan)
    c.mutate.assert_not_called()
    assert proof.safe_code == "OCI_SETUP_DISPATCHED"


# The final gate refuses revision changes and publishing cannot change an original resource
# identity.
def test_setup_stale_egress_and_changed_receipt_are_fenced():
    c = setup_case()
    proof, _ = c.kernel.claim(c.identifier, c.plan)
    c.row["revision"] = 99
    with pytest.raises(ChildSetupBlocked):
        c.kernel.before_send(proof)
    c.kernel.publish(proof, c.receipt)
    with pytest.raises(ChildSetupBlocked):
        c.kernel.publish(proof, c.receipt.model_copy(update={"scim_id": "f" * 32}))
    with pytest.raises(ChildSetupBlocked):
        c.kernel.publish(proof.model_copy(update={"operation_revision": 999}), c.receipt)


# Missing or incomplete child/prerequisite proof cannot authorize any child setup claim.
@pytest.mark.parametrize(
    "damage",
    [None, "missing", "parent", "child", "organization", "prerequisite", "unverified", "phase"],
)
def test_setup_authority_requires_exact_created_child_and_order(damage, monkeypatch):
    c = setup_case()
    child = CreatedChildBinding(
        request_key=c.identifier,
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        organization_id=c.intent.organization_id,
        work_request_id="synthetic-work",
        tenancy_ocid=c.child.scope.tenancy_ocid,
        observed_name=c.intent.name,
        requested_home_region=c.intent.home_region,
    )
    c.authority.step_evidence.return_value = OciCreationEvidence(
        safe_code="OCI_CREATE_VERIFIED",
        request_key=c.identifier,
        attempt_id=UUID(int=3),
        submission=ChildCreationSubmission(
            request_key=c.identifier, work_request_id="synthetic-work"
        ),
        child=child,
    )
    steps = [None if damage == "missing" else {}]
    plan = c.plan
    if damage == "phase":
        c.row["wait_reason"] = "oci_finalize"
    if damage == "parent":
        plan = plan.model_copy(
            update={
                "scope": plan.scope.model_copy(
                    update={"parent_tenancy_ocid": "ocid1.tenancy.oc1..other"}
                )
            }
        )
    if damage == "child":
        plan = plan.model_copy(
            update={
                "scope": plan.scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
            }
        )
    if damage == "organization":
        c.intent = c.intent.model_copy(update={"organization_id": "other"})
        c.authority._intent.return_value = c.intent
    if damage in {"prerequisite", "unverified"}:
        plan = plan.model_copy(update={"prerequisites": ("oci:user:recovery",)})
        steps.append(
            None
            if damage == "prerequisite"
            else {"state": "running", "effect_knowledge": "unknown"}
        )
    monkeypatch.setattr(
        "otm.tenancies.setup_oci.approved_context",
        lambda *args: (NS(recovery_policy_fingerprint=None), NS(child=child)),
    )
    monkeypatch.setattr("otm.tenancies.setup_oci.require_fixed_plan", Mock())
    c.kernel._step = Mock(side_effect=steps)
    if damage is None:
        assert OciChildSetupSteps.authorize(c.kernel, c.connection, c.row, plan) == c.intent
    else:
        with pytest.raises(ChildSetupBlocked):
            OciChildSetupSteps.authorize(c.kernel, c.connection, c.row, plan)


# Closed contracts reject cycles, missing baseline pins, foreign receipt kinds and unreceipted
# success.
def test_setup_contracts_are_closed():
    c = setup_case()
    for change in [
        {"prerequisites": (c.plan.step_key,)},
        {"step_key": "oci:unknown"},
        {"step_key": "oci:baseline:" + "f" * 64},
    ]:
        with pytest.raises(ValueError):
            ChildSetupPlan.model_validate({**c.plan.model_dump(), **change})
    proof, _ = c.kernel.claim(c.identifier, c.plan)
    for change in [
        {"safe_code": "OCI_SETUP_VERIFIED"},
        {"receipt": c.receipt},
        {
            "safe_code": "OCI_SETUP_RECEIPTED",
            "receipt": c.receipt.model_copy(update={"purpose": "owner"}),
        },
    ]:
        with pytest.raises(ValueError):
            ChildSetupEvidence.model_validate({**proof.model_dump(), **change})


# Pausing new writes must not prevent an authorized exact-receipt readback after accepted egress.
def test_paused_writes_allow_receipt_reconciliation_only():
    c = setup_case()
    c.verify.side_effect = TimeoutError()
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None

    # Fail if redelivery tries to obtain write authority rather than observing the original receipt.
    def paused(connection, row, plan, *, writing=True):
        if writing:
            raise ChildSetupBlocked("WRITES_PAUSED")
        return c.intent

    c.guard.side_effect = paused
    c.verify.side_effect = lambda value: value
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) == c.receipt
    c.mutate.assert_called_once()


# A verified event requires its original already-persisted receipt, never a direct dispatch
# promotion.
def test_verification_requires_durable_receipt_first():
    c = setup_case()
    proof, _ = c.kernel.claim(c.identifier, c.plan)
    with pytest.raises(ChildSetupBlocked, match="OCI_SETUP_RECEIPT_REQUIRED"):
        c.kernel.publish(proof, c.receipt, verified=True)
    assert c.steps[c.plan.step_key]["effect_knowledge"] == "unknown"


# Public automation bytes come only from a verified exact-purpose immutable Vault preparation event.
@pytest.mark.parametrize("damage", [None, "purpose", "hash", "attempt", "inputs", "scope"])
def test_automation_public_requires_authenticated_preparation(damage):
    from otm.tenancies.bootstrap_oci import OciBootstrapPreparation

    c = bootstrap_case()
    preparation = OciBootstrapPreparation(c.authority, c.writer, purpose="automation-key")
    preparation._authorize = Mock(return_value=c.intent)
    proof = preparation.run(c.identifier)
    kernel = OciChildSetupSteps(c.authority)
    if damage == "purpose":
        c.events[c.step["evidence_event_id"]]["data"]["preparation"]["binding"]["purpose"] = (
            "bootstrap-key"
        )
        event = c.events[c.step["evidence_event_id"]]
        event["data_hash"] = canonical_hash(event["data"])
    elif damage == "hash":
        c.events[c.step["evidence_event_id"]]["data_hash"] = "0" * 64
    elif damage == "attempt":
        c.step["current_attempt_id"] = UUID(int=999)
    elif damage == "inputs":
        c.step["inputs"] = {}
    elif damage == "scope":
        c.events[c.step["evidence_event_id"]]["data"]["preparation"]["binding"]["workspace_id"] = (
            "other"
        )
        event = c.events[c.step["evidence_event_id"]]
        event["data_hash"] = canonical_hash(event["data"])
    if damage:
        with pytest.raises((ChildSetupBlocked, ValueError)):
            kernel.automation_public(c.connection, c.identifier)
    else:
        assert (
            kernel.automation_public(c.connection, c.identifier)
            == proof.preparation.public_key.public_pem
        )
    c.writer.material.assert_not_called()


# Password/key preparation cannot precede its required verified permanent access receipt.
@pytest.mark.parametrize("state", ["absent", "running", "unknown", "unverified", "verified"])
def test_permanent_custody_requires_verified_predecessor(state):
    c = setup_case()
    c.kernel._step = Mock(
        return_value=None
        if state == "absent"
        else {
            "state": "running" if state == "running" else "verified",
            "effect_knowledge": "unknown" if state == "unknown" else "known",
        }
    )
    c.kernel.evidence = Mock(
        return_value=NS(
            safe_code="OCI_SETUP_RECEIPTED" if state == "unverified" else "OCI_SETUP_VERIFIED",
            plan=c.plan,
        )
    )
    if state == "verified":
        assert c.kernel.credential_authorize(c.connection, c.row) == c.intent
        c.guard.assert_called_once_with(c.connection, c.row, c.plan, writing=True)
    else:
        with pytest.raises(ChildSetupBlocked):
            c.kernel.credential_authorize(c.connection, c.row)
        c.guard.assert_not_called()


# Recovery custody retains its verified key prerequisite without an early permanent-signer probe.
@pytest.mark.parametrize("writing", [False, True])
def test_recovery_custody_uses_setup_approval_without_early_signer(writing):
    c = setup_case()
    c.kernel._step = Mock(return_value={"state": "verified", "effect_knowledge": "known"})
    c.kernel.evidence = Mock(return_value=NS(safe_code="OCI_SETUP_VERIFIED", plan=c.plan))
    assert (
        c.kernel.credential_authorize(
            c.connection, c.row, purpose="recovery-password", writing=writing
        )
        == c.intent
    )
    c.guard.assert_called_once_with(c.connection, c.row, c.plan, writing=writing)


# SDK response diagnostics never imply absence or permit replay, including definitive HTTP errors.
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 429, 500, 599])
def test_failed_setup_retains_sanitized_http_facts_without_resend(status):
    import hashlib
    import json

    import oci

    c = setup_case()
    identifier = "synthetic-private-request-identifier"

    # The wrapper suppresses the provider body; the audit receives only bounded status and digest.
    def fail(inputs, *, before_send, capture_receipt):
        before_send()
        try:
            raise oci.exceptions.ServiceError(
                status,
                "SyntheticCode",
                {"opc-request-id": identifier, "Authorization": "synthetic-private-header"},
                "synthetic-private-provider-body provider-only@example.test",
            )
        except oci.exceptions.ServiceError:
            raise RuntimeError("CHILD_USER_OUTCOME_UNKNOWN") from None

    c.mutate.side_effect = fail
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    outcome = c.steps[c.plan.step_key]["last_outcome"]
    assert outcome["http_status"] == status
    assert outcome["request_id_digest"] == hashlib.sha256(identifier.encode()).hexdigest()
    assert outcome["safe_code"] == "OCI_SETUP_UNCERTAIN"
    assert c.row["effect_knowledge"] == "unknown"
    retained = json.dumps(outcome)
    for value in (
        identifier,
        "synthetic-private-header",
        "provider-body",
        "provider-only@example.test",
    ):
        assert value not in retained
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    c.mutate.assert_called_once()
    c.verify.assert_not_called()


# Invalid status, unbounded/cyclic chains and non-string request IDs cannot expand retained data.
def test_setup_diagnostics_are_closed_and_legacy_wire_is_unchanged():
    import oci

    from otm.tenancies.setup_oci import safe_http_failure

    assert safe_http_failure(TimeoutError("synthetic-private")) == {}
    cyclic = RuntimeError("synthetic-private")
    cyclic.__context__ = cyclic
    assert safe_http_failure(cyclic) == {}
    for status in (0, 200, 399, 600, True):
        assert safe_http_failure(oci.exceptions.ServiceError(status, "x", {}, "synthetic")) == {}
    for identifier in (None, "", 7, "x" * 4097, "\ud800", "x\nvalue", "x value"):
        error = oci.exceptions.ServiceError(400, "x", {}, "synthetic")
        error.request_id = identifier
        assert safe_http_failure(error) == {"http_status": 400}
    chain = oci.exceptions.ServiceError(400, "x", {}, "synthetic")
    for _ in range(9):
        wrapper = RuntimeError("synthetic")
        wrapper.__context__ = chain
        chain = wrapper
    assert safe_http_failure(chain) == {}
    c = setup_case()
    proof, _ = c.kernel.claim(c.identifier, c.plan)
    serialized = proof.model_dump(mode="json")
    assert "http_status" not in serialized and "request_id_digest" not in serialized
    import json

    assert (
        ChildSetupEvidence.model_validate_json(json.dumps(serialized)).model_dump(mode="json")
        == serialized
    )


# Eventual visibility retries only the read callback and leaves the captured write/attempt singular.
@pytest.mark.parametrize("visible_after", [1, 3, 5])
def test_setup_readback_waits_without_resending_accepted_write(visible_after):
    c = setup_case()
    c.verify.side_effect = [TimeoutError()] * visible_after + [c.receipt]
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) == c.receipt
    c.mutate.assert_called_once()
    assert c.verify.call_count == visible_after + 1
    assert c.steps[c.plan.step_key]["attempt_number"] == 1
    assert c.steps[c.plan.step_key]["state"] == "verified"


# Revocation during a read-backoff interval stops further reads without dispatching another write.
def test_setup_retry_rechecks_authority_before_each_read(monkeypatch):
    c = setup_case()
    c.verify.side_effect = TimeoutError()

    # The operator's changed authorization is observed before the retry's next provider read.
    def revoke(seconds):
        c.kernel.authorize.side_effect = ChildSetupBlocked("OCI_SETUP_AUTHORITY_CHANGED")

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", revoke)
    assert c.kernel.run(c.identifier, c.plan, mutate=c.mutate, verify=c.verify) is None
    c.verify.assert_called_once()
    c.mutate.assert_called_once()


# Failed preflight reads do not toggle egress: exhaustion is a proven no-send, not an unknown write.
def test_exhausted_preflight_has_no_mutation_or_egress_marker():
    from otm.providers.read_backoff_oci import preflight_read

    c = setup_case()
    reads, writes = Mock(side_effect=TimeoutError()), Mock()

    # Only the explicit final callback can mark an SDK write as attempted.
    def mutate(inputs, *, before_send, capture_receipt):
        preflight_read(reads, before_send)
        before_send()
        writes()
        capture_receipt(c.receipt)

    assert c.kernel.run(c.identifier, c.plan, mutate=mutate, verify=c.verify) is None
    assert reads.call_count == 6
    writes.assert_not_called()
    assert c.steps[c.plan.step_key]["last_outcome"]["safe_code"] == "OCI_SETUP_NOT_SENT"
    assert c.steps[c.plan.step_key]["effect_knowledge"] == "none"


# Non-resource checkpoint reads pin the current approval and retry without creating any write claim.
def test_checkpoint_read_uses_current_approval_without_mutation(monkeypatch):
    from test_setup_oci_policy import approval_case

    approved, c = approval_case(monkeypatch), setup_case()
    monkeypatch.setattr(
        "otm.tenancies.setup_oci.approved_context",
        Mock(return_value=(approved.approval, approved.proof)),
    )
    read = Mock(side_effect=[TimeoutError(), "verified"])
    assert c.kernel.observe_read(c.identifier, read) == "verified"
    assert read.call_count == 2
    c.mutate.assert_not_called()
    assert not c.steps


# A delayed checkpoint cannot reuse another approval, revision or responsible actor's authority.
@pytest.mark.parametrize(
    "change", ["revision", "state", "intent", "approval", "authority", "phase"]
)
def test_checkpoint_backoff_stops_on_changed_context(monkeypatch, change):
    from test_setup_oci_policy import approval_case

    approved, c = approval_case(monkeypatch), setup_case()
    approvals = Mock(return_value=(approved.approval, approved.proof))
    monkeypatch.setattr("otm.tenancies.setup_oci.approved_context", approvals)
    read = Mock(side_effect=TimeoutError())

    # Apply the concurrent operator change after the first read, before another credential access.
    def supersede(seconds):
        if change == "revision":
            c.row["revision"] += 1
        elif change == "state":
            c.row["state"] = "cancelled"
        elif change == "intent":
            c.row["current_intent_event_id"] = UUID(int=999)
        elif change == "approval":
            approvals.return_value = (
                approved.approval.model_copy(
                    update={"cleanup_confirmed": not approved.approval.cleanup_confirmed}
                ),
                approved.proof,
            )
        elif change == "phase":
            c.row["wait_reason"] = "oci_finalize"
        else:
            c.authority._intent.side_effect = ValueError("AUTHORITY_REVOKED")

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", supersede)
    with pytest.raises(ValueError):
        c.kernel.observe_read(c.identifier, read)
    read.assert_called_once()
    c.mutate.assert_not_called()
    assert not c.steps


# A late setup checkpoint cannot adopt a finalization revision and use retained bootstrap clients.
def test_late_setup_checkpoint_rejects_finalization_before_provider_access():
    c = setup_case()
    c.row.update(wait_reason="oci_finalize", state="queued")
    read = Mock()
    with pytest.raises(ChildSetupBlocked, match="BOOTSTRAP_SETUP_PHASE_REQUIRED"):
        c.kernel.observe_read(c.identifier, read)
    read.assert_not_called()


# Even a newly captured post-ACK revision cannot authorize bootstrap reads in a later phase.
@pytest.mark.parametrize("advance", ["before_redelivery", "after_ack"])
def test_setup_receipt_readback_stops_when_finalization_begins(advance):
    c = setup_case()

    # Model another delivery completing setup while this delivery still holds bootstrap clients.
    def finish_setup():
        c.row.update(state="queued", wait_reason="oci_finalize", revision=c.row["revision"] + 1)

    if advance == "before_redelivery":
        expected, _ = c.kernel.claim(c.identifier, c.plan)
        c.kernel.publish(expected, c.receipt)
        finish_setup()

    # Only this first accepted effect is permitted; its exact receipt survives the phase boundary.
    def mutate(inputs, *, before_send, capture_receipt):
        value = c.mutate(inputs, before_send=before_send, capture_receipt=capture_receipt)
        finish_setup()
        return value

    assert c.kernel.run(c.identifier, c.plan, mutate=mutate, verify=c.verify) is None
    c.verify.assert_not_called()
    assert c.steps[c.plan.step_key]["last_outcome"]["safe_code"] == "OCI_SETUP_RECEIPTED"
    assert c.row["wait_reason"] == "oci_finalize"
