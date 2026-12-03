"""Only authenticated no-child rejection evidence may reopen the existing creation form."""

from unittest.mock import Mock
from uuid import UUID

import pytest
from test_creation_dispatch import claimed_case, result

from otm.operations.contracts import canonical_hash
from otm.storage.operation_directory import creation_correction
from otm.tenancies.creation_contracts import OciCreationEvidence


# Rejected display choices never replace the fresh admission checks for another request.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "active",
        "foreign_kind",
        "legacy",
        "step",
        "version",
        "effect",
        "intent",
        "event",
        "hash",
        "actor",
        "projection",
        "uncertain",
        "attempt",
        "child",
        "unavailable_person",
    ],
)
def test_correction_requires_exact_rejection_and_free_person(damage):
    c = claimed_case()
    c.row.update(kind="organization_action", state="failed")
    c.step.update(effect_knowledge="none", state="needs_attention")
    proof = OciCreationEvidence(
        safe_code="OCI_CREATE_NAME_TAKEN",
        request_key=c.identifier,
        attempt_id=c.claim.attempt_id,
        rejection_not_sent=False,
    )
    event = {
        "data": proof.model_dump(mode="json"),
        "actor_subject": "otm-worker:oci-onboarding",
        "actor_snapshot": {"kind": "worker", "subject": "oci-onboarding"},
    }
    event["data_hash"] = canonical_hash(event["data"])
    c.step["last_outcome"] = event["data"]
    steps = [c.step]
    c.connection.execute = Mock(return_value=result(event))
    c.connection.scalar.side_effect = [None, c.intent.target.person_id]
    if damage == "active":
        c.row["state"] = "running"
    elif damage == "foreign_kind":
        c.row["kind"] = "configuration_update"
    elif damage == "legacy":
        c.intent = c.intent.model_copy(update={"onboarding_version": 4})
    elif damage == "step":
        steps = []
    elif damage == "version":
        c.step["contract_version"] = "other"
    elif damage == "effect":
        c.step["effect_knowledge"] = "unknown"
    elif damage == "intent":
        c.step["intent_event_id"] = UUID(int=90)
    elif damage == "event":
        c.connection.execute.return_value = result(None)
    elif damage == "hash":
        event["data_hash"] = "a" * 64
    elif damage == "actor":
        event["actor_subject"] = "foreign"
    elif damage == "projection":
        c.step["last_outcome"] = {}
    elif damage in {"uncertain", "attempt"}:
        proof = OciCreationEvidence(
            safe_code="OCI_CREATE_UNCERTAIN" if damage == "uncertain" else "OCI_CREATE_NAME_TAKEN",
            request_key=c.identifier,
            attempt_id=UUID(int=80),
            rejection_not_sent=False if damage == "attempt" else None,
        )
        event["data"] = proof.model_dump(mode="json")
        event["data_hash"] = canonical_hash(event["data"])
        c.step["last_outcome"] = event["data"]
    elif damage == "child":
        c.connection.scalar.side_effect = [UUID(int=91)]
    elif damage == "unavailable_person":
        c.connection.scalar.side_effect = [None, None]
    view = creation_correction(c.connection, c.row, c.intent, steps)
    if damage is None:
        assert view.person_id == c.intent.target.person_id
        assert view.name == c.intent.oci_creation_request.name
        assert view.home_region == c.intent.oci_creation_request.home_region
        assert view.tenancy_kind == c.intent.tenancy_kind
    else:
        assert view is None
