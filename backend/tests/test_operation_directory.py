"""Closed operation reads, coherent snapshots and HTTP scope/error guards without a database."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from test_admission_service import NOW, admission
from test_auth_http import ORIGIN, cookie
from test_configuration_updates import update_case
from test_sessions import session_case

from otm.app import create_app
from otm.auth.http import BrowserSettings
from otm.operations.contracts import InspectionIntent, IntentEventData, canonical_hash
from otm.operations.execution_contracts import InspectionOutcome
from otm.operations.views import (
    OperationDetail,
    OperationDirectory,
    OperationQuery,
    OperationSummary,
)
from otm.storage.operation_directory import SqlOperationDirectory

__all__ = ["session_case", "admission", "update_case"]


# Reuse the actual closed admission models rather than inventing a competing read fixture format.
@pytest.fixture
def directory_case(admission):
    event = IntentEventData(
        intent=InspectionIntent(
            contract_version="inspect-import-1",
            kind="inspect_import",
            workspace_id=admission.request.workspace_id,
            policy_revision=admission.policy.policy_revision,
            access_binding_id=admission.policy.access_binding_id,
            target={
                "organization_id": admission.policy.organization_id,
                "parent_tenancy_ocid": admission.policy.parent_tenancy_ocid,
                "tenancy_ocid": admission.request.tenancy_ocid,
            },
        ),
        actor=admission.actor,
    )
    data = event.model_dump(mode="json")
    row = dict(
        id=uuid4(),
        workspace_id=event.intent.workspace_id,
        kind="inspect_import",
        state="queued",
        stage="inspect_target",
        current_intent_revision=1,
        initiating_actor_subject=admission.actor.key,
        intent_data=data,
        intent_hash=canonical_hash(data),
        accepted_at=NOW,
        updated_at=NOW,
        completed_at=None,
    )
    connection = MagicMock()
    engine = Mock(
        connect=Mock(
            return_value=SimpleNamespace(
                execution_options=Mock(return_value=nullcontext(connection))
            )
        )
    )
    connection.begin.return_value = nullcontext()
    store = SqlOperationDirectory(engine)
    return SimpleNamespace(row=row, data=data, connection=connection, store=store)


# Page counts, literal searches and typed output share a read-only repeatable snapshot.
@pytest.mark.parametrize("direction,search,state", [("asc", "", ""), ("desc", "%_", "queued")])
def test_directory_query_and_public_fields(directory_case, direction, search, state):
    c = directory_case
    c.connection.scalar.return_value = 1
    c.connection.execute.return_value.mappings.return_value.all.return_value = [c.row]
    result = c.store.directory(
        c.row["workspace_id"],
        OperationQuery(page=100, direction=direction, query=search, state=state),
    )
    assert result.total == 1 and result.page == result.pages == 1
    assert result.items[0].target_tenancy_ocid == c.data["intent"]["target"]["tenancy_ocid"]
    assert result.items[0].provider_mode == "simulated"
    assert "binding" not in result.model_dump_json() and "subject" not in result.model_dump_json()
    c.connection.exec_driver_sql.assert_called_once_with("SET TRANSACTION READ ONLY")
    query = c.connection.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert "workspace_id" in str(query) and "LIMIT" in str(query)
    if search:
        assert "/%/_" in query.params.values() and "ESCAPE" in str(query)


# Missing or foreign detail rows remain indistinguishable and perform no step/history query.
def test_missing_operation_detail(directory_case):
    c = directory_case
    c.connection.execute.return_value.mappings.return_value.one_or_none.return_value = None
    assert c.store.detail(c.row["workspace_id"], uuid4()) is None
    assert c.connection.execute.call_count == 1


# Bound visible history independently of audit retention; show current-intent steps only.
@pytest.mark.parametrize("history_size", [1, 51])
def test_detail_snapshot_and_bounded_history(directory_case, history_size):
    c = directory_case
    c.connection.execute.return_value.mappings.return_value.one_or_none.return_value = c.row
    outcome = InspectionOutcome(
        intent_event_id=uuid4(), context=None, safe_code="DISPATCH_NOT_AUTHORIZED", result=None
    )
    data = outcome.model_dump(mode="json")
    step = dict(
        command_kind="inspect_tenancy",
        step_key="inspect_target",
        state="needs_attention",
        attempt_number=1,
        verified_at=None,
        last_outcome=data,
    )
    event = dict(
        id=uuid4(), kind="inspection_outcome", at=NOW, data=data, data_hash=canonical_hash(data)
    )
    c.connection.execute.return_value.mappings.return_value.all.side_effect = [
        [step],
        [event] * history_size,
    ]
    result = c.store.detail(c.row["workspace_id"], c.row["id"])
    assert result.steps[0].safe_code == "DISPATCH_NOT_AUTHORIZED"
    assert len(result.events) == min(history_size, 50) and result.events_limited == (
        history_size > 50
    )
    assert result.events_before == (event["id"] if history_size > 50 else None)
    assert "last_outcome" not in result.model_dump_json()
    assert "intent_revision" in str(c.connection.execute.call_args_list[1].args[0])
    assert c.store.step({**step, "last_outcome": None}).safe_code is None
    assert (
        c.store.event(
            dict(kind="operation_intent", at=NOW, data=c.data, data_hash=canonical_hash(c.data))
        ).safe_code
        is None
    )
    with pytest.raises(ValueError, match="INVALID_OPERATION_EVIDENCE"):
        c.store.event({**event, "data_hash": "0" * 64})


# Older history is bounded by a cursor in the same operation and workspace.
@pytest.mark.parametrize("found", [True, False])
def test_detail_history_cursor(directory_case, found):
    from types import SimpleNamespace

    c = directory_case
    marker = uuid4()
    execute = c.connection.execute.return_value
    execute.mappings.return_value.one_or_none.return_value = c.row
    execute.one_or_none.return_value = SimpleNamespace(at=NOW, id=marker) if found else None
    execute.mappings.return_value.all.side_effect = [[], []]
    result = c.store.detail(c.row["workspace_id"], c.row["id"], before_event=marker)
    cursor_sql = str(c.connection.execute.call_args_list[2].args[0])
    assert all(
        column in cursor_sql for column in ("workspace_id", "operation_id", "audit_event.id")
    )
    if found:
        assert result.events == [] and result.events_before is None
        page_sql = str(c.connection.execute.call_args_list[3].args[0])
        assert "(public.audit_event.at, public.audit_event.id) <" in page_sql
        assert "LIMIT" in page_sql
    else:
        assert result is None
        assert c.connection.execute.call_count == 3


# Integrity and scope mismatches are unavailable evidence rather than plausible displayed targets.
@pytest.mark.parametrize("damage", ["hash", "workspace", "actor"])
def test_corrupt_summary_rejected(directory_case, damage):
    c = directory_case
    row = dict(c.row)
    row[
        {"hash": "intent_hash", "workspace": "workspace_id", "actor": "initiating_actor_subject"}[
            damage
        ]
    ] = "wrong"
    with pytest.raises(ValueError, match="INVALID_OPERATION_EVIDENCE"):
        c.store.summary(row)


# Fixed HTTP errors and session-selected workspace protect both reads and guessed operation IDs.
def test_operation_http_boundaries(session_case, directory_case):
    store = Mock()
    summary = directory_case.store.summary(directory_case.row)
    store.directory.return_value = OperationDirectory(
        items=[summary], total=1, page=1, page_size=10, pages=1
    )
    store.detail.return_value = OperationDetail(
        operation=summary, steps=[], events=[], events_limited=False
    )
    app = create_app(session_case.service, BrowserSettings(public_origin=ORIGIN), operations=store)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/operations").status_code == 401
        headers = cookie(session_case)
        response = client.get("/api/operations?workspace_id=foreign", headers=headers)
        assert response.status_code == 200
        assert store.directory.call_args.args[0] == session_case.session.workspace_id
        for query in (
            "page=0",
            "page_size=7",
            "query=" + "x" * 129,
            "sort=drop",
            "state=made_up",
            "kind=made_up",
            "kind=signing_key%27%20OR%201=1",
        ):
            assert client.get("/api/operations?" + query, headers=headers).status_code == 400
        assert client.get("/api/operations?kind=signing_key", headers=headers).status_code == 200
        assert store.directory.call_args.args[1].kind == "signing_key"
        identifier = uuid4()
        assert client.get(f"/api/operations/{identifier}", headers=headers).status_code == 200
        assert store.detail.call_args.args == (
            session_case.session.workspace_id,
            identifier,
            session_case.service.authenticate(session_case.handle).actor.key,
        )
        store.detail.return_value = None
        assert client.get(f"/api/operations/{identifier}", headers=headers).status_code == 404
        store.detail.side_effect = RuntimeError("private query")
        store.directory.side_effect = RuntimeError("private query")
        for path in ("/api/operations", f"/api/operations/{identifier}"):
            response = client.get(path, headers=headers)
            assert response.status_code == 503 and "private" not in response.text
        assert (
            client.post(
                "/api/operations",
                headers={**headers, "origin": ORIGIN, "x-otm-request": "1"},
                json={},
            ).status_code
            == 405
        )
    with pytest.raises(ValueError, match="ADMINISTRATION_UI_REQUIRES_SESSION_BOUNDARY"):
        create_app(operations=store)


# Attention is workspace-wide and independent of search/state/paging rather than a filtered total.
def test_attention_count_has_independent_scoped_predicate(directory_case):
    c = directory_case
    c.connection.scalar.side_effect = [3, 0]
    c.connection.execute.return_value.mappings.return_value.all.return_value = []
    result = c.store.directory(
        c.row["workspace_id"], OperationQuery(state="succeeded", query="missing")
    )
    assert result.attention_count == 3 and result.total == 0
    predicate = c.connection.scalar.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    assert c.row["workspace_id"] in predicate.params.values()
    assert ["waiting", "needs_attention"] in predicate.params.values()
    assert "organization_action" in predicate.params.values()
    assert "oci_qualification" in predicate.params.values()
    assert ["onboarding_handoff", "onboarding_review"] in predicate.params.values()
    assert "pending_operation_id" in str(predicate) and "EXISTS" in str(predicate)
    assert "missing" not in predicate.params.values()


# Historical sections use recorded outcomes; absent legacy checks remain unchecked.
@pytest.mark.parametrize("extended", [False, True])
def test_required_user_event_sections(directory_case, extended):
    from test_user_presence_check_units import case

    from otm.providers.administrator_access import AdministratorCheck, AdministratorResult
    from otm.providers.recovery_console import RecoveryConsoleCheck, RecoveryConsoleResult
    from otm.tenancies.presence_contracts import PresenceCheckEvidence

    c = case()
    evidence = c.evidence
    if extended:
        assignment = AdministratorCheck(
            context=c.results[0].context,
            target=c.results[0].target,
            checked_at=evidence.checked_at,
            result=AdministratorResult(group="missing", domain_role="verified"),
        )
        policy = RecoveryConsoleCheck(
            context=c.results[1].context,
            target=c.results[1].target,
            checked_at=evidence.checked_at,
            result=RecoveryConsoleResult(
                state="unknown",
                mfa_exemption="unknown",
                network_boundary="unknown",
                desired_fingerprint="a" * 64,
                safe_code="RECOVERY_CONSOLE_UNVERIFIED",
            ),
        )
        evidence = PresenceCheckEvidence.model_validate(
            evidence.model_copy(
                update={
                    "administrator_access": assignment,
                    "recovery_administrator_access": assignment.model_copy(
                        update={"context": c.results[1].context, "target": c.results[1].target}
                    ),
                    "recovery_console": policy,
                }
            ).model_dump()
        )
    data = evidence.model_dump(mode="json")
    row = dict(
        kind="required_user_check_outcome", at=NOW, data=data, data_hash=canonical_hash(data)
    )
    result = directory_case.store.event(row)
    assert [section.anchor for section in result.user_checks] == [
        "automation-presence",
        "automation-assignment",
        "recovery-presence",
        "recovery-assignment",
        "recovery-policy",
    ]
    assert result.user_checks[0].facts[0].state == "present"
    assert result.user_checks[1].facts[0].state == ("missing" if extended else "not_checked")
    assert result.user_checks[-1].facts[0].state == ("unknown" if extended else "not_checked")
    assert result.user_checks[-1].checked_at == (evidence.checked_at if extended else None)
    assert "context" not in result.model_dump_json() and "binding" not in result.model_dump_json()
    with pytest.raises(ValueError, match="INVALID_OPERATION_EVIDENCE"):
        directory_case.store.event({**row, "data_hash": "0" * 64})


# Kind predicates use bound values on both page and total while attention stays workspace-wide.
@pytest.mark.parametrize("kind", list(OperationSummary.model_fields["kind"].annotation.__args__))
def test_kind_filter_is_bound_and_does_not_narrow_attention(directory_case, kind):
    c = directory_case
    c.connection.scalar.side_effect = [4, 0]
    c.connection.execute.return_value.mappings.return_value.all.return_value = []
    result = c.store.directory(c.row["workspace_id"], OperationQuery(kind=kind))
    assert result.total == 0 and result.attention_count == 4
    page = c.connection.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    count = c.connection.scalar.call_args_list[1].args[0].compile(dialect=postgresql.dialect())
    attention = c.connection.scalar.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    for statement in (page, count):
        assert kind in statement.params.values()
        assert "otm_operation.kind =" in str(statement)
    c.connection.scalar.side_effect = [4, 0]
    c.connection.scalar.reset_mock()
    c.store.directory(c.row["workspace_id"], OperationQuery())
    unfiltered = c.connection.scalar.call_args_list[0].args[0].compile(dialect=postgresql.dialect())
    assert str(attention) == str(unfiltered) and attention.params == unfiltered.params


# Unsupported historical formats cannot break detail reads or contribute trusted outcome claims.
@pytest.mark.parametrize("version", ["oci-operator-recovery-1", "oci-future-9"])
def test_unknown_onboarding_event_is_generic_and_redacted(directory_case, version):
    data = {
        "contract_version": version,
        "safe_code": "UNTRUSTED_SUCCESS",
        "previous_attempt_id": str(uuid4()),
        "rejection_event_digest": "a" * 64,
        "private_payload": "synthetic-private",
    }
    row = dict(
        actor_subject="otm-worker:oci-onboarding",
        actor_snapshot={"kind": "worker", "subject": "oci-onboarding"},
        kind="onboarding_outcome",
        contract_version=version,
        at=NOW,
        data=data,
        data_hash=canonical_hash(data),
    )
    event = directory_case.store.event(row)
    assert event.safe_code is None and event.summary == "Historical onboarding record"
    assert "synthetic-private" not in event.model_dump_json()
    assert "previous_attempt_id" not in event.model_dump_json()
    with pytest.raises(ValueError):
        directory_case.store.event({**row, "data_hash": "bad"})
    with pytest.raises(ValueError):
        directory_case.store.event({**row, "actor_subject": "otm-worker:organization"})


# The exact qualified legacy operation becomes actionable; other engineering holds retain their
# neutral projection, and this display binding cannot authorize an onboarding command.
@pytest.mark.parametrize("qualified", [False, True])
def test_qualified_finalization_status_and_count_use_same_operation(directory_case, qualified):
    from test_creation_dispatch import creation_case

    c = directory_case
    source = creation_case()
    data = IntentEventData(intent=source.intent, actor=source.actor).model_dump(mode="json")
    c.row.update(
        workspace_id=source.intent.workspace_id,
        initiating_actor_subject=source.actor.key,
        intent_data=data,
        intent_hash=canonical_hash(data),
        state="needs_attention",
        kind="organization_action",
        wait_reason="oci_pilot",
        stage="Verify child recovery before retiring temporary access",
    )
    ready = (c.row["id"],) if qualified else ()
    c.store.finalization_review = Mock(return_value=ready)
    summary = c.store.summary(c.row, ready)
    assert summary.stage == (
        "Review finalization and retire temporary access" if qualified else c.row["stage"]
    )
    c.connection.scalar.return_value = 1
    c.connection.execute.return_value.mappings.return_value.all.return_value = [c.row]
    result = c.store.directory(c.row["workspace_id"], OperationQuery())
    assert result.attention_count == (2 if qualified else 1)
    c.store.finalization_review.assert_called_once()


# Project OCI override attempt history and retain needs-attention status for held work.
@pytest.mark.parametrize(
    "state,code,resumes,shown",
    [
        ("failed", "CONFIGURATION_REJECTED", 0, "failed"),
        ("needs_attention", "CONFIGURATION_REJECTED", 0, "needs_attention"),
        ("needs_attention", "CONFIGURATION_UNVERIFIED", 1, "needs_attention"),
    ],
)
def test_oci_override_step_reports_attempts_and_terminal_rejection(
    directory_case, update_case, state, code, resumes, shown
):
    from otm.configuration.override_contracts import TenancyConfiguration
    from otm.configuration.rollout_contracts import ConfigurationOutcome

    c, u = directory_case, update_case
    baseline = u.baseline.model_copy(update={"publication_mode": "oci"})
    accepted = TenancyConfiguration(
        id=uuid4(),
        tenancy_id=u.target.tenancy_id,
        baseline_version_id=baseline.id,
        revision_number=1,
        previous_id=None,
        operation_id=u.operation["id"],
        created_by=u.actor.actor.key,
        created_at=NOW,
        effective_hash="a" * 64,
    )
    target = u.target.model_copy(
        update={
            "source_baseline_id": baseline.id,
            "configuration": accepted,
        }
    )
    intent = u.intent.model_copy(
        update={
            "change_kind": "override_change",
            "baseline": baseline,
            "targets": (target,),
        }
    )
    data = IntentEventData(intent=intent, actor=u.actor.actor).model_dump(mode="json")
    row = {
        **u.operation,
        "kind": "configuration_update",
        "state": state,
        "stage": "Override",
        "current_intent_revision": 1,
        "intent_data": data,
        "intent_hash": canonical_hash(data),
        "updated_at": NOW,
        "completed_at": NOW if state == "failed" else None,
    }
    step = dict(
        command_kind="configuration_update",
        step_key=f"configuration:{target.tenancy_id}",
        state="needs_attention",
        attempt_number=2 + resumes,
        verified_at=None,
        last_outcome=ConfigurationOutcome(
            tenancy_id=target.tenancy_id,
            baseline_id=baseline.id,
            configuration_id=accepted.id,
            safe_code=code,
            verified_at=None,
        ).model_dump(mode="json"),
    )
    c.connection.execute.return_value.mappings.return_value.one_or_none.return_value = row
    c.connection.execute.return_value.mappings.return_value.all.side_effect = [[step], []]
    c.connection.scalar.return_value = resumes

    detail = c.store.detail(row["workspace_id"], row["id"])
    assert detail.steps[0].state == shown
    assert detail.steps[0].attempt_number == 1 + resumes
    query = c.connection.scalar.call_args.args[0].compile(dialect=postgresql.dialect())
    assert set(query.params.values()) == {row["workspace_id"], row["id"], "configuration_retry"}


# A committed OCI transfer displays its registered child name, not its outgoing person's name.
@pytest.mark.parametrize("registered_name", ["Synthetic shared child", None])
def test_oci_owner_transfer_shows_exact_target_tenancy(directory_case, registered_name):
    from otm.tenancies.contracts import FrozenAssociation, LifecycleTarget, OrganizationIntent

    case = directory_case
    child_id, member_id, old_person, new_person = (uuid4() for _ in range(4))
    child_ocid = "ocid1.tenancy.oc1..syntheticchild"
    parent_ocid = "ocid1.tenancy.oc1..syntheticparent"
    original = IntentEventData.model_validate_json(json.dumps(case.data))
    intent = OrganizationIntent(
        oci_owner_transfer="owner-transfer-1",
        action="transfer_owner",
        workspace_id=case.row["workspace_id"],
        policy_revision=uuid4(),
        administrator_id=uuid4(),
        authorization_revision=uuid4(),
        organization_id="synthetic-org",
        parent_tenancy_ocid=parent_ocid,
        target=LifecycleTarget(
            tenancy_ocid=child_ocid, person_id=old_person, display_name="Outgoing synthetic owner"
        ),
        pending_tenancy_id=child_id,
        pending_association_id=member_id,
        tenancy_kind="shared",
        home_region="us-ashburn-1",
        person_was_absent=False,
        person_was_manager=False,
        associations=(
            FrozenAssociation(
                id=member_id,
                tenancy_id=child_id,
                tenancy_revision=1,
                role="owner",
                action="transfer",
                former_owner_disposition="remove",
                tenancy_ocid=child_ocid,
                parent_tenancy_ocid=parent_ocid,
                person_id=old_person,
                recipient_person_id=new_person,
                recipient_association_id=uuid4(),
                recipient_retained_owner=True,
                recipient_display_name="Replacement synthetic owner",
                recipient_user_ocid="ocid1.user.oc1..syntheticrecipient",
                recipient_domain_ocid="ocid1.domain.oc1..syntheticdefault",
                recipient_scim_id="a" * 32,
                user_ocid="ocid1.user.oc1..syntheticformer",
                new_association_id=uuid4(),
                owner_administration_required=True,
            ),
        ),
    )
    data = IntentEventData(intent=intent, actor=original.actor).model_dump(mode="json")
    summary = case.store.summary(
        {
            **case.row,
            "kind": "organization_action",
            "intent_data": data,
            "intent_hash": canonical_hash(data),
            "registered_tenancy_name": registered_name,
        }
    )
    assert summary.target_label == registered_name
    assert summary.target_tenancy_ocid == child_ocid
    assert summary.provider_mode == "oci" and summary.title == "Transfer tenancy ownership"
