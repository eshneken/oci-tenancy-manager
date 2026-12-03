"""Permanent authentication is a read-only, revision-fenced prerequisite to child setup writes."""

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_bootstrap_oci import bootstrap_case
from test_creation_dispatch import result
from test_onboarding_signer_oci import signer_case

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_signer_oci import ChildSignerProof
from otm.tenancies.setup_oci import ChildSetupBlocked, OciChildSetupSteps
from otm.tenancies.signer_oci import OciAutomationSigner
from otm.tenancies.signer_oci_contracts import OciSignerEvidence


# Retain real audit envelopes and operation updates while asserting SDK reads occur outside SQL.
def probe_case(monkeypatch):
    c, signer = bootstrap_case(), signer_case(monkeypatch)
    c.row.update(id=signer.candidate.child.request_key, state="queued", effect_knowledge="known")
    c.identifier, c.candidate, c.users = c.row["id"], signer.candidate, signer.writer
    c.service = OciAutomationSigner(OciChildSetupSteps(c.authority))
    c.service.selection = Mock(return_value=(c.candidate, "a" * 64))
    c.proof = ChildSignerProof(
        candidate_hash=canonical_hash(c.candidate.model_dump(mode="json")),
        checked_at=c.authority.clock(),
    )
    original_execute = c.connection.execute.side_effect

    # Select the latest result by revision, including failures with identical observation clocks.
    def execute(statement):
        if getattr(statement, "get_final_froms", None):
            if statement.get_final_froms()[0].name == "audit_event":
                events = list(c.events.values())
                if "OCI_AUTOMATION_VERIFIED" in statement.compile().params.values():
                    events = [
                        e for e in events if e["data"]["safe_code"] == "OCI_AUTOMATION_VERIFIED"
                    ]
                return result(
                    max(events, key=lambda e: e["data"]["operation_revision"]) if events else None
                )
        return original_execute(statement)

    c.connection.execute.side_effect = execute

    # The only external callback consumes the exact candidate and returns its authenticated client.
    def inspect(candidate):
        assert not c.in_transaction and candidate == c.candidate
        return c.proof, c.users

    c.inspect = Mock(side_effect=inspect)
    return c


# A successful proof advances only the revision and retains no mailbox/private data in audit.
def test_signer_probe_records_exact_current_proof_without_projecting_operation(monkeypatch):
    c = probe_case(monkeypatch)
    old = dict(c.row)
    assert c.service.run(c.identifier, inspect=c.inspect) is c.users
    assert c.row["revision"] == old["revision"] + 1
    assert c.row["state"] == old["state"] and c.row["stage"] == old["stage"]
    assert not c.writes
    proof = c.service.require(c.connection, c.row)
    assert proof.safe_code == "OCI_AUTOMATION_VERIFIED"
    assert c.candidate.request.contact.original_email not in proof.model_dump_json()
    assert c.candidate.request.contact.effective_email not in proof.model_dump_json()
    assert "PRIVATE KEY" not in proof.model_dump_json()
    c.inspect.assert_called_once_with(c.candidate)


# No known authentication failure can resurrect an older success when clocks share a timestamp.
def test_signer_latest_failure_blocks_earlier_success(monkeypatch):
    c = probe_case(monkeypatch)
    c.service.run(c.identifier, inspect=c.inspect)
    c.inspect.side_effect = TimeoutError("synthetic provider private body")
    with pytest.raises(ChildSetupBlocked, match="^OCI_AUTOMATION_UNVERIFIED$"):
        c.service.run(c.identifier, inspect=c.inspect)
    with pytest.raises(ChildSetupBlocked, match="OCI_AUTOMATION_NOT_VERIFIED"):
        c.service.require(c.connection, c.row)
    assert len(c.events) == 2 and c.row["state"] == "queued"
    assert all("provider private body" not in str(e) for e in c.events.values())


# Pending mutation, terminal state and missing authority prevent even an external read probe.
@pytest.mark.parametrize("damage", ["unknown", "cancelled", "authority"])
def test_signer_admission_does_not_probe_when_operation_cannot_advance(monkeypatch, damage):
    c = probe_case(monkeypatch)
    if damage == "unknown":
        c.row["effect_knowledge"] = "unknown"
    elif damage == "cancelled":
        c.row["state"] = "cancelled"
    else:
        c.service.selection.side_effect = ChildSetupBlocked("revoked")
    with pytest.raises(ChildSetupBlocked):
        c.service.run(c.identifier, inspect=c.inspect)
    c.inspect.assert_not_called()
    assert not c.events


