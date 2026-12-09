"""OCI management genesis authenticates exact original identities, custody and worker provenance."""

from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4, uuid5

import pytest
from test_creation_dispatch import result
from test_onboarding_signer_oci import signer_case
from test_recovery_password_install_oci import install_case

from otm.operations.contracts import canonical_hash
from otm.providers.lifecycle import OnboardingUsers
from otm.providers.onboarding_password_oci import ChildRecoveryPasswordInstalled
from otm.providers.required_user_contracts import ObservedRequiredUser
from otm.tenancies.management_oci import OciManagementGenesis, read_management_genesis
from otm.tenancies.management_registration_oci import management_identifiers, management_target


# Original source fixtures use real typed accounts/keys and separate synthetic recovery custody.
def management_case(monkeypatch):
    c, password = signer_case(monkeypatch), install_case()
    identifier = c.request.operation_id
    recovery_request = password.request.model_copy(
        update={
            "operation_id": identifier,
            "workspace_id": c.request.workspace_id,
        }
    )
    recovery = password.subject.model_copy(
        update={
            "scope": c.scope,
            "scim_id": "e" * 32,
            "user_ocid": "ocid1.user.oc1..syntheticrecovery",
            "external_id": recovery_request.marker,
        }
    )
    reference = password.inputs.credential.model_copy(
        update={
            "binding": password.inputs.credential.binding.model_copy(
                update={
                    "workspace_id": c.request.workspace_id,
                    "credential_id": uuid5(identifier, "recovery-credential"),
                }
            ),
            "secret_ocid": password.inputs.credential.secret_ocid + "recovery",
        }
    )
    c.recovery_input = password.inputs.model_copy(
        update={
            "request": recovery_request,
            "credential": reference,
        }
    )
    receipt = ChildRecoveryPasswordInstalled(
        subject=recovery,
        reference=reference,
        material_digest=password.inputs.material_digest,
        previous_version="original",
        previous_password_set_at=c.clock() - timedelta(seconds=1),
        checked_at=c.clock(),
        revision="installed",
        password_set_at=c.clock(),
    )
    users = OnboardingUsers(
        workspace_id=c.request.workspace_id,
        tenancy_ocid=c.scope.tenancy_ocid,
        parent_tenancy_ocid=c.scope.parent_tenancy_ocid,
        organization_id=c.candidate.child.organization_id,
        domain_ocid=c.scope.domain_ocid,
        automation=ObservedRequiredUser(
            domain_ocid=c.scope.domain_ocid,
            scim_resource_id=c.binding.scim_id,
            provider_ocid=c.binding.user_ocid,
            user_name=c.binding.user_name,
        ),
        recovery=ObservedRequiredUser(
            domain_ocid=c.scope.domain_ocid,
            scim_resource_id=recovery.scim_id,
            provider_ocid=recovery.user_ocid,
            user_name=recovery.user_name,
        ),
    )
    c.genesis = OciManagementGenesis(
        operation_id=identifier,
        intent_event_id=uuid4(),
        tenancy_id=uuid4(),
        connection_id=management_identifiers(identifier)["connection"],
        required_users=users,
        signer=c.candidate,
        recovery=receipt,
        recovery_input=c.recovery_input,
        source_event_ids=tuple(uuid4() for _ in range(22)),
    )
    c.event = dict(
        data=c.genesis.model_dump(mode="json"),
        actor_subject="otm-worker:oci-onboarding",
        actor_snapshot={"kind": "worker", "subject": "oci-onboarding"},
    )
    c.event["data_hash"] = canonical_hash(c.event["data"])
    c.connection = Mock(execute=Mock(return_value=result(c.event)))
    return c


# A matching display name or mutable hash cannot replace the exact immutable worker source.
@pytest.mark.parametrize("damage", [None, "hash", "actor", "snapshot", "operation", "workspace"])
def test_management_genesis_requires_exact_worker_provenance(monkeypatch, damage):
    c = management_case(monkeypatch)
    workspace, identifier = c.request.workspace_id, c.request.operation_id
    if damage == "hash":
        c.event["data_hash"] = "0" * 64
    elif damage == "actor":
        c.event["actor_subject"] = "actor:synthetic"
    elif damage == "snapshot":
        c.event["actor_snapshot"] = {"kind": "worker", "subject": "other"}
    elif damage == "operation":
        identifier = uuid4()
    elif damage == "workspace":
        workspace = "other-workspace"
    if damage is None:
        assert read_management_genesis(c.connection, workspace, identifier, uuid4()) == c.genesis
    else:
        with pytest.raises(ValueError, match="SOURCE_CHANGED"):
            read_management_genesis(c.connection, workspace, identifier, uuid4())


