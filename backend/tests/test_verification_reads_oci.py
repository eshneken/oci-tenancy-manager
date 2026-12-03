"""Bounded verification reuses only exact reads and never supplies cached state to mutations."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from otm.providers.verification_reads_oci import (
    VerificationReadClient,
    invalidate_verification,
    read_key,
    verification_users,
)


# Mutable Console validators must never alter the stored body or its paired ETag.
def test_exact_read_is_shared_but_each_consumer_gets_independent_body_and_etag():
    client = Mock()
    client.get_user.return_value = NS(
        data={"id": "synthetic", "members": ["one"]}, headers={"etag": "version-one"}
    )
    view = VerificationReadClient(client)
    first = view.get_user("synthetic", attributes="id,members", retry_strategy=object())
    first.data["members"].clear()
    first.headers["etag"] = "changed"
    second = view.get_user("synthetic", attributes="id,members", retry_strategy=object())
    assert second.data == {"id": "synthetic", "members": ["one"]}
    assert second.headers == {"etag": "version-one"}
    assert client.get_user.call_count == 1


# Different subjects, leaf projections, clients and passes cannot inherit a prior observation.
def test_resource_projection_and_pass_boundaries_keep_reads_separate():
    client = Mock()
    client.get_user.return_value = NS(data={}, headers={})
    view = VerificationReadClient(client)
    view.get_user("one", attributes="id")
    view.get_user("two", attributes="id")
    view.get_user("one", attributes="passwordLastSetTime")
    VerificationReadClient(client).get_user("one", attributes="id")
    assert client.get_user.call_count == 4


# A failed read is never cached, and unsupported query types cannot collapse into one key.
def test_failures_and_unsupported_queries_do_not_become_verified_reads():
    client = Mock()
    client.get_user.side_effect = [ValueError("fixture"), NS(data={}, headers={})]
    view = VerificationReadClient(client)
    with pytest.raises(ValueError, match="fixture"):
        view.get_user("one")
    assert view.get_user("one").data == {}
    with pytest.raises(ValueError, match="QUERY_UNSUPPORTED"):
        view.get_user("one", attributes=object())
    assert client.get_user.call_count == 2
    assert read_key({"ids": ["one", "two"]}) != read_key({"ids": ("one", "two")})
    assert read_key({}) != read_key([]) != read_key(())
    assert read_key(True) != read_key(1) != read_key(1.0)


# Raw custom-schema reads keep the exact projection while every mutation method is rejected.
def test_raw_api_view_is_get_only_and_preserves_scoped_metadata():
    client = Mock()
    client.base_client.call_api.return_value = NS(data={"id": "rule"}, headers={"etag": "one"})
    view = VerificationReadClient(client)
    base = view.base_client
    assert view.base_client is base
    for name in ("endpoint", "config", "signer"):
        assert getattr(base, name) is getattr(client.base_client, name)
    assert base.call_api("/admin/v1/Rules/rule", "GET", query_params={"attributes": "id"}).data == {
        "id": "rule"
    }
    base.call_api(resource_path="/admin/v1/Rules/rule", method="GET")
    assert client.base_client.call_api.call_count == 2
    for target, method, args in (
        (view, "delete_user", ("one",)),
        (base, "call_api", ("/admin/v1/Rules/rule", "PATCH")),
        (view, "update_group", ("one", {})),
    ):
        with pytest.raises(ValueError, match="READ_ONLY"):
            getattr(target, method)(*args)
    client.delete_user.assert_not_called()
    client.update_group.assert_not_called()


# The original writer retains uncached clients for mutation preflight and acknowledged readback.
def test_verification_clone_cannot_contaminate_original_writer():
    client, identity = Mock(), Mock()
    client.get_user.return_value = NS(data={"id": "one"}, headers={})
    users = NS(client=client, identity=identity, scope="synthetic-scope")
    view = verification_users(users)
    view.client.get_user("one")
    view.client.get_user("one")
    users.client.get_user("one")
    assert client.get_user.call_count == 2
    assert users.client is client and users.identity is identity
    assert view is not users and view.scope == users.scope


# HTTP 200 propagation must obtain a new response, while passed groups are not executed again.
def test_semantic_retry_evicts_stale_metadata_including_raw_schema_reads():
    from otm.providers.read_backoff_oci import retry_read

    client, identity = Mock(), Mock()
    identity.get_user.return_value = NS(data={"id": "one"}, headers={})
    client.base_client.call_api.side_effect = [
        NS(data={"members": []}, headers={"etag": "old"}),
        NS(data={"members": ["one"]}, headers={"etag": "new"}),
    ]
    users = verification_users(NS(identity=identity, client=client))
    passed = Mock(side_effect=lambda: users.identity.get_user("one"))
    passed()

    # Model a successful transport read whose exact membership has not propagated yet.
    def check():
        value = users.client.base_client.call_api("/synthetic/group", "GET")
        if value.data["members"] != ["one"]:
            raise ValueError("CHILD_BOOTSTRAP_MEMBERSHIP_REQUIRED")
        return value

    result = retry_read(check, on_retry=lambda detail: invalidate_verification(users, detail))
    assert result.headers["etag"] == "new"
    assert client.base_client.call_api.call_count == 2
    passed.assert_called_once()
    assert identity.get_user.call_count == 1


# Transport retries do not invalidate previously verified responses or mutate ordinary SDK clients.
def test_transport_retry_and_uncached_clients_do_not_trigger_cache_eviction():
    users = verification_users(NS(identity=Mock(), client=Mock()))
    users.identity.get_user("one")
    invalidate_verification(users, {"read_failure": "http"})
    users.identity.get_user("one")
    assert users.identity.client.get_user.call_count == 1
    ordinary = NS(identity=Mock(), client=Mock())
    invalidate_verification(ordinary, {"read_failure": "object_pending"})
    ordinary.identity.invalidate.assert_not_called()
    ordinary.client.invalidate.assert_not_called()