# Revocation and approval/key changes during SDK reads cannot publish usable evidence or a client.
@pytest.mark.parametrize(
    "damage", ["revision", "intent", "state", "unknown", "candidate", "approval", "authority"]
)
def test_signer_late_probe_is_fenced(monkeypatch, damage):
    c = probe_case(monkeypatch)

    # Change one independently locked input after external authentication has already started.
    def inspect(candidate):
        if damage == "revision":
            c.row["revision"] += 1
        elif damage == "intent":
            c.row["current_intent_event_id"] = uuid4()
        elif damage == "state":
            c.row["state"] = "cancelled"
        elif damage == "unknown":
            c.row["effect_knowledge"] = "unknown"
        elif damage == "candidate":
            c.service.selection.return_value = (
                candidate.model_copy(update={"material_digest": "f" * 64}),
                "a" * 64,
            )
        elif damage == "approval":
            c.service.selection.return_value = (candidate, "b" * 64)
        else:
            c.service.selection.side_effect = ChildSetupBlocked("revoked")
        return c.proof, c.users

    with pytest.raises(ChildSetupBlocked):
        c.service.run(c.identifier, inspect=inspect)
    assert not c.events and not c.writes


# A callback cannot return an unrelated key proof, a pre-probe observation or a future timestamp.
@pytest.mark.parametrize("damage", ["digest", "old", "future", "malformed"])
def test_signer_invalid_callback_result_is_a_sanitized_failure(monkeypatch, damage):
    c = probe_case(monkeypatch)
    if damage == "digest":
        c.proof = c.proof.model_copy(update={"candidate_hash": "f" * 64})
    elif damage == "old":
        c.proof = c.proof.model_copy(
            update={"checked_at": c.proof.checked_at - timedelta(seconds=1)}
        )
    elif damage == "future":
        c.proof = c.proof.model_copy(
            update={"checked_at": c.proof.checked_at + timedelta(seconds=1)}
        )
    else:
        c.proof = {"unsafe": "synthetic-private-value"}
    with pytest.raises(ChildSetupBlocked, match="^OCI_AUTOMATION_UNVERIFIED$"):
        c.service.run(c.identifier, inspect=c.inspect)
    assert next(iter(c.events.values()))["data"]["proof"] is None


# Projection flags, wrong actors, a changed candidate or another intent cannot grant write access.
@pytest.mark.parametrize(
    "damage",
    [
        "absent",
        "hash",
        "actor",
        "snapshot",
        "operation",
        "intent",
        "revision",
        "approval",
        "candidate",
        "future",
    ],
)
def test_signer_guard_authenticates_every_audit_binding(monkeypatch, damage):
    c = probe_case(monkeypatch)
    c.service.run(c.identifier, inspect=c.inspect)
    event = next(iter(c.events.values()))
    data = event["data"]
    if damage == "absent":
        c.events.clear()
    elif damage == "hash":
        event["data_hash"] = "0" * 64
    elif damage == "actor":
        event["actor_subject"] = "other"
    elif damage == "snapshot":
        event["actor_snapshot"] = {"kind": "worker", "subject": "other"}
    else:
        if damage == "operation":
            data["operation_id"] = str(uuid4())
        elif damage == "intent":
            data["intent_event_id"] = str(uuid4())
        elif damage == "revision":
            data["operation_revision"] += 100
        elif damage == "approval":
            data["approval_hash"] = "f" * 64
        elif damage == "candidate":
            data["candidate_hash"] = data["proof"]["candidate_hash"] = "f" * 64
        else:
            data["proof"]["checked_at"] = (c.authority.clock() + timedelta(days=1)).isoformat()
        event["data_hash"] = canonical_hash(data)
    with pytest.raises(ChildSetupBlocked, match="OCI_AUTOMATION_NOT_VERIFIED"):
        c.service.require(c.connection, c.row)


# Evidence is closed: failed results cannot carry proof and successful results bind one candidate.
def test_signer_evidence_contract_rejects_inconsistent_success(monkeypatch):
    c = probe_case(monkeypatch)
    c.service.run(c.identifier, inspect=c.inspect)
    data = next(iter(c.events.values()))["data"]
    for patch in (
        {"proof": None},
        {"candidate_hash": "f" * 64},
        {"safe_code": "OCI_AUTOMATION_UNVERIFIED"},
    ):
        with pytest.raises(ValueError):
            OciSignerEvidence.model_validate({**data, **patch})


