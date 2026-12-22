"""Synthetic contract checks for the isolated listener, receipt clock and automated guardrails."""

import json
from datetime import timedelta
from hashlib import sha256
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_kubernetes_release import IMAGE, resource, settings
from test_organization_fixtures import NOW, envelope, example_config
from test_organization_storage import source_case

from otm import hosted_database
from otm.kubernetes_release import hosted_bundle
from otm.operations.contracts import canonical_hash
from otm.organization.contracts import Intake
from otm.organization.csv_feed import MAX_BYTES, parse_csv
from otm.organization.guardrails import definition_key, guard_failure
from otm.organization.listener import feed_application, receipt
from otm.organization.reconcile import prepare
from otm.storage.organization import OrganizationConflict, SqlOrganizationStore

URL = "/internal/v1/organization/feeds"
BINDING = ("workspace", "fixture", "fixture-org")
CSV = (
    b"EMPLOYEE_FULL_NAME,EMAIL,MGR,TOP_MGR\n"
    b"Root,root@example.test,,\n"
    b"Leader,one@example.test,root@example.test,root@example.test\n"
    b"Other,two@example.test,root@example.test,root@example.test\n"
    b"Engineer,engineer@example.test,one@example.test,one@example.test\n"
)


# Exercise fractional rounding in both directions and count original rows only.
@pytest.mark.parametrize(
    "count,expected",
    [
        (75, "ROW_COUNT_LOW"),
        (76, None),
        (126, None),
        (127, "ROW_COUNT_HIGH"),
    ],
)
def test_size_boundaries(count, expected):
    config = example_config()
    rows = parse_csv(CSV)
    extra = tuple(
        rows[-1].model_copy(
            update={
                "email": f"row{n}@example.test",
                "source_record_id": str(n),
            }
        )
        for n in range(127)
    )
    baseline = rows + extra[:97]
    candidate = rows + extra[: count - 4]
    graph = prepare(candidate, envelope(), config, None, NOW)
    result = guard_failure(baseline, candidate, config, graph)
    assert (result or {}).get("code") == expected


# Accept both direct-report conventions, but never extend a personal exemption to a subtree.
def test_unmapped_direct_report_boundary():
    config = example_config()
    seed = parse_csv(CSV + b"Staff,staff@example.test,root@example.test,staff@example.test\n")
    normalized = seed[:-1] + (
        seed[-1].model_copy(update={"reported_top_manager_email": config.policy.root_email}),
    )
    for rows, expected in (
        (normalized, None),
        (seed[:-1], "TOP_MANAGER_SET_CHANGED"),
        (
            seed[:-1] + (seed[-1].model_copy(update={"email": "other@example.test"}),),
            "TOP_MANAGER_SET_CHANGED",
        ),
        (
            seed
            + (
                seed[-2].model_copy(
                    update={
                        "email": "sub@example.test",
                        "source_record_id": "sub",
                        "manager_email": "staff@example.test",
                        "reported_top_manager_email": "staff@example.test",
                    }
                ),
            ),
            "REPORTING_PATH_INVALID",
        ),
    ):
        graph = prepare(rows, envelope(), config, None, NOW)
        assert (guard_failure(seed, rows, config, graph) or {}).get("code") == expected


# Preserve the approved root omission without excusing a newly missing row or intermediate.
def test_descendants_only_baseline():
    config = example_config(required_root_profile=True, connector_receipt_census=True)
    full = parse_csv(CSV)
    rows = full[1:]
    graph = prepare(rows, envelope("connector:" + str(uuid4())), config, None, NOW)
    assert not graph.absence_eligible
    assert not any(d.code == "MANAGER_PROFILE_MISSING" for d in graph.diagnostics)
    assert ("MANAGER_PROFILE_MISSING", config.policy.root_email) not in graph.issues
    assert guard_failure(rows, rows, config, graph) is None
    assert guard_failure(full, rows, config, graph)["code"] == "REPORTING_PATH_INVALID"
    broken = rows[:-1] + (rows[-1].model_copy(update={"manager_email": "lost@example.test"}),)
    graph = prepare(broken, envelope("connector:" + str(uuid4())), config, None, NOW)
    assert [d.affected_email for d in graph.diagnostics if d.code == "MANAGER_PROFILE_MISSING"] == [
        "lost@example.test"
    ]
    assert ("MANAGER_PROFILE_MISSING", "lost@example.test") in graph.issues
    assert guard_failure(rows, broken, config, graph)["code"] == "REPORTING_PATH_INVALID"


