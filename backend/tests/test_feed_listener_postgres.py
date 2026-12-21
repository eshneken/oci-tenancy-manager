"""Exercise the isolated receiver against real PostgreSQL and authenticated manual publication."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_organization_storage_postgres import factors, login_case, organization_case

from otm.organization.listener import feed_application
from otm.organization.views import OrganizationQuery
from otm.organization.web import OrganizationWeb
from otm.storage.tables import org_recommendation, org_workspace

__all__ = ["factors", "login_case", "organization_case"]
pytestmark = pytest.mark.postgres
URL = "/internal/v1/organization/feeds"
CSV = (
    b"EMPLOYEE_FULL_NAME,EMAIL,MGR,TOP_MGR\n"
    b"Root,root@example.test,,\n"
    b"Leader,one@example.test,root@example.test,root@example.test\n"
    b"Engineer,engineer@example.test,one@example.test,one@example.test\n"
    b"Other,two@example.test,root@example.test,root@example.test\n"
)


# Drive real transport headers without sharing any administrator identity with the listener.
def push(client, content, delivery):
    return client.post(
        URL,
        content=content,
        headers={
            "Content-Type": "text/csv",
            "X-OTM-Delivery": str(delivery),
        },
    )


# A guard refusal and its replay cannot change a head or renew freshness after manual recovery.
def test_seed_reset_and_replay(organization_case):
    c = organization_case
    web = OrganizationWeb(c.store, c.clock)
    binding = (c.policy.workspace_id, "fixture", "fixture-org")
    with TestClient(feed_application(c.store, binding)) as client:
        assert push(client, CSV, uuid4()).json()["code"] == "MANUAL_SEED_REQUIRED"
        key = uuid4()
        first = web.upload(c.principal, CSV, c.clock(), key)
        assert first.state == "published"
        c.clock.return_value += timedelta(seconds=1)
        assert web.upload(c.principal, CSV, c.clock(), key).state == "duplicate"
        delivery = uuid4()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: push(client, CSV, delivery).json(), range(2)))
        assert {r["state"] for r in results} == {"published", "duplicate"}
        assert len({r["snapshot_id"] for r in results}) == 1
        assert push(client, CSV + b"\n", delivery).json()["code"] == "DELIVERY_CHANGED"
        current = web.directory(c.principal, OrganizationQuery())
        assert current.source_as_of == c.clock() and not current.absence_eligible
        c.clock.return_value += timedelta(seconds=1)
        small = b"\n".join(CSV.splitlines()[:3])
        rejected_id = uuid4()
        refused = push(client, small, rejected_id)
        assert refused.status_code == 422
        assert refused.json()["code"] == "ROW_COUNT_LOW"
        assert refused.json()["minimum_rows"] == 3
        assert "@" not in refused.text
        assert web.directory(c.principal, OrganizationQuery()).source_as_of == current.source_as_of
        assert web.upload(c.principal, small, c.clock(), uuid4()).state == "published"
        c.clock.return_value += timedelta(seconds=1)
        replay = push(client, small, rejected_id)
        assert replay.status_code == 422 and replay.json()["original_state"] == "rejected"
        assert replay.json()["received_at"] == refused.json()["received_at"]
        assert push(client, small, uuid4()).status_code == 200
        assert push(client, CSV, uuid4()).status_code == 409
        with c.engine.connect() as connection:
            assert (
                connection.scalar(
                    select(org_workspace.c.manual_seed_feed_id).where(
                        org_workspace.c.id == binding[0]
                    )
                )
                is not None
            )


# Saving a structural edit and reverting it cannot resurrect a prior manual authorization.
def test_mapping_seed_invalidation(organization_case):
    from test_organization_mapping_postgres import apply, preview

    from otm.tenancies.workflows import OrganizationWorkflows

    c = organization_case
    c.workflow = OrganizationWorkflows(c.store)
    web = OrganizationWeb(c.store, c.clock)
    binding = (c.policy.workspace_id, "fixture", "fixture-org")
    with TestClient(feed_application(c.store, binding)) as client:
        assert web.upload(c.principal, CSV, c.clock(), uuid4()).state == "published"
        apply(c, *preview(c, lambda body: body["segments"][0].update(label="Renamed")))
        c.clock.return_value += timedelta(seconds=1)
        assert push(client, CSV, uuid4()).status_code == 200

        # Only eligible direct reports can take a leader role. Swap twice to restore both IDs.
        def swap_leaders(body):
            first, second = body["segments"]
            first["leader_email"], second["leader_email"] = (
                second["leader_email"],
                first["leader_email"],
            )

        for _ in range(2):
            apply(c, *preview(c, swap_leaders))
            c.clock.return_value += timedelta(seconds=1)
            assert push(client, CSV, uuid4()).json()["code"] == "MANUAL_SEED_REQUIRED"
        assert web.upload(c.principal, CSV, c.clock(), uuid4()).state == "published"
        c.clock.return_value += timedelta(seconds=1)
        changed = CSV.replace(
            b"one@example.test,one@example.test", b"one@example.test,new@example.test"
        )
        rejection = push(client, changed, uuid4())
        assert rejection.status_code == 422
        assert rejection.json()["unexpected_managers"] == 1
        assert "@" not in rejection.text
        assert push(client, CSV, uuid4()).status_code == 200


# Publish approved direct reports without creating segments or authorizing new root edges.
def test_multiple_direct_reports(organization_case):
    c = organization_case
    web = OrganizationWeb(c.store, c.clock)
    binding = (c.policy.workspace_id, "fixture", "fixture-org")
    seed = CSV.replace(b"Root,root@example.test,,\n", b"") + (
        b"Staff,staff@example.test,root@example.test,staff@example.test\n"
        b"Advisor,advisor@example.test,root@example.test,root@example.test\n"
    )
    manual = web.upload(c.principal, seed, c.clock(), uuid4())
    assert manual.state == "published"
    assert not any(d.code == "MANAGER_PROFILE_MISSING" for d in manual.diagnostics)
    with TestClient(feed_application(c.store, binding)) as client:
        c.clock.return_value += timedelta(seconds=1)
        accepted = push(client, seed, uuid4()).json()
        assert accepted["state"] == "published"
        head = c.store.head(c.principal)
        latest = web.directory(c.principal, OrganizationQuery()).latest
        assert not any(d.code == "MANAGER_PROFILE_MISSING" for d in latest.diagnostics)
        assert str(head.snapshot_id) == accepted["snapshot_id"]
        assert {
            p.email for p in head.people if not p.lob_id and p.manager_email == "root@example.test"
        } == {"staff@example.test", "advisor@example.test"}
        c.clock.return_value += timedelta(seconds=1)
        moved = seed.replace(b"staff@example.test,root@", b"staff@example.test,one@")
        rejected = push(client, moved, uuid4())
        assert rejected.status_code == 422
        assert rejected.json()["code"] == "TOP_MANAGER_SET_CHANGED"
        directory = web.directory(c.principal, OrganizationQuery())
        assert directory.latest_received_at == c.clock()
        assert directory.source_as_of < directory.latest_received_at
        assert c.store.head(c.principal).snapshot_id == head.snapshot_id


# Resolve a legacy root warning on a new full publication without rewriting its receipt.
def test_legacy_root_warning(organization_case):
    from test_organization_storage_postgres import intake

    from otm.organization.csv_feed import parse_csv

    c = organization_case
    seed = CSV.replace(b"Root,root@example.test,,\n", b"")
    legacy = intake(c, rows=parse_csv(seed))
    original = c.store.ingest(c.principal, legacy)
    assert any(d.code == "MANAGER_PROFILE_MISSING" for d in original.diagnostics)
    status = select(org_recommendation.c.status).where(
        org_recommendation.c.workspace_id == c.policy.workspace_id,
        org_recommendation.c.kind == "MANAGER_PROFILE_MISSING",
        org_recommendation.c.target == c.config.policy.root_email,
    )
    with c.engine.connect() as connection:
        assert connection.execute(status).scalar_one() == "open"
    c.clock.return_value += timedelta(seconds=1)
    web = OrganizationWeb(c.store, c.clock)
    assert web.upload(c.principal, seed, c.clock(), uuid4()).state == "published"
    with c.engine.connect() as connection:
        assert connection.execute(status).scalar_one() == "resolved"
    assert c.store.ingest(c.principal, legacy).diagnostics == original.diagnostics


# Publication order must follow receipt instants even if an older push reaches the lock last.
def test_manual_reset_wins_over_earlier_delivery(organization_case):
    from otm.organization.csv_feed import parse_csv
    from otm.storage.organization import OrganizationConflict

    c = organization_case
    web = OrganizationWeb(c.store, c.clock)
    binding = (c.policy.workspace_id, "fixture", "fixture-org")
    first = web.upload(c.principal, CSV, c.clock(), uuid4())
    assert first.state == "published"
    c.clock.return_value += timedelta(seconds=3)
    earlier = c.clock() - timedelta(seconds=1)
    updated = CSV.replace(b"Engineer,", b"Renamed,")
    with ThreadPoolExecutor(max_workers=2) as pool:
        push_run = pool.submit(
            c.store.submit_connector, binding, parse_csv(CSV), CSV, uuid4(), earlier
        )
        manual_run = pool.submit(web.upload, c.principal, updated, c.clock(), uuid4())
        assert push_run.result()[0]["state"] in {"published", "superseded"}
        reset = manual_run.result()
    assert reset.state == "published"
    delayed, duplicate = c.store.submit_connector(binding, parse_csv(CSV), CSV, uuid4(), earlier)
    assert not duplicate and delayed["state"] == "superseded"
    with pytest.raises(OrganizationConflict, match="BINDING_MISMATCH"):
        c.store.submit_connector(
            (binding[0], binding[1], "other"), parse_csv(CSV), CSV, uuid4(), c.clock()
        )
    assert c.store.head(c.principal).snapshot_id == reset.snapshot_id
    assert web.directory(c.principal, OrganizationQuery()).source_as_of == c.clock()
