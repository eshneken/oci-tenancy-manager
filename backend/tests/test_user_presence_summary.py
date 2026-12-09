"""Inventory summaries preserve exact evidence and a fixed, scoped five-query read budget."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from test_required_user_presence import NOW
from test_user_presence_check_units import case

from otm.operations.contracts import canonical_hash
from otm.providers.automation_keys import AutomationKeyCheck
from otm.tenancies.presence_contracts import (
    AdministratorAccessView,
    RequiredUsersSummary,
    UserPresenceView,
)
from otm.tenancies.presence_summary import (
    automation_attention,
    automation_key_issue,
    summaries,
    summarize,
    tenancy_access_attention,
)


# Mixed outcomes retain each subject; only fresh complete positives can produce a green summary.
@pytest.mark.parametrize(
    "a,b,stale,expected",
    [
        ("present", "present", False, "present"),
        ("present", "missing", False, "missing"),
        ("missing", "unknown", False, "missing"),
        ("present", "unknown", False, "unavailable"),
        ("present", "present", True, "stale"),
        ("missing", "missing", True, "missing"),
        ("not_checked", "present", False, "not_checked"),
        ("unknown", "not_checked", False, "unavailable"),
    ],
)
def test_mixed_summary_precedence(a, b, stale, expected):
    views = {
        "automation": UserPresenceView(state=a, stale=stale, checked_at=NOW, operation_id=uuid4()),
        "recovery": UserPresenceView(state=b, checked_at=NOW, operation_id=uuid4()),
    }
    view = summarize(views, True)
    assert view.state == expected and view.checking
    assert view.automation == views["automation"] and view.recovery == views["recovery"]
    assert summarize({}).state == "not_checked"


# Real SQL statement construction is retained while independent rows isolate evidence failures.
def rows(value):
    result = MagicMock()
    result.mappings.return_value.__iter__.return_value = iter(value)
    result.mappings.return_value.all.return_value = value
    return result


# The same latest-evidence decoder handles list and detail; corrupt proof never falls back green.
@pytest.mark.parametrize(
    "mode",
    [
        "present",
        "pending",
        "stale",
        "changed",
        "corrupt",
        "missing_event",
        "bad_pending",
        "duplicate_connection",
        "unbound",
        "empty",
        "inactive",
        "provider",
    ],
)
def test_scoped_batch_projection(mode):
    c = case()
    latest = {**c.check, "data": c.payload, "data_hash": c.evidence.model_dump_json()}
    from otm.operations.contracts import canonical_hash

    latest["data_hash"] = canonical_hash(c.payload)
    snapshot = c.snapshot
    child = {**c.child, "workspace_id": c.row["workspace_id"]}
    pending = []
    if mode == "pending":
        pending = [{**c.row, "presence_tenancy_id": child["id"]}]
    if mode == "bad_pending":
        pending = [{**c.row, "presence_tenancy_id": child["id"], "intent_hash": "0" * 64}]
    if mode == "stale":
        c.clock.return_value += timedelta(hours=24)
    if mode == "changed":
        snapshot = snapshot.model_copy(update={"tenancy_revision": 9})
    if mode == "unbound":
        snapshot = None
    if mode == "provider":
        c.service.policy = None
        snapshot = None
    if mode == "inactive":
        child["status"] = "terminated"
    if mode == "corrupt":
        latest["data_hash"] = "0" * 64
    if mode == "missing_event":
        latest["data"] = None
    current = [{"tenancy_id": child["id"]}]
    if mode == "duplicate_connection":
        current *= 2
    c.connection.execute.side_effect = [
        rows(current),
        rows([]),
        rows([] if mode == "empty" else [latest]),
        rows(pending),
        rows([]),
    ]
    with patch("otm.tenancies.presence_summary.bound_snapshot", return_value=snapshot):
        result = summaries(c.service, c.connection, c.row["workspace_id"], (child,))
    if mode == "inactive":
        assert result == {} and not c.connection.execute.called
        return
    view = result[child["id"]]
    expected = (
        "unavailable"
        if mode in {"corrupt", "missing_event", "bad_pending", "duplicate_connection"}
        else "stale"
        if mode == "stale"
        else "not_checked"
        if mode in {"unbound", "provider", "empty"}
        else "present"
    )
    assert view.state == expected and view.checking == (mode == "pending")
    assert c.connection.execute.call_count == 5
    for call in c.connection.execute.call_args_list:
        parameters = call.args[0].compile().params
        assert c.row["workspace_id"] in parameters.values()
        assert any(
            child["id"] in value
            for value in parameters.values()
            if isinstance(value, (list, tuple))
        )


# Page size changes row data, never the number of queries or the authorized ID predicate.
@pytest.mark.parametrize("count", [1, 10, 50])
def test_fixed_query_budget(count):
    c = case()
    children = tuple(
        {**c.child, "id": uuid4(), "workspace_id": c.row["workspace_id"]} for _ in range(count)
    )
    c.connection.execute.side_effect = [rows([]) for _ in range(5)]
    result = summaries(c.service, c.connection, c.row["workspace_id"], children)
    assert len(result) == count and c.connection.execute.call_count == 5
    assert all(v.state == "not_checked" for v in result.values())


# The navigation filter only proposes candidates; the current scoped view owns classification.
def test_navigation_count_qualifies_candidates_before_counting():
    c = case()
    c.service.provider_mode = "oci"
    child = {**c.child, "workspace_id": c.row["workspace_id"]}
    c.connection.execute.return_value = rows([child])
    qualified = {
        uuid4(): RequiredUsersSummary.model_construct(
            recovery_console=SimpleNamespace(state=policy),
            recovery=SimpleNamespace(state=presence, stale=stale),
            recovery_administrator_access=SimpleNamespace(
                group=group, domain_role=role, stale=stale
            ),
        )
        for policy, presence, group, role, stale in (
            ("drift", "present", "missing", "missing", False),
            ("verified", "present", "missing", "verified", False),
            ("verified", "present", "verified", "missing", False),
            ("unknown", "missing", "unknown", "unknown", False),
            ("stale", "missing", "missing", "missing", True),
            ("unknown", "unknown", "unknown", "unknown", False),
        )
    }
    with patch("otm.tenancies.presence_summary.summaries", return_value=qualified) as project:
        count = tenancy_access_attention(c.service, c.connection, child["workspace_id"])
    assert (count.recovery_policy_drift_count, count.recovery_access_issue_count) == (1, 4)
    assert count.access_issue_count == 4
    assert tuple(project.call_args.args[-1]) == (child,)
    params = c.connection.execute.call_args.args[0].compile().params.values()
    assert child["workspace_id"] in params and "oci" in params and "drift" in params


# The OCI dashboard uses one bounded signing-head query and invalidates older inventory.
@pytest.mark.parametrize("changed", [False, True])
def test_live_page_signing_warning_uses_current_inventory(changed):
    c = case()
    c.service.provider_mode = "oci"
    child = {**c.child, "workspace_id": c.row["workspace_id"]}
    subject = c.evidence.results[0]
    keys = AutomationKeyCheck(
        context=subject.context,
        target=subject.target,
        checked_at=c.evidence.checked_at,
        state="known",
        keys=(),
    )
    payload = c.evidence.model_copy(update={"automation_keys": keys}).model_dump(mode="json")
    latest = {**c.check, "data": payload, "data_hash": canonical_hash(payload)}
    signing = MagicMock()
    signing.all.return_value = (
        [(child["id"], c.evidence.checked_at + timedelta(seconds=1))] if changed else []
    )
    c.connection.execute.side_effect = [
        rows([{"tenancy_id": child["id"]}]),
        rows([]),
        rows([latest]),
        signing,
        rows([]),
        rows([]),
    ]
    with patch("otm.tenancies.presence_summary.bound_snapshot", return_value=c.snapshot):
        result = summaries(c.service, c.connection, c.row["workspace_id"], (child,))
    assert result[child["id"]].automation_key_issue == ("stale" if changed else "no_active")
    assert c.connection.execute.call_count == 6
    query = c.connection.execute.call_args_list[3].args[0].compile()
    assert c.row["workspace_id"] in query.params.values()
    assert [child["id"]] in query.params.values()


# Never confuse denied inventory or unknown records with a positive finding of no active key.
@pytest.mark.parametrize(
    "state,key_state,age_state,warn",
    [
        ("unavailable", "unknown", "unknown", "unavailable"),
        ("not_checked", "unknown", "unknown", None),
        ("known", "unknown", "unknown", "unavailable"),
        ("known", "active", "unknown", "unavailable"),
        ("known", "active", "overdue", "overdue"),
        ("known", "active", "within_limit", None),
        ("known", "inactive", "inactive", "no_active"),
    ],
)
def test_dashboard_signing_issue_keeps_uncertainty_distinct(state, key_state, age_state, warn):
    view = SimpleNamespace(
        state=state,
        checked_at=NOW,
        keys=[SimpleNamespace(key_state=key_state, age_state=age_state)],
    )
    assert automation_key_issue(view) == warn


# Undated positive labels are unavailable; foreign pages fail before any database read.
def test_undated_positive_and_foreign_page():
    assert summarize({"automation": UserPresenceView(state="present")}).state == "unavailable"
    c = case()
    with pytest.raises(ValueError, match="PRESENCE_SCOPE_INVALID"):
        summaries(
            c.service,
            c.connection,
            c.row["workspace_id"],
            ({**c.child, "workspace_id": "foreign"},),
        )
    c.connection.execute.assert_not_called()


# The public response model rejects unsupported positive labels independently from SQL acquisition.
@pytest.mark.parametrize("state", ["present", "missing"])
def test_summary_contract_requires_dated_positive_facts(state):
    with pytest.raises(ValueError, match="PRESENCE_SUMMARY_INVALID"):
        RequiredUsersSummary(state=state)


# Broken configured bindings are unavailable; only a genuinely absent connection is unchecked.
@pytest.mark.parametrize("damage", [None, "missing_user", "domain", "source", "legacy"])
def test_actual_bound_records_in_summary(damage):
    c = case()
    event, operation = uuid4(), uuid4()
    a, b = c.snapshot.subjects
    domain = dict(
        id=a.identity_domain_binding_id,
        logical_key="identity/domain",
        kind="identity_domain",
        ownership_mode="observed_reference",
        provider_ocid=a.domain_ocid,
        source_evidence_event_id=event,
        created_operation_id=operation,
    )
    identities = [
        domain,
        *(
            dict(
                id=t.subject_binding_id,
                logical_key="identity/user/" + t.purpose,
                kind="managed_user",
                ownership_mode="managed",
                identity_domain_binding_id=domain["id"],
                provider_ocid=t.provider_ocid,
                scim_resource_id=t.scim_resource_id,
                user_name=t.user_name,
                generation=t.binding_generation,
                source_evidence_event_id=event,
                created_operation_id=operation,
            )
            for t in (a, b)
        ),
    ]
    for identity in identities:
        identity["tenancy_id"] = c.child["id"]
    current = dict(
        id=c.snapshot.connection_id,
        tenancy_id=c.child["id"],
        domain_binding_id=domain["id"],
        automation_binding_id=a.subject_binding_id,
        revision=1,
        source_evidence_event_id=event,
        created_operation_id=operation,
    )
    if damage == "missing_user":
        identities.pop()
    if damage == "domain":
        identities[1]["identity_domain_binding_id"] = uuid4()
    if damage == "source":
        identities[2]["source_evidence_event_id"] = uuid4()
    latest = {**c.check, "data": c.payload, "data_hash": c.row["intent_hash"]}
    from otm.operations.contracts import canonical_hash

    latest["data_hash"] = canonical_hash(c.payload)
    c.connection.execute.side_effect = [
        rows([] if damage == "legacy" else [current]),
        rows(identities),
        rows([latest]),
        rows([]),
        rows([]),
    ]
    child = {**c.child, "workspace_id": c.row["workspace_id"]}
    result = summaries(c.service, c.connection, c.row["workspace_id"], (child,))[child["id"]]
    assert result.state == (
        "present" if damage is None else "not_checked" if damage == "legacy" else "unavailable"
    )


# Fresh automation failures qualify while unchecked and stale observations keep their normal state.
@pytest.mark.parametrize(
    ("presence", "assignment", "key_issue", "stale", "checked", "expected"),
    [
        ("unknown", "not_checked", None, False, True, True),
        ("missing", "not_checked", None, False, True, True),
        ("present", "missing", None, False, True, True),
        ("present", "unknown", None, False, True, True),
        ("present", "verified", "no_active", False, True, True),
        ("present", "verified", "overdue", False, True, True),
        ("present", "verified", "unavailable", False, True, True),
        ("missing", "missing", "stale", True, True, False),
        ("unknown", "unknown", None, False, False, False),
        ("present", "verified", None, False, True, False),
    ],
)
def test_automation_navigation_findings(presence, assignment, key_issue, stale, checked, expected):
    stamp = {"checked_at": NOW, "operation_id": uuid4()} if checked else {}
    summary = RequiredUsersSummary(
        automation=UserPresenceView(state=presence, stale=stale, **stamp),
        administrator_access=AdministratorAccessView(
            group=assignment, domain_role=assignment, stale=stale, **stamp
        ),
        automation_key_issue=key_issue,
    )
    assert automation_attention(summary) is expected


# Combine independent findings into one count per tenancy and preserve simulated recovery behavior.
@pytest.mark.parametrize("mode,expected", [("oci", 2), ("simulated", 1)])
def test_tenancy_badge_counts_each_affected_child_once(mode, expected):
    c = case()
    c.service.provider_mode = mode
    child = {**c.child, "workspace_id": c.row["workspace_id"]}
    c.connection.execute.return_value = rows([child])
    failed = UserPresenceView(state="unknown", checked_at=NOW, operation_id=uuid4())
    findings = {
        uuid4(): RequiredUsersSummary.model_construct(automation=failed),
        uuid4(): RequiredUsersSummary.model_construct(
            automation=failed,
            recovery_console=SimpleNamespace(state="drift"),
        ),
    }
    with patch("otm.tenancies.presence_summary.summaries", return_value=findings):
        count = tenancy_access_attention(c.service, c.connection, child["workspace_id"])
    assert count.access_issue_count == expected
    assert count.recovery_access_issue_count == count.recovery_policy_drift_count == 1


# The navigation route scopes the combined count to its authenticated workspace and read snapshot.
@pytest.mark.parametrize("configured", [False, True])
def test_navigation_workflow_reads_scoped_attention(configured):
    from contextlib import nullcontext

    from otm.tenancies.views import TenancyAttention
    from otm.tenancies.workflows import OrganizationWorkflows

    c = case()
    workspace = c.row["workspace_id"]
    principal = object()
    store = SimpleNamespace(_principal=MagicMock(return_value=workspace), engine=object())
    workflow = SimpleNamespace(store=store, presence_checks=c.service if configured else None)
    expected = TenancyAttention(
        recovery_policy_drift_count=0,
        recovery_access_issue_count=0,
        access_issue_count=1 if configured else 0,
    )
    with (
        patch(
            "otm.tenancies.workflows.read_snapshot", return_value=nullcontext(c.connection)
        ) as snapshot,
        patch(
            "otm.tenancies.presence_summary.tenancy_access_attention", return_value=expected
        ) as attention,
    ):
        count = OrganizationWorkflows.tenancy_attention(workflow, principal)
    store._principal.assert_called_once_with(principal)
    assert count == expected
    if configured:
        snapshot.assert_called_once_with(store.engine)
        attention.assert_called_once_with(c.service, c.connection, workspace)
    else:
        snapshot.assert_not_called()
        attention.assert_not_called()
