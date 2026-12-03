"""Password write receipts remain exact, append-only worker evidence across failed readback."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from test_management_registration_oci import registration_case
from test_recovery_password_oci import rotation_case

from otm.tenancies.password_receipts_oci import read_installation, record_installation


# Typed isolated OCI response fixtures share a real SQL statement evaluator, never a live secret.
def receipts_case(monkeypatch):
    c = rotation_case(install=True)
    db = registration_case(monkeypatch)
    c.tables, c.connection = db.tables, db.connection
    c.runtime = NS(
        engine=db.engine, workspace=c.context.workspace_id, clock=c.clock, password_context=Mock()
    )
    c.step = dict(
        workspace_id=c.runtime.workspace,
        operation_id=c.context.operation_id,
        step_key=c.context.step_key,
        current_attempt_id=c.context.attempt_id,
        command_kind="recovery_password",
        state="running",
        effect_knowledge="unknown",
        inputs={"candidate": c.version.model_dump(mode="json")},
    )
    c.tables["otm_operation_step"].append(c.step)
    receipts = []
    c.provider.record_installation = lambda context, version, receipt: receipts.append(receipt)
    c.provider.read_installation = lambda context, version: receipts[-1]
    assert c.provider.change(c.material, c.context).effect == "known"
    c.ack, c.enriched = receipts
    return c


# Durable raw ACK is mandatory before enrichment, and replay must not add duplicate audit records.
def test_receipt_ack_then_exact_enrichment_survives_replay(monkeypatch):
    c = receipts_case(monkeypatch)
    with pytest.raises(ValueError, match="ACK_REQUIRED"):
        record_installation(c.runtime, c.context, c.version, c.enriched)
    with pytest.raises(ValueError, match="RECEIPT_REQUIRED"):
        read_installation(c.runtime, c.context, c.version)
    record_installation(c.runtime, c.context, c.version, c.ack)
    first = c.step["inputs"]["installation_event_id"]
    assert read_installation(c.runtime, c.context, c.version) == c.ack
    record_installation(c.runtime, c.context, c.version, c.enriched)
    last = c.step["inputs"]["installation_event_id"]
    assert first != last
    assert read_installation(c.runtime, c.context, c.version) == c.enriched
    count = len(c.tables["audit_event"])
    record_installation(c.runtime, c.context, c.version, c.enriched)
    assert len(c.tables["audit_event"]) == count
    assert c.step["inputs"]["installation_event_id"] == last


# Replaced actors, content or attempt references cannot turn mutable pointers into write authority.
@pytest.mark.parametrize(
    "damage",
    [
        "actor",
        "snapshot",
        "hash",
        "context",
        "version",
        "subject",
        "state",
        "effect",
        "candidate",
        "changed_ack",
    ],
)
def test_receipt_rejects_forgery_and_changed_candidate(monkeypatch, damage):
    c = receipts_case(monkeypatch)
    record_installation(c.runtime, c.context, c.version, c.ack)
    event = c.tables["audit_event"][-1]
    if damage == "actor":
        event["actor_subject"] = "actor:untrusted"
    elif damage == "snapshot":
        event["actor_snapshot"] = {"kind": "worker", "subject": "other"}
    elif damage == "hash":
        event["data_hash"] = "0" * 64
    elif damage == "context":
        c.context = c.context.model_copy(update={"execution_generation": 2})
    elif damage == "version":
        c.version = c.version.model_copy(update={"version": "2"})
    elif damage == "subject":
        c.enriched = c.enriched.model_copy(
            update={
                "subject": c.enriched.subject.model_copy(
                    update={"user_ocid": "ocid1.user.oc1..other"}
                )
            }
        )
    elif damage == "state":
        c.step["state"] = "verified"
    elif damage == "effect":
        c.step["effect_knowledge"] = "known"
    elif damage == "candidate":
        c.step["inputs"]["candidate"] = {}
    elif damage == "changed_ack":
        c.enriched = c.enriched.model_copy(update={"previous_version": "other"})
    with pytest.raises(ValueError):
        record_installation(c.runtime, c.context, c.version, c.enriched)