# Defend against identity substitution, omitted managers and wrong hints even at a stable size.
@pytest.mark.parametrize(
    "before,after,expected",
    [
        (
            b"one@example.test,one@example.test",
            b"one@example.test,two@example.test",
            "TOP_MANAGER_INVALID",
        ),
        (b"one@example.test,one@example.test", b"one@example.test,", "TOP_MANAGER_INVALID"),
        (
            b"one@example.test,one@example.test",
            b"one@example.test,unknown@example.test",
            "TOP_MANAGER_SET_CHANGED",
        ),
        (
            b"one@example.test,one@example.test",
            b"missing@example.test,one@example.test",
            "REPORTING_PATH_INVALID",
        ),
    ],
)
def test_manager_checks(before, after, expected):
    config = example_config()
    records = parse_csv(CSV.replace(before, after))
    graph = prepare(records, envelope(), config, None, NOW)
    assert guard_failure(parse_csv(CSV), records, config, graph)["code"] == expected
    assert definition_key(config) != definition_key(config.model_copy(update={"lobs": ()}))


# Receipt-time absence authority is independently opt-in for each channel.
@pytest.mark.parametrize("manual,automatic", [(False, True), (True, False), (False, False)])
def test_channel_qualification(manual, automatic):
    config = example_config(manual_receipt_census=manual, connector_receipt_census=automatic)
    for channel, allowed in (("manual-v1:", manual), ("connector:", automatic)):
        graph = prepare(parse_csv(CSV), envelope(channel + str(uuid4())), config, None, NOW)
        assert graph.absence_eligible is allowed


# Only delivery identity and the bounded full CSV cross the internal HTTP boundary.
def test_listener_validation_and_scope(capsys):
    store = Mock(clock=Mock(return_value=NOW))
    with pytest.raises(ValueError):
        feed_application(store, ("", "s", "p"))
    with TestClient(feed_application(store, BINDING)) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/api/organization").status_code == 404
        delivery = uuid4()
        headers = {"Content-Type": "text/csv", "X-OTM-Delivery": str(delivery)}
        for extra, content, status in [
            ({"Content-Type": "application/json"}, CSV, 415),
            ({"X-OTM-Delivery": "invalid"}, CSV, 400),
            ({"X-OTM-Complete": "false"}, CSV, 400),
            ({"X-OTM-Workspace": "other"}, CSV, 400),
            ({"Origin": "https://example.test"}, CSV, 400),
            ({}, b"x" * (MAX_BYTES + 1), 413),
            ({}, b"private", 400),
        ]:
            response = client.post(URL, content=content, headers=headers | extra)
            assert response.status_code == status and "private" not in response.text
        store.submit_connector.assert_not_called()
        for error, status in [
            (OrganizationConflict("BINDING_MISMATCH"), 409),
            (RuntimeError("private"), 503),
        ]:
            store.submit_connector.side_effect = error
            response = client.post(URL, content=CSV, headers=headers)
            assert response.status_code == status and "private" not in response.text
        store.submit_connector.side_effect = None
        for state, status in [
            ("published", 200),
            ("superseded", 409),
            ("staged", 503),
            ("rejected", 422),
        ]:
            feed = {
                "id": uuid4(),
                "received_at": NOW,
                "state": state,
                "data": {"records": parse_csv(CSV)},
                "diagnostics": [{"affected_email": "private"}],
            }
            store.submit_connector.return_value = feed, True
            response = client.post(URL, content=CSV, headers=headers)
            assert response.status_code == status and "private" not in response.text
            if state == "published":
                assert response.json()["accepted_rows"] == 4
        store.submit_connector.assert_called_with(BINDING, parse_csv(CSV), CSV, delivery, NOW)
        logs = capsys.readouterr().out
        assert "private" not in logs and "@" not in logs and "invalid" not in logs
        events = [json.loads(line) for line in logs.splitlines()]
        assert events[1]["code"] == "INVALID_DELIVERY" and "delivery_id" not in events[1]
        assert events[-4]["outcome"] == "duplicate" and events[-4]["original_state"] == "published"
        assert events[-1]["status"] == 422 and events[-1]["code"] == "VALIDATION_FAILED"
        assert events[-1]["delivery_id"] == str(delivery) and events[-1]["received_rows"] == 4
        with patch("builtins.print", side_effect=BrokenPipeError):
            assert client.post(URL, content=CSV, headers=headers).status_code == 422