# Structural validation rejects cross-account custody and credential/operation reassignment.
@pytest.mark.parametrize(
    "damage", ["operation", "password", "signer", "subject", "revision", "events"]
)
def test_management_originals_cannot_be_rebound(monkeypatch, damage):
    c = management_case(monkeypatch)
    proof = c.genesis
    if damage == "operation":
        proof = proof.model_copy(update={"operation_id": uuid4()})
    elif damage == "password":
        proof = proof.model_copy(
            update={
                "recovery_input": c.recovery_input.model_copy(
                    update={
                        "material_digest": "0" * 64,
                    }
                )
            }
        )
    elif damage == "signer":
        proof = proof.model_copy(
            update={
                "required_users": proof.required_users.model_copy(
                    update={
                        "automation": proof.required_users.automation.model_copy(
                            update={"user_name": "other"}
                        )
                    }
                )
            }
        )
    elif damage == "subject":
        proof = proof.model_copy(
            update={
                "recovery": proof.recovery.model_copy(
                    update={
                        "subject": proof.recovery.subject.model_copy(update={"scim_id": "f" * 32})
                    }
                )
            }
        )
    elif damage == "revision":
        proof = proof.model_copy(
            update={"recovery": proof.recovery.model_copy(update={"revision": None})}
        )
    else:
        proof = proof.model_copy(update={"source_event_ids": (proof.source_event_ids[0],) * 2})
    with pytest.raises(ValueError):
        OciManagementGenesis.model_validate_json(proof.model_dump_json())


# Stable canonical bindings distinguish purposes without renewing credential IDs or source clocks.
def test_management_targets_keep_original_subjects_and_identifiers(monkeypatch):
    c = management_case(monkeypatch)
    for purpose in ("automation", "recovery"):
        target = management_target(c.genesis, purpose)
        original = getattr(c.genesis.required_users, purpose)
        assert target.provider_ocid == original.provider_ocid
        assert target.subject_binding_id == management_identifiers(c.genesis.operation_id)[purpose]
        assert target.tenancy_id == c.genesis.tenancy_id


# Genesis authenticates every required setup source, including each pinned baseline object. A single
# unverified/uncertain projection blocks registration rather than inferring readiness from names.
@pytest.mark.parametrize("damage", [None, "missing", "state", "effect", "proof"])
def test_management_sources_require_complete_verified_worker_receipts(monkeypatch, damage):
    from types import SimpleNamespace as NS

    from test_management_registration_oci import registration_case

    from otm.tenancies.management_oci import management_setup_sources

    c = registration_case(monkeypatch)
    genesis = c.original.genesis
    keys = ("policy", "quota", "budget")
    baseline = Mock()
    baseline.keys.return_value = keys
    monkeypatch.setattr(
        "otm.tenancies.management_oci.ChildBaselineWriter", Mock(return_value=baseline)
    )
    monkeypatch.setattr(
        "otm.tenancies.management_oci.OciAutomationSigner",
        Mock(return_value=NS(selection=Mock(return_value=(genesis.signer, Mock())))),
    )
    receipts = {
        "oci:user:automation": genesis.signer.subject,
        "oci:user:recovery": genesis.recovery.subject,
        "oci:set_recovery_password": genesis.recovery,
    }
    steps = NS(authority=c.worker, workspace=c.worker.workspace)
    count = []

    # Each lookup has its own immutable event pointer; the real kernel separately validates bytes.
    def step(connection, identifier, key):
        count.append(key)
        if damage == "missing" and key == "oci:user:owner":
            return None
        return dict(
            step_key=key,
            state="running" if damage == "state" else "verified",
            effect_knowledge="unknown" if damage == "effect" else "known",
            evidence_event_id=uuid4(),
        )

    steps._step = step
    steps.evidence = lambda connection, row: NS(
        safe_code="OCI_SETUP_UNCERTAIN" if damage == "proof" else "OCI_SETUP_VERIFIED",
        receipt=receipts.get(row["step_key"], Mock()),
        plan=NS(inputs=NS(user=genesis.recovery_input)),
    )
    steps.authorize = Mock()
    if damage:
        with pytest.raises(ValueError, match="INCOMPLETE"):
            management_setup_sources(steps, c.connection, c.row)
    else:
        result = management_setup_sources(steps, c.connection, c.row)
        assert result[1] == genesis.signer and result[2] == genesis.required_users
        assert result[3:5] == (genesis.recovery, genesis.recovery_input)
        assert len(result[-1]) == len(count) == 15
        assert all("baseline:" + canonical_hash(key) in count[-3 + i] for i, key in enumerate(keys))
        assert steps.authorize.call_count == 15


