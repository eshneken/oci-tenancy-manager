"""Qualify local-only organization mapping and CSV upload with the installed runtime DB role."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_sandbox_runtime_postgres import runtime

from otm.app import create_app
from otm.auth.http import COOKIE_NAME, BrowserSettings
from otm.auth.local import LocalLogin, LocalSignIn
from otm.local_server import development_organization
from otm.organization.web import organization_router
from otm.secrets.directory import DirectorySecrets
from otm.storage.local_auth import SqlLocalAuth
from otm.storage.organization import SqlOrganizationStore

pytestmark = pytest.mark.postgres
__all__ = ["runtime"]


# Exercise UI-equivalent requests and verify organization changes never stage jobs or mail.
def test_oci_development_mapping_and_csv_import(runtime):
    c = runtime
    now = datetime.now(UTC)
    store = SqlOrganizationStore(c.api, c.sessions, lambda: now)
    workspace = c.settings.local_auth.workspace_id
    organization = development_organization(store, lambda: now, workspace, "developer@example.test")
    origin = "https://127.0.0.1:8445"
    app = create_app(c.sessions, BrowserSettings(public_origin=origin))
    app.include_router(organization_router(organization))

    login = LocalLogin(
        c.settings, SqlLocalAuth(c.api, c.settings, lambda: now), DirectorySecrets(c.root / "mfa")
    )
    issued = login.sign_in(
        LocalSignIn(
            username="recovery-admin",
            password=c.password.get_secret_value(),
            totp_code=pyotp.TOTP(c.seed.get_secret_value()).at(now.timestamp()),
        )
    )
    csrf = {"origin": origin, "x-otm-request": "1"}
    csv_headers = {
        **csrf,
        "content-type": "text/csv",
        "x-otm-as-of": (now - timedelta(minutes=1)).isoformat(),
        "x-otm-complete": "true",
        "x-otm-delivery": str(uuid4()),
    }
    csv = (
        "EMPLOYEE_FULL_NAME,EMAIL,MGR,TOP_MGR\n"
        "Director,director@example.test,,\n"
        "Engineering Lead,lead@example.test,director@example.test,director@example.test\n"
        "Engineer,engineer@example.test,lead@example.test,lead@example.test\n"
    )

    with TestClient(app, base_url=origin) as client:
        assert client.get("/api/organization/mapping").status_code == 401
        client.cookies.set(COOKIE_NAME, issued.handle.get_secret_value())
        mapping = "/api/organization/mapping"
        assert client.get("/api/tenancies").status_code == 404
        settings = client.get(mapping).json()
        assert settings["available"] and not settings["configured"]
        assert (
            client.post("/api/organization/feeds", content=csv, headers=csv_headers).status_code
            == 409
        )
        body = {
            "context": settings["context"],
            "candidate": {
                "root_email": "director@example.test",
                "segments": [{"label": "Engineering", "leader_email": "lead@example.test"}],
            },
        }
        rejected = client.post(
            mapping + "/preview", json=body, headers={**csrf, "origin": "https://localhost:8443"}
        )
        assert rejected.status_code == 403
        preview = client.post(mapping + "/preview", json=body, headers=csrf)
        assert preview.status_code == 200
        applied = client.post(
            mapping + "/apply",
            json={**body, "preview_token": preview.json()["preview_token"]},
            headers=csrf,
        )
        assert applied.status_code == 200 and applied.json()["configured"]
        uploaded = client.post("/api/organization/feeds", content=csv, headers=csv_headers)
        assert uploaded.status_code == 200 and uploaded.json()["state"] == "published"
        directory = client.get("/api/organization").json()
        people = {row["email"]: row for row in directory["items"]}
        assert people["engineer@example.test"]["lob_name"] == "Engineering"
        assert not directory["absence_eligible"] and not directory["workflows_enabled"]

        settings = client.get(mapping).json()
        assert settings["has_feed"]
        body = {"context": settings["context"], "candidate": settings["candidate"]}
        body["candidate"]["segments"][0]["label"] = "Product Engineering"
        preview = client.post(mapping + "/preview", json=body, headers=csrf)
        assert preview.status_code == 200
        applied = client.post(
            mapping + "/apply",
            json={**body, "preview_token": preview.json()["preview_token"]},
            headers=csrf,
        )
        assert applied.status_code == 200
        assert "Product Engineering" in {
            row["lob_name"] for row in client.get("/api/organization").json()["items"]
        }
    with c.owner.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM public.procrastinate_jobs")) == 0
        assert connection.scalar(text("SELECT count(*) FROM public.otm_notification_outbox")) == 0


# Own an independent runtime so recovery-factor replay guards stay isolated from mapping tests.
@pytest.fixture(scope="module")
def discovery_runtime(tmp_path_factory):
    yield from runtime.__wrapped__(tmp_path_factory)


# Database-backed session revocation fences discovery when a previously valid cookie is replayed.
def test_oci_discovery_session_revocation(discovery_runtime):
    from unittest.mock import Mock

    from otm.oci_discovery_http import discovery_router

    c = discovery_runtime
    now = datetime.now(UTC)
    origin = "https://127.0.0.1:8445"
    provider = Mock(spec=["discover", "compartments"])
    provider.discover.return_value = {
        "parent_tenancy_ocid": "ocid1.tenancy.oc1..syntheticparent",
        "organization_id": "synthetic-org",
        "observed_at": "2026-11-30T12:00:00Z",
        "regions": [],
        "tenancies": [],
    }
    from otm.providers.discovery_oci import DiscoverySnapshot

    provider.discover.return_value = DiscoverySnapshot.model_validate_json(
        json.dumps(provider.discover.return_value)
    )
    app = create_app(c.sessions, BrowserSettings(public_origin=origin))
    app.include_router(
        discovery_router(
            c.sessions,
            c.settings.local_auth.workspace_id,
            provider,
            registry=lambda parent: frozenset(),
        )
    )
    login = LocalLogin(
        c.settings, SqlLocalAuth(c.api, c.settings, lambda: now), DirectorySecrets(c.root / "mfa")
    )
    issued = login.sign_in(
        LocalSignIn(
            username="recovery-admin",
            password=c.password.get_secret_value(),
            totp_code=pyotp.TOTP(c.seed.get_secret_value()).at(now.timestamp()),
        )
    )
    with TestClient(app, base_url=origin) as client:
        assert client.get("/api/oci/discovery/status").status_code == 401
        client.cookies.set(COOKIE_NAME, issued.handle.get_secret_value())
        assert client.get("/api/oci/discovery/status").json() == {
            "enabled": True,
            "provider_mode": "oci",
        }
        assert client.get("/api/oci/discovery").json()["tenancies"] == []
        assert provider.discover.call_count == 1
        response = client.post("/api/logout", headers={"origin": origin, "x-otm-request": "1"})
        assert response.status_code == 204
        client.cookies.set(COOKIE_NAME, issued.handle.get_secret_value())
        assert client.get("/api/oci/discovery").status_code == 401
        assert client.get("/api/oci/discovery/status").status_code == 401
        assert (
            client.get("/api/oci/discovery/ocid1.tenancy.oc1..synthetic/compartments").status_code
            == 401
        )
        assert provider.discover.call_count == 1
        provider.compartments.assert_not_called()


# Drift comparison includes every recorded state but never trusts another workspace or parent.
def test_parent_drift_registry_scope(discovery_runtime):
    from sqlalchemy.dialects.postgresql import insert

    from otm.oci_discovery_http import registered_children
    from otm.storage.tables import org_person, org_workspace, tenancy, tenancy_membership

    c = discovery_runtime
    workspace = c.settings.local_auth.workspace_id
    foreign = "foreign-drift-workspace"
    parent = "ocid1.tenancy.oc1..driftparent"
    now = datetime.now(UTC)
    with c.owner.begin() as connection:
        for key in (workspace, foreign):
            identifier = uuid4()
            connection.execute(
                insert(org_workspace)
                .values(
                    id=key,
                    configuration_id=identifier,
                    configuration={"id": str(identifier)},
                )
                .on_conflict_do_nothing()
            )
        for i, status in enumerate(
            ("pending", "active", "cancelled", "terminated", "active", "active")
        ):
            tenant_id = uuid4()
            connection.execute(
                tenancy.insert().values(
                    id=tenant_id,
                    workspace_id=foreign if i == 5 else workspace,
                    name="same-name",
                    tenancy_ocid=f"ocid1.tenancy.oc1..driftchild{i}",
                    parent_tenancy_ocid="ocid1.tenancy.oc1..otherparent" if i == 4 else parent,
                    organization_id="synthetic-org",
                    home_region="us-ashburn-1",
                    kind="individual",
                    status=status,
                    provider_mode="simulated",
                    origin="import",
                    created_at=now,
                    updated_at=now,
                )
            )
            if status == "active":
                owner = uuid4()
                owner_workspace = foreign if i == 5 else workspace
                connection.execute(
                    org_person.insert().values(
                        id=owner,
                        workspace_id=owner_workspace,
                        email=f"owner{i}@example.test",
                    )
                )
                connection.execute(
                    tenancy_membership.insert().values(
                        id=uuid4(),
                        workspace_id=owner_workspace,
                        tenancy_id=tenant_id,
                        person_id=owner,
                        role="owner",
                        status="active",
                        created_at=now,
                        updated_at=now,
                    )
                )
    assert registered_children(c.api, workspace, parent) == frozenset(
        f"ocid1.tenancy.oc1..driftchild{i}" for i in range(4)
    )


# An empty OCI setup admits an authored draft but unlocks tenancy admission only after publication.
def test_oci_initial_baseline_authoring(runtime):
    from test_baseline_authoring import content

    from otm.configuration.contracts import PublishBaseline, SaveBaselineDraft
    from otm.configuration.service import BaselineAuthoring, require_published_baseline
    from otm.providers.baseline_oci import OciBaselineQualifier
    from otm.storage.organization import OrganizationConflict

    c = runtime

    # Keep authorization and audit timestamps current without a synthetic fixed-session shortcut.
    def clock():
        return datetime.now(UTC)

    store = SqlOrganizationStore(c.api, c.sessions, clock)
    if store.inspection(c.principal)[0] is None:
        initial = development_organization(
            store, clock, c.settings.local_auth.workspace_id, "operator@example.test"
        ).initial
        store.configure_initial(c.principal, initial)
    service = BaselineAuthoring(store, OciBaselineQualifier(), publication_mode="oci")
    empty = service.read(c.principal)
    assert empty.configured and empty.draft is None and empty.latest is None
    assert empty.publication_available and empty.publication_mode == "oci"
    workspace = c.settings.local_auth.workspace_id
    with c.api.connect() as connection:
        with pytest.raises(OrganizationConflict, match="PUBLISHED_BASELINE_REQUIRED"):
            require_published_baseline(connection, workspace, mode="oci")
    draft = service.save(c.principal, SaveBaselineDraft(content=content()))
    with c.api.connect() as connection:
        with pytest.raises(OrganizationConflict, match="PUBLISHED_BASELINE_REQUIRED"):
            require_published_baseline(connection, workspace, mode="oci")
    published = service.publish(
        c.principal,
        PublishBaseline(
            baseline_id=draft.id,
            expected_revision=draft.edit_revision,
        ),
    )
    assert published.publication_mode == "oci"
    assert service.read(c.principal).latest == published
    with c.api.connect() as connection:
        require_published_baseline(connection, workspace, mode="oci")
        with pytest.raises(OrganizationConflict, match="PUBLISHED_BASELINE_REQUIRED"):
            require_published_baseline(connection, workspace, mode="simulated")
    with c.api.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM public.otm_tenancy")) == 0
        assert connection.scalar(text("SELECT count(*) FROM public.otm_operation")) == 0

    # An older matching recipe cannot bypass a newer publication in another execution profile.
    from otm.providers.baseline_simulator import SimulatedBaselineQualifier

    simulation = BaselineAuthoring(store, SimulatedBaselineQualifier())
    next_draft = simulation.save(
        c.principal, SaveBaselineDraft(based_on_id=published.id, content=content())
    )
    simulation.publish(
        c.principal,
        PublishBaseline(baseline_id=next_draft.id, expected_revision=next_draft.edit_revision),
    )
    with c.api.connect() as connection:
        with pytest.raises(OrganizationConflict, match="PUBLISHED_BASELINE_REQUIRED"):
            require_published_baseline(connection, workspace, mode="oci")
        require_published_baseline(connection, workspace, mode="simulated")