# Cluster traffic must target a dedicated selector, server certificate and isolated database role.
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_feed_bundle(environment):
    raw = settings(environment)
    with pytest.raises(ValueError, match="BINDING_REQUIRED"):
        hosted_bundle(raw, IMAGE, environment, org_feed=True)
    raw += """
[local_auth]
workspace_id = "feed-test"
issuer = "urn:otm:feed-test"
max_failures = 5
failure_window_seconds = 60
cooldown_seconds = 60
max_password_workers = 1
"""
    bundle = hosted_bundle(raw, IMAGE, environment, org_feed=True)
    deployment = resource(bundle, "Deployment", "otm-org-feed")["spec"]
    service = resource(bundle, "Service", "otm-org-feed")["spec"]
    assert deployment["replicas"] == 0
    assert (
        service["type"] == "ClusterIP"
        and service["selector"] == deployment["selector"]["matchLabels"]
    )
    assert service["selector"] != resource(bundle, "Service", "otm-api")["spec"]["selector"]
    pod = deployment["template"]["spec"]
    assert not pod["automountServiceAccountToken"]
    assert {
        "name": "OTM_FEED_POD_IP",
        "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}},
    } in pod["containers"][0]["env"]
    assert "otm-org-feed-tls" in str(pod["volumes"])
    assert "otm-org-feed-database" in str(pod["containers"][0]["env"])
    assert "org-feed" in pod["containers"][0]["command"]


# A browser database credential cannot start the machine-only process.
def test_listener_refuses_browser_role():
    with pytest.raises(ValueError, match="FEED_DATABASE_ROLE"):
        hosted_database.hosted_connection_options(
            "postgresql+psycopg://otm_api:synthetic@db.example.test:5432/otm",
            "/test/ca.crt",
            role="org_feed",
        )


# Fail closed before staging when the listener points at another population or a missing seed.
@pytest.mark.parametrize(
    "fault,code",
    [
        ("definition", "DEFINITION_REQUIRED"),
        ("scope", "BINDING_MISMATCH"),
        ("empty", "MANUAL_SEED_REQUIRED"),
        ("foreign", "MANUAL_SEED_REQUIRED"),
        ("partial", "MANUAL_SEED_REQUIRED"),
    ],
)
def test_listener_admission(fault, code):
    case = source_case()
    state = case.state | {"manual_seed_feed_id": None if fault == "empty" else uuid4()}
    if fault == "definition":
        state["configuration"]["lobs"] = []
    binding = ("workspace", "other", "fixture-org") if fault == "scope" else BINDING
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.scalar.return_value = None if fault == "foreign" else state["manual_seed_feed_id"]
    result = connection.execute.return_value.mappings.return_value
    result.one_or_none.return_value = None
    case.feed["data"]["envelope"]["declared_completeness"] = "partial"
    case.feed["digest"] = canonical_hash(case.feed["data"])
    result.one.return_value = case.feed
    store = SqlOrganizationStore(engine, None, Mock(return_value=NOW))
    with (
        patch("otm.storage.organization.require_transaction"),
        patch.object(store, "_workspace", return_value=state) as workspace,
        patch.object(store, "_stage") as stage,
        pytest.raises(OrganizationConflict, match=code),
    ):
        store.submit_connector(binding, parse_csv(CSV), CSV, uuid4(), NOW)
    workspace.assert_called_once_with(connection, "workspace", lock=True)
    stage.assert_not_called()


