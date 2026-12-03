"""Registration reuses verified OCI material and atomically schedules its original key deadline."""

from collections import defaultdict
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock
from uuid import uuid5

import pytest
from sqlalchemy.sql.dml import Insert, Update
from test_creation_dispatch import creation_case
from test_management_oci import management_case

from otm.operations.contracts import InspectionPolicy
from otm.tenancies.management_registration_oci import (
    existing_management,
    management_identifiers,
    register_child_management,
)
from otm.tenancies.signing_key_records import current_key


# Compiled SQL retains real wire contracts; PostgreSQL companions own rollback and role enforcement.
def registration_case(monkeypatch):
    c, original = creation_case(), management_case(monkeypatch)
    c.original = original
    proof = original.genesis
    c.identifier = proof.operation_id
    c.row.update(
        id=c.identifier,
        workspace_id=proof.required_users.workspace_id,
        current_intent_event_id=proof.intent_event_id,
        wait_reason="oci_finalize",
    )
    c.intent = c.intent.model_copy(
        update={
            "workspace_id": proof.required_users.workspace_id,
            "pending_tenancy_id": proof.tenancy_id,
            "organization_id": proof.required_users.organization_id,
            "parent_tenancy_ocid": proof.required_users.parent_tenancy_ocid,
        }
    )
    c.worker.workspace = proof.required_users.workspace_id
    c.worker._locked = Mock(return_value=c.row)
    c.worker._intent = Mock(return_value=c.intent)
    c.steps = NS(authority=c.worker, engine=c.engine, workspace=c.worker.workspace)
    c.tables = defaultdict(list)
    c.child = dict(
        id=proof.tenancy_id,
        workspace_id=c.worker.workspace,
        provider_mode="oci",
        status="pending",
        operation_id=c.identifier,
        tenancy_ocid=proof.required_users.tenancy_ocid,
        parent_tenancy_ocid=proof.required_users.parent_tenancy_ocid,
        organization_id=proof.required_users.organization_id,
        name="syntheticchild",
    )
    c.tables["otm_tenancy"].append(c.child)
    c.policy = InspectionPolicy(
        workspace_id=c.worker.workspace,
        policy_revision=c.intent.policy_revision,
        organization_id=c.intent.organization_id,
        parent_tenancy_ocid=c.intent.parent_tenancy_ocid,
        access_binding_id=uuid5(c.intent.policy_revision, "oci-managed-connection"),
    )
    sources = (
        c.intent,
        proof.signer,
        proof.required_users,
        proof.recovery,
        proof.recovery_input,
        proof.source_event_ids,
    )
    monkeypatch.setattr(
        "otm.tenancies.management_registration_oci.management_setup_sources",
        Mock(return_value=sources),
    )
    monkeypatch.setattr(
        "otm.tenancies.management_registration_oci.load_intent",
        Mock(return_value=NS(actor=c.actor)),
    )
    c.enqueuer = Mock()

    # Preserve actual insert fields, allowing an exact immutable audit lookup on a replay.
    def execute(statement):
        if isinstance(statement, Insert):
            values = statement.compile().params
            for column in statement.table.columns:
                if column.nullable:
                    values.setdefault(column.name, None)
            c.tables[statement.table.name].append(dict(values))
            return NS(rowcount=1)
        if isinstance(statement, Update):
            params = statement.whereclause.compile().params
            rows = c.tables[statement.table.name]
            for name, value in params.items():
                if name.endswith("_1") and name[:-2] in statement.table.columns:
                    rows = [r for r in rows if r.get(name[:-2]) == value]
            for record in rows:
                for column, value in statement._values.items():
                    key = getattr(column, "key", column)
                    if hasattr(value, "value"):
                        record[key] = value.value
                    else:
                        record[key] = record.get(key, 0) + value.right.value
            return NS(rowcount=len(rows))
        name = statement.get_final_froms()[0].name
        params = statement.compile().params
        rows = c.tables[name]
        for column in statement.get_final_froms()[0].columns:
            key = column.name
            if key + "_1" in params:
                expected = params[key + "_1"]
                rows = (
                    [r for r in rows if r.get(key) in expected]
                    if isinstance(expected, list)
                    else [r for r in rows if r.get(key) == expected]
                )
        value = rows[0] if rows else None
        columns = list(statement.selected_columns.keys())
        scalar = value.get(columns[0]) if value and len(columns) == 1 else value
        mappings = MagicMock()
        mappings.one.return_value = mappings.one_or_none.return_value = value
        mappings.all.return_value = rows
        mappings.__iter__.return_value = iter(rows)
        return NS(
            mappings=lambda: mappings,
            scalar_one_or_none=lambda: scalar,
            scalar_one=lambda: scalar,
        )

    c.connection.execute.side_effect = execute
    c.connection.scalar.return_value = 1
    c.engine.connect.side_effect = c.engine.begin.side_effect
    return c


