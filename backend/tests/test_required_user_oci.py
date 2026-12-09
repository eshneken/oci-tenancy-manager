"""Verify exact OCI identity reads and bounded retry without live OCI credentials."""

from types import SimpleNamespace
from unittest.mock import Mock

import oci
import pytest
from test_required_user_presence import NOW
from test_required_user_presence import case as presence_case

from otm.providers.required_user_oci import OciRequiredUserInspection


# A test request owns a verified child scope and a single exact synthetic user response.
def inspection_case():
    request = presence_case().command
    target = request.target
    users = SimpleNamespace(scope=target, client=Mock())
    actual = SimpleNamespace(
        id=target.scim_resource_id,
        ocid=target.provider_ocid,
        tenancy_ocid=target.tenancy_ocid,
        domain_ocid=target.domain_ocid,
        user_name=target.user_name,
    )
    guard = Mock()
    read = OciRequiredUserInspection(users, (target,), request.context, lambda: NOW, guard)
    return SimpleNamespace(
        request=request, users=users, response=SimpleNamespace(data=actual), guard=guard, read=read
    )


# One OCI 429 retries just the exact GET and never skips the attempt fence.
def test_required_user_read_retries_throttling(monkeypatch):
    case = inspection_case()
    delay = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", delay)
    case.users.client.get_user.side_effect = [
        oci.exceptions.ServiceError(429, "", {}, ""),
        case.response,
    ]
    result = case.read.inspect(case.request)
    assert (
        result.state == "present"
        and result.observed.provider_ocid == case.request.target.provider_ocid
    )
    assert case.guard.call_count == case.users.client.get_user.call_count == 2
    delay.assert_called_once()
    assert case.users.client.get_user.call_args.args == (case.request.target.scim_resource_id,)


# Ambiguous absence or a substituted subject never becomes a positive result or a missing claim.
@pytest.mark.parametrize("status", [403, 404, "id", "user_name"])
def test_required_user_exact_scope_and_no_ambiguous_absence(status):
    case = inspection_case()
    if isinstance(status, str):
        setattr(case.response.data, status, "unexpected-synthetic-user")
        case.users.client.get_user.return_value = case.response
    else:
        case.users.client.get_user.side_effect = oci.exceptions.ServiceError(status, "", {}, "")
    with pytest.raises(ValueError, match="OCI_PRESENCE_"):
        case.read.inspect(case.request)
    case.users.client.get_user.assert_called_once()


# Only a successful, complete directory inventory and native absence can confirm a missing user.
@pytest.mark.parametrize("result", ["missing", "present_native", "partial", "absent_denied"])
def test_required_user_confirmed_absence_uses_exact_authenticated_reads(result):
    case = inspection_case()
    scim_id = "c" * 32
    target = case.request.target.model_copy(
        update={"scim_resource_id": scim_id, "purpose": "recovery"}
    )
    request = case.request.model_copy(update={"target": target})
    case.read.subjects = (target,)
    case.users.identity = Mock()
    not_found = oci.exceptions.ServiceError(404, "", {}, "")
    case.users.client.get_user.side_effect = not_found
    if result != "present_native":
        case.users.identity.get_user.side_effect = not_found
    case.users.client.list_users.return_value = SimpleNamespace(
        status=200,
        data=SimpleNamespace(
            total_results=1 if result == "partial" else 0, resources=[], start_index=1
        ),
    )
    if result == "absent_denied":
        case.users.client.list_users.side_effect = oci.exceptions.ServiceError(403, "", {}, "")
    if result == "missing":
        observed = case.read.inspect(request)
        assert observed.state == "missing" and observed.safe_code == "USER_MISSING"
        assert observed.observed is None
    else:
        with pytest.raises(ValueError):
            case.read.inspect(request)
    case.users.client.get_user.assert_called_once()
    case.users.identity.get_user.assert_called_once()
    if result == "present_native":
        case.users.client.list_users.assert_not_called()
    else:
        assert case.users.client.list_users.call_args.kwargs["filter"] == f'id eq "{scim_id}"'


# Loss of authority during backoff prevents a second network request.
def test_required_user_read_rechecks_authority_after_throttling():
    case = inspection_case()
    case.guard.side_effect = [None, ValueError("AUTHORITY_CHANGED")]
    case.users.client.get_user.side_effect = oci.exceptions.ServiceError(429, "", {}, "")
    with pytest.raises(ValueError, match="AUTHORITY_CHANGED"):
        case.read.inspect(case.request)
    case.users.client.get_user.assert_called_once()


# Exhaustion leaves other successful subjects intact and a foreign attempt makes no extra call.
def test_required_user_read_exhaustion_is_bounded():
    case = inspection_case()
    case.users.client.get_user.side_effect = oci.exceptions.ServiceError(429, "", {}, "")
    with pytest.raises(oci.exceptions.ServiceError):
        case.read.inspect(case.request)
    assert case.guard.call_count == case.users.client.get_user.call_count == 4
    case.read.subjects = ()
    with pytest.raises(ValueError, match="OCI_PRESENCE_SUBJECT_CHANGED"):
        case.read.inspect(case.request)
    assert case.users.client.get_user.call_count == 4