# A later check uses only the registered, exact setup receipt and its authenticated actor.
@pytest.mark.parametrize(
    "damage",
    [
        None,
        "replacement",
        "foreign_replacement",
        "digest",
        "actor",
        "assignment",
        "missing",
        "promoted",
        "broken_graph",
    ],
)
def test_registered_baseline_receipts_use_sealed_setup(damage, monkeypatch):
    from test_onboarding_baseline_oci import baseline_case, binding

    from otm.tenancies.management_oci import registered_baseline_receipts
    from otm.tenancies.setup_oci_contracts import ChildSetupEvidence, ChildSetupPlan
    from otm.tenancies.setup_oci_inputs import ChildBaselineInput

    c, baseline = management_case(monkeypatch), baseline_case()
    scope = baseline.scope.model_copy(
        update={
            "tenancy_ocid": c.scope.tenancy_ocid,
            "parent_tenancy_ocid": c.scope.parent_tenancy_ocid,
        }
    )
    inputs = ChildBaselineInput(
        scope=scope, baseline=baseline.writer.baseline, logical_key="policy"
    )
    plan = ChildSetupPlan(
        step_key="oci:baseline:" + canonical_hash("policy"),
        scope=c.scope,
        input_hash=canonical_hash(inputs.model_dump(mode="json")),
        inputs=inputs,
        baseline_id=inputs.baseline.id,
    )
    receipt = binding(baseline, "policy").model_copy(update={"tenancy_ocid": scope.tenancy_ocid})
    evidence = ChildSetupEvidence(
        safe_code="OCI_SETUP_VERIFIED",
        operation_id=c.genesis.operation_id,
        attempt_id=uuid4(),
        operation_revision=1,
        plan=plan,
        receipt=receipt,
    )
    data = evidence.model_dump(mode="json")
    row = {
        "data": data,
        "data_hash": canonical_hash(data) if damage != "digest" else "0" * 64,
        "actor_subject": "otm-worker:oci-onboarding" if damage != "actor" else "foreign",
        "actor_snapshot": {"kind": "worker", "subject": "oci-onboarding"},
    }
    c.connection.execute.return_value.mappings.return_value = [] if damage == "missing" else [row]
    replacement = receipt.model_copy(
        update={
            "object_ocid": "ocid1.policy.oc1..replacement",
            **(
                {"tenancy_ocid": scope.parent_tenancy_ocid}
                if damage == "foreign_replacement"
                else {}
            ),
        }
    )
    c.connection.scalar.return_value = (
        {"oci_replacements": {"policy": replacement.model_dump(mode="json")}}
        if damage in {"replacement", "foreign_replacement"}
        else None
    )
    assigned = inputs.baseline.id if damage != "assignment" else uuid4()
    if damage in {"promoted", "broken_graph"}:
        from otm.providers.onboarding_baseline_oci import ChildBaselineWriter

        successor_baseline = inputs.baseline.model_copy(update={"id": uuid4()})
        scope = scope.model_copy(update={"ownership_baseline_id": inputs.baseline.id})
        writer = ChildBaselineWriter(scope, successor_baseline, None, None, None, None)
        promoted = writer.assignment_bindings(
            {
                key: binding(baseline, key).model_copy(update={"tenancy_ocid": scope.tenancy_ocid})
                for key in baseline.writer.keys()
            }
        )
        if damage == "broken_graph":
            promoted["default:Environment"] = promoted["default:Environment"].model_copy(
                update={"parent_ocid": "ocid1.tagdefinition.oc1..other"}
            )
        c.connection.scalar.return_value = {
            "oci_assignment": {
                "baseline_id": str(successor_baseline.id),
                "bindings": {key: value.model_dump(mode="json") for key, value in promoted.items()},
            }
        }
        monkeypatch.setattr(
            "otm.tenancies.management_oci.published_baseline", Mock(return_value=successor_baseline)
        )
        if damage == "broken_graph":
            with pytest.raises(ValueError, match="OCI_BASELINE_REPLACEMENT_CHANGED"):
                registered_baseline_receipts(c.connection, c.genesis, successor_baseline.id)
        else:
            assert registered_baseline_receipts(c.connection, c.genesis, successor_baseline.id) == (
                scope,
                successor_baseline,
                tuple(promoted.values()),
            )
        return
    if damage in {None, "replacement"}:
        assert registered_baseline_receipts(c.connection, c.genesis, assigned) == (
            scope,
            inputs.baseline,
            (replacement if damage == "replacement" else receipt,),
        )
    else:
        with pytest.raises(ValueError, match="OCI_BASELINE_(SOURCE|REPLACEMENT)_"):
            registered_baseline_receipts(c.connection, c.genesis, assigned)