# The builder authenticates every original step and excludes the exact temporary identities/key.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "absent",
        "running",
        "unknown",
        "unverified",
        "bootstrap",
        "activation",
        "bootstrap_scim",
        "activation_scim",
        "bootstrap_key",
    ],
)
def test_signer_selection_uses_existing_verified_receipts_only(monkeypatch, damage):
    c = probe_case(monkeypatch)
    candidate = c.candidate
    handoff = NS(
        child=candidate.child,
        bootstrap_user_ocid="ocid1.user.oc1..bootstrap",
        activation_user_ocid="ocid1.user.oc1..activation",
        bootstrap_scim_id="e" * 32,
        activation_scim_id="f" * 32,
        public_key=signer_case(monkeypatch).candidate.public_key,
    )
    approval = Mock()
    approval.model_dump.return_value = {"handoff_event_id": str(uuid4())}
    monkeypatch.setattr(
        "otm.tenancies.signer_oci.approved_context", Mock(return_value=(approval, handoff))
    )
    kernel = c.service.kernel
    kernel._step = Mock(
        return_value=None
        if damage == "absent"
        else {
            "state": "running" if damage == "running" else "verified",
            "effect_knowledge": "unknown" if damage == "unknown" else "known",
        }
    )
    plan = NS(inputs=NS(request=candidate.request))
    kernel.evidence = Mock(
        side_effect=[
            NS(
                safe_code="OCI_SETUP_RECEIPTED" if damage == "unverified" else "OCI_SETUP_VERIFIED",
                receipt=receipt,
                plan=plan,
            )
            for receipt in (candidate.subject, candidate.group, candidate.role, candidate.key)
        ]
    )
    kernel.authorize = Mock(return_value=c.intent)
    kernel.automation_preparation = Mock(
        return_value=NS(
            reference=candidate.credential,
            preparation=NS(
                material_digest=candidate.material_digest,
                material_created_at=candidate.material_created_at,
                public_key=NS(public_pem=candidate.public_key),
            ),
        )
    )
    if damage == "bootstrap":
        handoff.bootstrap_user_ocid = candidate.subject.user_ocid
    elif damage == "activation":
        handoff.activation_user_ocid = candidate.subject.user_ocid
    elif damage == "bootstrap_scim":
        handoff.bootstrap_scim_id = candidate.subject.scim_id
    elif damage == "activation_scim":
        handoff.activation_scim_id = candidate.subject.scim_id
    elif damage == "bootstrap_key":
        handoff.public_key = candidate.public_key
    if damage:
        with pytest.raises(ChildSetupBlocked):
            OciAutomationSigner.selection(c.service, c.connection, c.row)
    else:
        selected, digest = OciAutomationSigner.selection(c.service, c.connection, c.row)
        assert selected == candidate and digest == canonical_hash(approval.model_dump())
        assert kernel.authorize.call_count == 4
        assert all(call.kwargs == {"writing": False} for call in kernel.authorize.call_args_list)


# A valid proof cannot smuggle a missing client, parent signer or same-child bootstrap writer.
@pytest.mark.parametrize(
    "damage",
    ["absent", "opaque", "scope", "domain_signer", "native_signer", "bootstrap", "fingerprint"],
)
def test_signer_probe_binds_both_returned_clients_before_success(monkeypatch, damage):
    c = probe_case(monkeypatch)
    if damage == "absent":
        c.users = None
    elif damage == "opaque":
        c.users = "synthetic-unverified-client"
    elif damage == "scope":
        c.users.scope = c.users.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..other"})
    elif damage == "domain_signer":
        c.users.client.base_client.signer = object()
    elif damage == "native_signer":
        c.users.identity.base_client.signer = object()
    elif damage == "bootstrap":
        c.users.identity.base_client.signer.api_key = "/".join(
            (
                c.candidate.child.tenancy_ocid,
                "ocid1.user.oc1..bootstrap",
                c.candidate.key.fingerprint,
            )
        )
    else:
        c.users.identity.base_client.signer.api_key = "/".join(
            (c.candidate.child.tenancy_ocid, c.candidate.subject.user_ocid, ":".join(["00"] * 16))
        )
    with pytest.raises(ChildSetupBlocked, match="^OCI_AUTOMATION_UNVERIFIED$"):
        c.service.run(c.identifier, inspect=c.inspect)
    assert next(iter(c.events.values()))["data"]["proof"] is None