# An exact transport replay uses its original receipt even after the clock and baseline change.
def test_duplicate_before_seed_and_clock():
    case = source_case()
    delivery = uuid4()
    intake = Intake(envelope=envelope(f"connector:{delivery}"), records=parse_csv(CSV))
    data = intake.model_dump(mode="json")
    prior = {
        "received_at": NOW,
        "digest": canonical_hash(data),
        "raw_digest": sha256(CSV).hexdigest(),
    }
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.execute.return_value.mappings.return_value.one_or_none.return_value = prior
    later = NOW + timedelta(days=3)
    store = SqlOrganizationStore(engine, None, Mock(return_value=later))
    with (
        patch("otm.storage.organization.require_transaction"),
        patch.object(store, "_workspace", return_value=case.state),
        patch.object(store, "_baseline") as baseline,
    ):
        assert store.submit_connector(BINDING, intake.records, CSV, delivery, later) == (
            prior,
            True,
        )
        with pytest.raises(OrganizationConflict, match="DELIVERY_CHANGED"):
            store.submit_connector(BINDING, intake.records, CSV + b"\n", delivery, later)
        baseline.assert_not_called()


# A bad baseline or a size guard commits only a safe diagnostic and never starts version writes.
def test_guard_rejection_projection():
    case = source_case()
    store = SqlOrganizationStore(Mock(), None, Mock(return_value=NOW))
    connection = MagicMock()
    state = case.state | {"manual_seed_feed_id": uuid4()}
    connection.execute.return_value.mappings.return_value.one.return_value = case.feed
    rows = store._baseline(connection, "workspace", state, case.config)
    assert guard_failure(rows, rows, case.config, case.candidate)["code"] == "BASELINE_INVALID"
    with patch.object(store, "_persist") as persist, patch.object(store, "_audit") as audit:
        store._stage(
            connection, "workspace", case.feed, case.config, case.state, NOW, baseline=rows[:2]
        )
        persist.assert_not_called()
        assert audit.call_args.args[3] == "organization_feed_rejected"
    diagnostics = connection.execute.call_args.args[0].compile().params["diagnostics"]
    diagnostics[0]["guard"]["email"] = "private"
    rejected = case.feed | {"diagnostics": diagnostics, "state": "rejected", "received_at": NOW}
    response = receipt(rejected, False, uuid4())
    assert response.status_code == 422
    assert b"ROW_COUNT_HIGH" in response.body and b"private" not in response.body


# A rejected operator file cannot replace the existing seed. A sealed publication must replace it.
@pytest.mark.parametrize("accepted", [False, True])
def test_manual_seed_only_after_application(accepted):
    from contextlib import nullcontext

    case = source_case()
    intake = Intake(envelope=envelope(f"manual-v1:{uuid4()}"), records=parse_csv(CSV))
    connection = MagicMock()
    mappings = connection.execute.return_value.mappings.return_value
    mappings.one_or_none.return_value = None
    mappings.one.side_effect = [
        case.feed,
        case.feed | {"state": "staged" if accepted else "rejected"},
        case.feed | {"state": "published" if accepted else "rejected"},
    ]
    store = SqlOrganizationStore(Mock(), Mock(), Mock(return_value=NOW))
    with (
        patch.object(store, "_write", return_value=nullcontext((connection, "workspace", NOW))),
        patch.object(store, "_workspace", return_value=case.state),
        patch.object(store, "_stage"),
        patch.object(store, "_apply") as apply,
        patch.object(store, "_audit"),
    ):
        store.ingest(Mock(), intake)
        assert apply.called is accepted
        writes = [
            call.args[0] for call in connection.execute.call_args_list if call.args[0].is_update
        ]
        assert len(writes) == int(accepted)
        if accepted:
            assert "manual_seed_feed_id" in writes[0].compile().params
        partial = Intake(
            envelope=envelope("manual-v1:partial", completeness="partial"), records=intake.records
        )
        with pytest.raises(OrganizationConflict, match="DEFINITION_REQUIRED"):
            store.ingest(Mock(), partial)