# Replay retains exact identities, references, generation age and one queued original obligation.
def test_registration_reuses_original_versions_and_schedules_once(monkeypatch):
    c = registration_case(monkeypatch)
    proof, event = register_child_management(c.steps, c.identifier, c.policy, c.enqueuer)
    assert register_child_management(c.steps, c.identifier, c.policy, c.enqueuer) == (proof, event)
    assert existing_management(c.connection, c.worker.workspace, c.identifier) == (proof, event)
    ids = management_identifiers(c.identifier)
    assert {r["id"] for r in c.tables["otm_managed_object_binding"]} == {
        ids["domain"],
        ids["automation"],
        ids["recovery"],
    }
    connection = c.tables["otm_user_presence_connection"][0]
    assert connection["provider_mode"] == "oci"
    assert connection["contract_version"] == "oci-managed-connection-1"
    assert connection["source_evidence_event_id"] == event
    head = c.tables["otm_signing_credential"][0]
    key = current_key(head)
    assert key.version.material_created_at == proof.signer.material_created_at
    assert key.uploaded_at == proof.signer.key.uploaded_at
    assert key.version.secret_version == str(proof.signer.credential.version_number)
    password = c.tables["otm_credential"][0]
    version = c.tables["otm_credential_version"][0]
    assert password["generation"] == 1 and password["exposure_generation"] == 0
    assert password["state"] == "usable" and password["current_version_id"] == version["id"]
    assert version["reference"]["version"] == str(proof.recovery.reference.version_number)
    assert c.tables["otm_tenancy"][0]["status"] == "pending"
    c.enqueuer.enqueue.assert_called_once()
    assert c.enqueuer.enqueue.call_args.kwargs["scheduled_rotation"] is True
    c.original.vault.create.assert_not_called()
    c.original.identity.upload_api_key.assert_not_called()


# A successful permanent probe cannot register a different revision, approval, signer or consent.
@pytest.mark.parametrize("damage", [None, "revision", "selection", "consent", "missing"])
def test_registration_pins_the_finalization_probe_context(monkeypatch, damage):
    c = registration_case(monkeypatch)
    consent = uuid5(c.identifier, "reviewed-retirement")
    selected = (c.original.genesis.signer, "a" * 64)
    expected = (c.row["revision"], selected, consent)
    c.steps._step = Mock(return_value={"evidence_event_id": consent})
    actual = selected if damage != "selection" else (selected[0], "b" * 64)
    monkeypatch.setattr(
        "otm.tenancies.management_registration_oci.OciAutomationSigner",
        Mock(return_value=NS(selection=Mock(return_value=actual))),
    )
    if damage == "revision":
        c.row["revision"] += 1
    elif damage == "consent":
        c.steps._step.return_value = {"evidence_event_id": uuid5(consent, "other")}
    elif damage == "missing":
        c.steps._step.return_value = None
    if damage is not None:
        with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
            register_child_management(
                c.steps, c.identifier, c.policy, c.enqueuer, expected_context=expected
            )
        assert not c.tables["otm_managed_object_binding"]
        c.enqueuer.enqueue.assert_not_called()
    else:
        proof, _ = register_child_management(
            c.steps, c.identifier, c.policy, c.enqueuer, expected_context=expected
        )
        assert proof.signer == selected[0]


# Registration must remain inside owned finalization and the exact pending observed child.
@pytest.mark.parametrize("damage", ["phase", "state", "child", "owner", "parent", "policy", "age"])
def test_registration_rejects_changed_scope_before_binding_insert(monkeypatch, damage):
    c = registration_case(monkeypatch)
    if damage == "phase":
        c.row["wait_reason"] = "oci_setup"
    elif damage == "state":
        c.row["state"] = "succeeded"
    elif damage == "child":
        c.child["tenancy_ocid"] = "ocid1.tenancy.oc1..other"
    elif damage == "owner":
        c.child["operation_id"] = c.policy.access_binding_id
    elif damage == "parent":
        c.child["parent_tenancy_ocid"] = "ocid1.tenancy.oc1..other"
    elif damage == "policy":
        c.policy = c.policy.model_copy(update={"organization_id": "another-org"})
    else:
        original = c.original.genesis.signer.model_copy(update={"material_created_at": None})
        monkeypatch.setattr(
            "otm.tenancies.management_registration_oci.management_setup_sources",
            Mock(
                return_value=(
                    c.intent,
                    original,
                    c.original.genesis.required_users,
                    c.original.genesis.recovery,
                    c.original.genesis.recovery_input,
                    c.original.genesis.source_event_ids,
                )
            ),
        )
    with pytest.raises(ValueError):
        register_child_management(c.steps, c.identifier, c.policy, c.enqueuer)
    assert not c.tables["otm_managed_object_binding"]
    c.enqueuer.enqueue.assert_not_called()