# Public operation and audit readers expose only safe outcome codes for either signer result.
@pytest.mark.parametrize("successful", [True, False])
def test_signer_history_readers_do_not_leak_evidence_payload(monkeypatch, successful):
    from test_audit_history import event

    from otm.storage.audit_directory import entry
    from otm.storage.operation_directory import SqlOperationDirectory

    c = probe_case(monkeypatch)
    if successful:
        c.service.run(c.identifier, inspect=c.inspect)
    else:
        with pytest.raises(ChildSetupBlocked):
            c.service.run(c.identifier, inspect=Mock(side_effect=TimeoutError()))
    recorded = next(iter(c.events.values()))
    row = {**event(), **recorded, "kind": "onboarding_outcome", "contract_version": "oci-signer-1"}
    code = "OCI_AUTOMATION_VERIFIED" if successful else "OCI_AUTOMATION_UNVERIFIED"
    audit = entry(row)
    operation_event = SqlOperationDirectory(Mock()).event(row)
    assert audit.actor_name == "OCI onboarding worker" and audit.safe_code == code
    assert operation_event.safe_code == code
    for public in (audit, operation_event):
        assert "candidate_hash" not in public.model_dump_json()
        assert "approval_hash" not in public.model_dump_json()
        assert c.candidate.request.contact.effective_email not in public.model_dump_json()
    with pytest.raises(ValueError, match="INVALID_AUDIT_ACTOR"):
        entry({**row, "actor_subject": "another-worker"})


# A receipted later mutation can restore the previously proven permanent client using reads only.
def test_signer_reconciliation_preserves_unknown_effect_and_requires_existing_proof(monkeypatch):
    c = probe_case(monkeypatch)
    c.service.run(c.identifier, inspect=c.inspect)
    c.row.update(
        state="running",
        stage="oci:user:recovery",
        wait_reason="oci_setup",
        effect_knowledge="unknown",
    )
    assert c.service.run(c.identifier, inspect=c.inspect, reconcile=True) is c.users
    assert c.row["state"] == "running" and c.row["effect_knowledge"] == "unknown"
    assert not c.writes and len(c.events) == 2


# An unknown phase without an earlier authenticated signer result cannot gain a replacement probe.
def test_signer_reconciliation_cannot_bypass_missing_initial_authentication(monkeypatch):
    c = probe_case(monkeypatch)
    c.row.update(
        state="running",
        stage="oci:user:recovery",
        wait_reason="oci_setup",
        effect_knowledge="unknown",
    )
    with pytest.raises(ChildSetupBlocked):
        c.service.run(c.identifier, inspect=c.inspect, reconcile=True)
    c.inspect.assert_not_called()
    assert not c.events


# Read-only recovery of a failed first key probe publishes fresh evidence without resending upload.
def test_signer_can_reprobe_verified_key_after_initial_read_failure(monkeypatch):
    c = probe_case(monkeypatch)
    c.inspect.side_effect = TimeoutError()
    with pytest.raises(ChildSetupBlocked):
        c.service.run(c.identifier, inspect=c.inspect)
    c.row.update(
        state="needs_attention",
        stage="oci:access:automation:key",
        wait_reason="oci_setup",
        effect_knowledge="known",
    )
    c.inspect.side_effect = lambda candidate: (c.proof, c.users)
    assert c.service.run(c.identifier, inspect=c.inspect, reconcile=True) is c.users
    assert c.service.require(c.connection, c.row).safe_code == "OCI_AUTOMATION_VERIFIED"
    assert c.row["state"] == "needs_attention" and not c.writes


# A fresh read may use historical proof only as probe admission; latest failure still blocks writes.
def test_signer_reprobes_later_read_failure_without_clearing_unknown_mutation(monkeypatch):
    c = probe_case(monkeypatch)
    c.service.run(c.identifier, inspect=c.inspect)
    c.inspect.side_effect = TimeoutError()
    with pytest.raises(ChildSetupBlocked):
        c.service.run(c.identifier, inspect=c.inspect)
    c.row.update(
        state="running",
        stage="oci:user:recovery",
        wait_reason="oci_setup",
        effect_knowledge="unknown",
    )
    with pytest.raises(ChildSetupBlocked):
        c.service.require(c.connection, c.row)
    c.inspect.side_effect = lambda candidate: (c.proof, c.users)
    assert c.service.run(c.identifier, inspect=c.inspect, reconcile=True) is c.users
    assert c.row["effect_knowledge"] == "unknown" and not c.writes


# A superseding revision during delay fences credential rereads as well as final proof publication.
def test_signer_retry_stops_before_second_probe_after_cancellation(monkeypatch):
    c = probe_case(monkeypatch)
    c.inspect.side_effect = TimeoutError()

    # Simulate the durable revision changed by a normal cancellation command.
    def cancel(seconds):
        c.row["revision"] += 1

    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", cancel)
    with pytest.raises(ChildSetupBlocked):
        c.service.run(c.identifier, inspect=c.inspect)
    c.inspect.assert_called_once()
    assert not c.events
