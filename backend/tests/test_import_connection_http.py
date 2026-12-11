"""Protect the import routes with the same administrator boundary as other workflows."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_admission_service import NOW
from test_auth_http import ORIGIN, cookie
from test_sessions import session_case

from otm.app import create_app
from otm.auth.http import BrowserSettings
from otm.providers.import_invitation_oci import ImportInvitation
from otm.providers.import_parent_oci import ImportParentObservation
from otm.tenancies.http import workflow_router

__all__ = ["session_case"]


# Only authenticated same-origin calls with a closed, bounded body reach the parent observer.
@pytest.mark.parametrize("action", ["import-connection", "import-invitation"])
def test_import_parent_routes_require_current_session_and_bounded_input(session_case, action):
    service = Mock()
    child = "ocid1.tenancy.oc1..syntheticexternal"
    service.check_import_connection.return_value = ImportParentObservation(
        tenancy_ocid=child,
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticdestination",
        organization_id="synthetic-org",
        observed_name="External",
        observed_at=NOW,
    )
    service.import_invitation.return_value = ImportInvitation(state="pending")
    person = uuid4()
    path = f"/api/organization/people/{person}/{action}"
    request = {
        "context": {
            "applied_version_id": str(uuid4()),
            "proposed_version_id": str(uuid4()),
            "configuration_id": str(uuid4()),
            "registry_revision": 1,
        },
        "tenancy_ocid": child,
    }
    handler = service.check_import_connection
    if action == "import-invitation":
        handler = service.import_invitation
        request["observe_only"] = True
    app = create_app(session_case.service, BrowserSettings(public_origin=ORIGIN))
    app.include_router(workflow_router(service))
    headers = {**cookie(session_case), "Origin": ORIGIN, "X-OTM-Request": "1"}
    with TestClient(app, base_url=ORIGIN) as client:
        same_origin = {"Origin": ORIGIN, "X-OTM-Request": "1"}
        assert client.post(path, json=request, headers=same_origin).status_code == 401
        assert client.post(path, json=request, headers=cookie(session_case)).status_code == 403
        assert (
            client.post(
                path, json=request | {"source_profile": "override"}, headers=headers
            ).status_code
            == 400
        )
        assert (
            client.post(
                path, json=request | {"tenancy_ocid": "a" * 4096}, headers=headers
            ).status_code
            == 413
        )
        service.check_import_connection.assert_not_called()
        service.import_invitation.assert_not_called()
        response = client.post(path, headers=headers, json=request)
    assert response.status_code == 200
    args = handler.call_args.args
    assert args[1] == person and args[2].tenancy_ocid == child
    if action == "import-invitation":
        assert response.json()["state"] == "pending" and args[2].observe_only is True
    else:
        assert response.json()["tenancy_ocid"] == child
    service.act.assert_not_called()
