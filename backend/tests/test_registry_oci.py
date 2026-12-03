"""Pending registration replays exact observed children without fabricating account access."""

from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest
from test_bootstrap_oci import bootstrap_case
from test_creation_dispatch import result

from otm.operations.contracts import canonical_hash
from otm.providers.creation_contracts import CreatedChildBinding
from otm.tenancies.registry_oci import OciPendingRegistry


# Retain actual compiled SQL records and typed child scope while every provider stays absent.
def registry_case():
    c = bootstrap_case()
    c.row["wait_reason"] = "onboarding_handoff"
    c.created = CreatedChildBinding(
        request_key=c.identifier,
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        organization_id=c.intent.organization_id,
        work_request_id="synthetic-request",
        tenancy_ocid="ocid1.tenancy.oc1..syntheticchild",
        observed_name=c.intent.name,
        requested_home_region=c.intent.home_region,
    )
    c.proof = NS(safe_code="OCI_CREATE_VERIFIED", child=c.created)
    c.authority.step_evidence.return_value = c.proof
    c.creation = dict(
        state="verified",
        effect_knowledge="known",
        intent_event_id=c.row["current_intent_event_id"],
        evidence_event_id=uuid4(),
    )
    c.control = {"pending_operation_id": c.identifier}
    c.records = {"otm_tenancy": [], "otm_tenancy_membership": []}
    c.published = []

    # Existing SQL predicates choose the real per-table result while inserts retain full values.
    def execute(statement):
        if getattr(statement, "is_insert", False):
            values = statement.compile().params
            if statement.table.name == "otm_tenancy_membership":
                values.setdefault("compartment_ocid", None)
            c.records[statement.table.name].append(values)
            return Mock()
        if getattr(statement, "is_update", False):
            return Mock()
        name = statement.get_final_froms()[0].name
        if name == "otm_operation_step":
            return result(c.creation)
        if name == "org_person":
            return result(c.control)
        if name == "audit_event":
            return result(c.published[0])
        return Mock(mappings=Mock(return_value=Mock(all=Mock(return_value=c.records[name]))))

    # Keep the worker actor and immutable hash exactly as runtime evidence readers expect.
    def audit(connection, row, evidence):
        data = evidence.model_dump(mode="json")
        c.published.append(
            dict(
                data=data,
                data_hash=canonical_hash(data),
                actor_subject="otm-worker:oci-onboarding",
                actor_snapshot={"kind": "worker", "subject": "oci-onboarding"},
            )
        )

    c.connection.execute.side_effect = execute
    c.authority._audit.side_effect = audit
    c.registry = OciPendingRegistry(c.authority)
    return c


# The first insertion and subsequent replay retain one child, pending owner and immutable audit.
@pytest.mark.parametrize("wait_reason", ["oci_registry", "oci_creation"])
def test_pending_registry_exact_replay_and_atomic_handoff_transition(wait_reason):
    c = registry_case()
    c.row["wait_reason"] = wait_reason
    assert c.registry.run(c.identifier) == c.intent.pending_tenancy_id
    assert c.registry.run(c.identifier) == c.intent.pending_tenancy_id
    assert len(c.published) == 1
    assert len(c.records["otm_tenancy"]) == len(c.records["otm_tenancy_membership"]) == 1
    owner = c.records["otm_tenancy_membership"][0]
    assert owner["status"] == "pending" and owner["user_ocid"] is None
    assert c.records["otm_tenancy"][0]["tenancy_ocid"] == c.created.tenancy_ocid
    transitions = [
        x.args[0]
        for x in c.connection.execute.call_args_list
        if getattr(x.args[0], "is_update", False) and x.args[0].table.name == "otm_operation"
    ]
    assert transitions and all(
        s.compile().params["wait_reason"] == "onboarding_handoff" for s in transitions
    )


# Cancelled or completed operations cannot publish registration after a delayed delivery.
@pytest.mark.parametrize("state", ["succeeded", "cancelled", "failed"])
def test_registry_terminal_delivery_is_noop(state):
    c = registry_case()
    c.row["state"] = state
    assert c.registry.run(c.identifier) is None
    c.authority._intent.assert_not_called()
    assert not c.published


# Cloud proof must remain verified, known, exact current intent, parent, organization and name.
@pytest.mark.parametrize(
    "damage",
    [
        "state",
        "unknown",
        "code",
        "child",
        "intent",
        "request",
        "parent",
        "organization",
        "name",
        "owner",
    ],
)
def test_registry_refuses_unverified_or_retargeted_child(damage):
    c = registry_case()
    if damage == "state":
        c.creation["state"] = "running"
    elif damage == "unknown":
        c.creation["effect_knowledge"] = "unknown"
    elif damage == "code":
        c.proof.safe_code = "OCI_CREATE_ACCEPTED"
    elif damage == "child":
        c.proof.child = None
    elif damage == "intent":
        c.creation["intent_event_id"] = uuid4()
    elif damage == "owner":
        c.control["pending_operation_id"] = uuid4()
    else:
        key, value = {
            "request": ("request_key", uuid4()),
            "parent": ("parent_tenancy_ocid", "ocid1.tenancy.oc1..other"),
            "organization": ("organization_id", "other"),
            "name": ("observed_name", "different"),
        }[damage]
        c.proof.child = c.created.model_copy(update={key: value})
    with pytest.raises(ValueError):
        c.registry.run(c.identifier)
    assert not c.published and not c.records["otm_tenancy"]


# An unrelated existing owner, altered child or membership cannot become a successful replay.
@pytest.mark.parametrize("damage", ["orphan_owner", "duplicate", "native", "active", "owner_id"])
def test_registry_existing_rows_must_match_original(damage):
    c = registry_case()
    c.registry.run(c.identifier)
    if damage == "orphan_owner":
        c.records["otm_tenancy"] = []
    elif damage == "duplicate":
        c.records["otm_tenancy"].append(dict(c.records["otm_tenancy"][0]))
    elif damage == "native":
        c.records["otm_tenancy"][0]["tenancy_ocid"] = "ocid1.tenancy.oc1..other"
    elif damage == "active":
        c.records["otm_tenancy"][0]["status"] = "active"
    else:
        c.records["otm_tenancy_membership"][0]["person_id"] = uuid4()
    with pytest.raises(ValueError, match="OCI_REGISTRY_CONFLICT"):
        c.registry.run(c.identifier)
    assert len(c.published) == 1


# A plausible row still needs the original authenticated worker event and exact registration time.
@pytest.mark.parametrize("damage", ["hash", "actor", "snapshot", "source", "time"])
def test_registry_replay_authenticates_immutable_source(damage):
    c = registry_case()
    c.registry.run(c.identifier)
    event = c.published[0]
    if damage == "hash":
        event["data_hash"] = "0" * 64
    elif damage == "actor":
        event["actor_subject"] = "human"
    elif damage == "snapshot":
        event["actor_snapshot"] = {"kind": "worker", "subject": "other"}
    elif damage == "source":
        event["data"]["creation_event_id"] = str(uuid4())
        event["data_hash"] = canonical_hash(event["data"])
    else:
        c.records["otm_tenancy"][0]["created_at"] = None
    with pytest.raises(ValueError, match="OCI_REGISTRY_SOURCE_CHANGED"):
        c.registry.run(c.identifier)
    assert len(c.published) == 1
