"""Exact OCI custody scope, no secret serialization and conservative mutation uncertainty."""

import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import oci
import pytest
from oci._vendor.requests.exceptions import ConnectionError as OciConnectionError
from oci._vendor.requests.exceptions import ReadTimeout
from pydantic import SecretStr

from otm.providers import read_backoff_oci
from otm.secrets.contracts import VaultUnavailable
from otm.secrets.vault_writer_oci import (
    OciVaultWriter,
    SecretBinding,
    SecretReference,
    VaultMutationUncertain,
    VaultWriteScope,
)


# Supply only synthetic metadata/bundles; no real credential or OCI client is constructed.
def writer_case():
    scope = VaultWriteScope(
        region="us-ashburn-1",
        vault_ocid="ocid1.vault.oc1.iad.synthetic",
        key_ocid="ocid1.key.oc1..a",
        compartment_ocid="ocid1.compartment.oc1..synthetic",
    )
    binding = SecretBinding(
        workspace_id="synthetic",
        credential_id=UUID(int=1),
        purpose="bootstrap-key",
        tenancy_name="otmsynthetic",
    )
    secret = SimpleNamespace(
        id="ocid1.vaultsecret.oc1.iad.synthetic",
        vault_id=scope.vault_ocid,
        compartment_id=scope.compartment_ocid,
        key_id=scope.key_ocid,
        secret_name=binding.name,
        freeform_tags={"otm-binding": binding.marker},
        lifecycle_state="ACTIVE",
        current_version_number=1,
    )
    response = SimpleNamespace(data=secret, headers={"etag": "synthetic-etag"})
    metadata = Mock(
        spec=[
            "list_secrets",
            "get_secret",
            "create_secret",
            "list_secret_versions",
            "get_secret_version",
            "update_secret",
            "schedule_secret_deletion",
            "schedule_secret_version_deletion",
        ]
    )
    metadata.list_secrets.return_value = SimpleNamespace(data=[secret], headers={})
    metadata.get_secret.return_value = response
    metadata.create_secret.return_value = response
    metadata.list_secret_versions.return_value = SimpleNamespace(
        data=[
            SimpleNamespace(
                secret_id=secret.id,
                version_number=1,
                name=str(UUID(int=2)),
                stages=["CURRENT"],
                time_of_deletion=None,
            )
        ],
        headers={},
    )
    bundles = Mock(spec=["get_secret_bundle"])
    bundles.get_secret_bundle.return_value = SimpleNamespace(
        data=SimpleNamespace(
            secret_id=secret.id,
            version_number=1,
            stages=["CURRENT"],
            secret_bundle_content=SimpleNamespace(
                content_type="BASE64", content=base64.b64encode(b"synthetic-material").decode()
            ),
        )
    )
    return SimpleNamespace(
        scope=scope,
        binding=binding,
        secret=secret,
        response=response,
        metadata=metadata,
        bundles=bundles,
        writer=OciVaultWriter(scope, metadata, bundles, transport_guard=Mock()),
    )


# One fenced request uses the exact application Vault/key and returns only an immutable locator.
def test_create_find_and_exact_version_material():
    c = writer_case()
    key = UUID(int=2)
    reference = c.writer.create(c.binding, SecretStr("synthetic-material"), key)
    details = c.metadata.create_secret.call_args.args[0]
    assert (details.vault_id, details.compartment_id, details.key_id) == (
        c.scope.vault_ocid,
        c.scope.compartment_ocid,
        c.scope.key_ocid,
    )
    assert details.secret_name == c.binding.name and details.freeform_tags == {
        "otm-binding": c.binding.marker
    }
    assert details.secret_content.stage == "CURRENT" and details.secret_content.name == str(key)
    kwargs = c.metadata.create_secret.call_args.kwargs
    assert kwargs["opc_retry_token"] == str(key) == kwargs["opc_request_id"]
    assert isinstance(kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
    assert (
        c.writer.find(c.binding, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest())
        == reference
    )
    assert c.writer.material(reference).get_secret_value() == "synthetic-material"
    assert c.bundles.get_secret_bundle.call_args.kwargs["version_number"] == 1
    assert "stage" not in c.bundles.get_secret_bundle.call_args.kwargs
    assert "synthetic-material" not in reference.model_dump_json()
    c.metadata.create_secret.assert_called_once()


# A throttled version read retains the already-checked metadata for this exact attempt.
def test_guarded_vault_material_retries_only_the_throttled_bundle():
    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    c.metadata.get_secret.reset_mock()
    c.bundles.get_secret_bundle.side_effect = [
        oci.exceptions.ServiceError(429, "", {}, ""),
        c.bundles.get_secret_bundle.return_value,
    ]
    guard = Mock()
    assert c.writer.material(reference, read_guard=guard).get_secret_value() == "synthetic-material"
    c.metadata.get_secret.assert_called_once()
    assert c.bundles.get_secret_bundle.call_count == 2
    assert guard.call_count == 3


# Repair reads the exact expected CURRENT without following PENDING or performing Vault writes.
@pytest.mark.parametrize("same_version", [True, False])
def test_repair_current_material_requires_exact_version(same_version):
    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    c.metadata.get_secret.reset_mock()
    guard = Mock()
    if same_version:
        assert (
            c.writer.current_material(reference, read_guard=guard).get_secret_value()
            == "synthetic-material"
        )
        assert c.bundles.get_secret_bundle.call_args.kwargs["version_number"] == 1
    else:
        c.secret.current_version_number = 2
        with pytest.raises(ValueError, match="CURRENT_UNVERIFIED"):
            c.writer.current_material(reference, read_guard=guard)
        c.bundles.get_secret_bundle.assert_not_called()
    c.metadata.get_secret.assert_called_once()
    c.metadata.update_secret.assert_not_called()


# Failed recovery GetSecret calls keep their distinct SDK types without exposing payloads
# or issuing the conditional write when the read retry budget is exhausted.
@pytest.mark.parametrize(
    ("error_type", "transport_type"),
    [
        (oci.exceptions.ConnectTimeout, None),
        (oci.exceptions.RequestException, ReadTimeout),
        (oci.exceptions.RequestException, OciConnectionError),
    ],
)
def test_recovery_staging_logs_get_secret_exception_type(
    error_type, transport_type, caplog, monkeypatch
):
    c = writer_case()
    reference = SecretReference(
        binding=c.binding.model_copy(update={"purpose": "recovery-password"}),
        secret_ocid=c.secret.id,
        version_number=1,
    )
    transport = transport_type("synthetic-private-error") if transport_type else None

    # Match the OCI SDK's implicit exception chaining when it wraps a requests error.
    def get_secret(*args, **kwargs):
        if transport is None:
            raise error_type("synthetic-private-error")
        try:
            raise transport
        except transport_type as error:
            raise error_type(error)  # noqa: B904 - OCI uses implicit chaining.

    c.metadata.get_secret.side_effect = get_secret
    monkeypatch.setattr(read_backoff_oci, "read_sleep", Mock())
    guard, send = Mock(), Mock()
    with pytest.raises(VaultUnavailable):
        c.writer.stage_version(
            reference,
            SecretStr("synthetic-password"),
            UUID(int=2),
            read_guard=guard,
            before_send=send,
        )
    expected_transport = transport_type.__name__ if transport_type else None
    expected = (
        f"OCI GetSecret failed for recovery password (exception_type={error_type.__name__}, "
        f"transport_exception_type={expected_transport})"
    )
    assert [record.getMessage() for record in caplog.records] == [expected] * 4
    assert all(record.exc_info is None for record in caplog.records)
    assert guard.call_count == c.metadata.get_secret.call_count == 4
    send.assert_not_called()
    c.metadata.update_secret.assert_not_called()


# Every immutable scope/ownership field is independently enforced before reading any bytes.
@pytest.mark.parametrize(
    "fault", ["vault", "compartment", "key", "name", "tag", "id", "state", "etag", "version"]
)
def test_foreign_or_unready_secret_is_not_adopted(fault):
    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    if fault in {"vault", "compartment", "key", "name", "id"}:
        setattr(
            c.secret,
            {
                "vault": "vault_id",
                "compartment": "compartment_id",
                "key": "key_id",
                "name": "secret_name",
                "id": "id",
            }[fault],
            "foreign",
        )
    elif fault == "tag":
        c.secret.freeform_tags = {}
    elif fault == "state":
        c.secret.lifecycle_state = "CREATING"
    elif fault == "etag":
        c.response.headers = {}
    else:
        c.secret.current_version_number = 0
    with pytest.raises(VaultUnavailable):
        c.writer.reference(c.binding, reference.secret_ocid)
    if fault != "version":
        with pytest.raises(VaultUnavailable):
            c.writer.material(reference)
    c.bundles.get_secret_bundle.assert_not_called()


# Empty success stays distinct from duplicate names, incomplete pages and private SDK failures.
@pytest.mark.parametrize("mode", ["empty", "duplicate", "repeat", "limit", "error"])
def test_complete_find_or_closed_failure(mode):
    c = writer_case()
    if mode == "empty":
        c.metadata.list_secrets.return_value.data = []
        assert (
            c.writer.find(c.binding, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest())
            is None
        )
        c.metadata.get_secret.assert_not_called()
        return
    if mode == "duplicate":
        c.metadata.list_secrets.return_value.data = [c.secret, c.secret]
    elif mode == "repeat":
        c.metadata.list_secrets.return_value = SimpleNamespace(
            data=[], headers={"opc-next-page": "same"}
        )
    elif mode == "limit":
        c.metadata.list_secrets.side_effect = [
            SimpleNamespace(data=[], headers={"opc-next-page": str(i)}) for i in range(100)
        ]
    else:
        c.metadata.list_secrets.side_effect = RuntimeError("private-provider-details")
    with pytest.raises(VaultUnavailable, match="^VAULT_SECRET_UNAVAILABLE$"):
        c.writer.find(c.binding, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest())
    c.bundles.get_secret_bundle.assert_not_called()


# Invalid inputs are known-before-send failures and cannot expose a material value in diagnostics.
@pytest.mark.parametrize(
    "value,key",
    [
        ("plain-text", UUID(int=2)),
        (SecretStr(""), UUID(int=2)),
        (SecretStr("x\0y"), UUID(int=2)),
        (SecretStr("x" * 25001), UUID(int=2)),
        (SecretStr("synthetic-material"), "invalid"),
    ],
)
def test_invalid_inputs_never_write(value, key):
    c = writer_case()
    with pytest.raises(VaultUnavailable, match="^VAULT_SECRET_INPUT_INVALID$"):
        c.writer.create(c.binding, value, key)
    c.metadata.create_secret.assert_not_called()


# An SDK timeout or incomplete response never triggers a second write or a new generated value.
@pytest.mark.parametrize("mode", ["timeout", "foreign", "pending"])
def test_create_uncertainty_is_not_retried(mode):
    c = writer_case()
    if mode == "timeout":
        c.metadata.create_secret.side_effect = TimeoutError("private-provider-details")
    elif mode == "foreign":
        c.secret.key_id = "foreign"
    else:
        c.secret.lifecycle_state = "CREATING"
    with pytest.raises(VaultMutationUncertain, match="^VAULT_SECRET_WRITE_UNCERTAIN$"):
        c.writer.create(c.binding, SecretStr("synthetic-material"), UUID(int=2))
    c.metadata.create_secret.assert_called_once()
    c.bundles.get_secret_bundle.assert_not_called()


# A malformed immutable read locator and bundle failure cannot fall back to CURRENT material.
def test_material_failure_is_closed():
    c = writer_case()
    with pytest.raises(VaultUnavailable):
        c.writer.material({})
    reference = c.writer.reference(c.binding, c.secret.id)
    c.bundles.get_secret_bundle.side_effect = RuntimeError("private-provider-details")
    with pytest.raises(VaultUnavailable, match="^VAULT_SECRET_UNAVAILABLE$"):
        c.writer.material(reference)


# A durable operation token identifies the staged version without changing CURRENT.
def test_stage_and_promote_exact_version():
    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    key = UUID(int=2)
    version = SimpleNamespace(
        secret_id=c.secret.id,
        version_number=2,
        name=str(key),
        stages=["PENDING"],
        time_of_deletion=None,
    )
    c.metadata.list_secret_versions.return_value = SimpleNamespace(data=[version], headers={})
    c.metadata.get_secret_version.return_value = SimpleNamespace(data=version)
    candidate = c.writer.stage_version(reference, SecretStr("synthetic-next"), key)
    c.bundles.get_secret_bundle.return_value.data.version_number = 2
    c.bundles.get_secret_bundle.return_value.data.secret_bundle_content.content = base64.b64encode(
        b"synthetic-next"
    ).decode()
    details = c.metadata.update_secret.call_args.args[1]
    assert details.secret_content.stage == "PENDING" and details.secret_content.name == str(key)
    assert c.metadata.update_secret.call_args.kwargs["if_match"] == "synthetic-etag"
    assert c.secret.current_version_number == 1

    # Only the synthetic promotion response changes CURRENT; staging did not do so.
    def promoted(*args, **kwargs):
        c.secret.current_version_number = 2

    c.metadata.update_secret.side_effect = promoted
    assert (
        c.writer.promote(candidate, reference, key, hashlib.sha256(b"synthetic-next").hexdigest())
        == candidate
    )
    count = c.metadata.update_secret.call_count
    assert (
        c.writer.promote(candidate, reference, key, hashlib.sha256(b"synthetic-next").hexdigest())
        == candidate
    )
    assert c.metadata.update_secret.call_count == count
    assert c.metadata.update_secret.call_args.args[1].current_version_number == 2
    assert "synthetic-next" not in candidate.model_dump_json()


# A throttled readback page never repeats the conditional write or earlier inventory pages.
def test_guarded_staging_retries_only_the_throttled_vault_page(monkeypatch):
    c = writer_case()
    guard = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _seconds: None)
    reference = c.writer.reference(c.binding, c.secret.id, read_guard=guard)
    token = UUID(int=2)
    record = SimpleNamespace(
        name=str(token),
        secret_id=c.secret.id,
        version_number=2,
        time_of_deletion=None,
    )
    c.metadata.list_secret_versions.side_effect = [
        SimpleNamespace(data=[], headers={"opc-next-page": "second"}),
        oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic"),
        SimpleNamespace(data=[record], headers={}),
    ]
    assert (
        c.writer.stage_version(
            reference, SecretStr("synthetic-next"), token, read_guard=guard
        ).version_number
        == 2
    )
    assert [call.kwargs["page"] for call in c.metadata.list_secret_versions.call_args_list] == [
        None,
        "second",
        "second",
    ]
    c.metadata.update_secret.assert_called_once()
    assert guard.call_count == 6
    assert c.secret.current_version_number == 1


# An acknowledged version can be absent from a complete first page during propagation.
def test_guarded_staging_waits_for_exact_acknowledged_token(monkeypatch):
    c = writer_case()
    guard = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _seconds: None)
    reference = c.writer.reference(c.binding, c.secret.id)
    token = UUID(int=2)
    exact = SimpleNamespace(
        name=str(token), secret_id=c.secret.id, version_number=2, time_of_deletion=None
    )
    c.metadata.list_secret_versions.side_effect = [
        SimpleNamespace(data=[], headers={}),
        SimpleNamespace(data=[exact], headers={}),
    ]
    staged = c.writer.stage_version(reference, SecretStr("synthetic-next"), token, read_guard=guard)
    assert staged.version_number == 2
    assert c.metadata.list_secret_versions.call_count == 2
    c.metadata.update_secret.assert_called_once()


# An incomplete, duplicated, retired or foreign named-version inventory cannot be adopted.
@pytest.mark.parametrize(
    "damage", ["empty", "duplicate", "foreign", "retired", "repeat", "limit", "oversize", "token"]
)
def test_named_version_reconciliation_fails_closed(damage):
    c = writer_case()
    key = UUID(int=2)
    version = SimpleNamespace(
        secret_id=c.secret.id,
        version_number=2,
        name=str(key),
        stages=["PENDING"],
        time_of_deletion=None,
    )
    c.metadata.list_secret_versions.return_value = SimpleNamespace(data=[version], headers={})
    if damage == "empty":
        c.metadata.list_secret_versions.return_value.data = []
        assert c.writer.find_version(c.binding, c.secret.id, key) is None
        return
    if damage == "duplicate":
        c.metadata.list_secret_versions.return_value.data = [version, version]
    elif damage == "foreign":
        version.secret_id = "foreign"
    elif damage == "retired":
        version.time_of_deletion = "synthetic-time"
    elif damage == "repeat":
        c.metadata.list_secret_versions.return_value = SimpleNamespace(
            data=[], headers={"opc-next-page": "repeat"}
        )
    elif damage == "limit":
        c.metadata.list_secret_versions.side_effect = [
            SimpleNamespace(data=[], headers={"opc-next-page": str(i)}) for i in range(100)
        ]
    elif damage == "oversize":
        c.metadata.list_secret_versions.return_value.data = [version] * 1025
    else:
        key = "invalid"
    with pytest.raises(VaultUnavailable):
        c.writer.find_version(c.binding, c.secret.id, key)
    c.metadata.update_secret.assert_not_called()


# A stale generation or invalid value cannot update even the correct Vault secret.
@pytest.mark.parametrize("damage", ["value", "empty", "token", "current"])
def test_staging_preconditions(damage):
    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    value, key = SecretStr("synthetic-next"), UUID(int=2)
    if damage == "value":
        value = "plaintext"
    elif damage == "empty":
        value = SecretStr("")
    elif damage == "token":
        key = "invalid"
    else:
        c.secret.current_version_number = 2
    with pytest.raises(VaultUnavailable):
        c.writer.stage_version(reference, value, key)
    c.metadata.update_secret.assert_not_called()


# A sent update that times out or has not become observable stays uncertain and is never repeated.
@pytest.mark.parametrize("damage", ["timeout", "invisible", "old"])
def test_staging_uncertainty(damage):
    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    key = UUID(int=2)
    c.metadata.list_secret_versions.return_value = SimpleNamespace(data=[], headers={})
    if damage == "timeout":
        c.metadata.update_secret.side_effect = TimeoutError("private-provider-error")
    elif damage == "old":
        c.metadata.list_secret_versions.return_value.data = [
            SimpleNamespace(
                secret_id=c.secret.id, version_number=1, name=str(key), time_of_deletion=None
            )
        ]
    with pytest.raises(VaultMutationUncertain):
        c.writer.stage_version(reference, SecretStr("synthetic-next"), key)
    c.metadata.update_secret.assert_called_once()


# Promotion cannot roll back CURRENT, adopt another secret/version or revive a retired version.
@pytest.mark.parametrize("damage", ["id", "number", "retired", "stage", "newer", "unobserved"])
def test_promotion_proof_and_uncertainty(damage):
    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id).model_copy(update={"version_number": 2})
    version = SimpleNamespace(
        secret_id=c.secret.id, version_number=2, stages=["PENDING"], time_of_deletion=None
    )
    c.metadata.get_secret_version.return_value = SimpleNamespace(data=version)
    c.metadata.list_secret_versions.return_value = SimpleNamespace(data=[version], headers={})
    version.name = str(UUID(int=2))
    c.bundles.get_secret_bundle.return_value.data.version_number = 2
    expected_current = reference.model_copy(update={"version_number": 1})
    if damage == "id":
        version.secret_id = "foreign"
    elif damage == "number":
        version.version_number = 3
    elif damage == "retired":
        version.time_of_deletion = "synthetic-time"
    elif damage == "stage":
        version.stages = ["DEPRECATED"]
    elif damage == "newer":
        c.secret.current_version_number = 3
    if damage == "unobserved":
        with pytest.raises(VaultMutationUncertain):
            c.writer.promote(
                reference,
                expected_current,
                UUID(int=2),
                hashlib.sha256(b"synthetic-material").hexdigest(),
            )
        c.metadata.update_secret.assert_called_once()
    else:
        with pytest.raises(VaultUnavailable):
            c.writer.promote(
                reference,
                expected_current,
                UUID(int=2),
                hashlib.sha256(b"synthetic-material").hexdigest(),
            )
        c.metadata.update_secret.assert_not_called()


# Whole-secret retirement is reserved for exact bootstrap custody and a delayed, consented target.
@pytest.mark.parametrize(
    "damage", [None, "consent", "purpose", "early", "late", "current", "unobserved"]
)
def test_bootstrap_secret_retirement(damage):
    from datetime import UTC, datetime, timedelta

    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    now = datetime(2026, 11, 30, tzinfo=UTC)
    at = now + timedelta(days=8)
    if damage == "purpose":
        reference = reference.model_copy(
            update={"binding": c.binding.model_copy(update={"purpose": "automation-key"})}
        )
    elif damage == "early":
        at = now + timedelta(days=1)
    elif damage == "late":
        at = now + timedelta(days=31)
    elif damage == "current":
        c.secret.current_version_number = 2

    # Only this fake OCI response records a pending deletion; production uses the real readback.
    def scheduled(*args, **kwargs):
        c.secret.lifecycle_state = "PENDING_DELETION"
        c.secret.time_of_deletion = at

    if damage is None:
        c.metadata.schedule_secret_deletion.side_effect = scheduled
    if damage is None:
        c.writer.retire_bootstrap(reference, at, lambda: now, confirmed=True)
        assert c.metadata.schedule_secret_deletion.call_args.kwargs["if_match"] == "synthetic-etag"
    elif damage == "unobserved":
        with pytest.raises(VaultMutationUncertain):
            c.writer.retire_bootstrap(reference, at, lambda: now, confirmed=True)
    else:
        with pytest.raises(VaultUnavailable):
            c.writer.retire_bootstrap(reference, at, lambda: now, confirmed=damage != "consent")
        c.metadata.schedule_secret_deletion.assert_not_called()


# Recovery ignores changed CURRENT and requires the original token and material commitment.
def test_creation_recovery_never_adopts_later_current():
    c = writer_case()
    c.secret.current_version_number = 2
    expected = hashlib.sha256(b"synthetic-material").hexdigest()
    reference = c.writer.find(c.binding, UUID(int=2), expected)
    assert reference.version_number == 1
    for token, digest in [(UUID(int=3), expected), (UUID(int=2), "0" * 64), (UUID(int=2), "bad")]:
        with pytest.raises(VaultUnavailable):
            c.writer.created_reference(c.binding, c.secret.id, token, digest)


# Slow or repeated pagination is bounded by elapsed time as well as page count.
@pytest.mark.parametrize("versions", [False, True])
def test_inventory_elapsed_budget(versions):
    c = writer_case()
    c.writer.elapsed = Mock(side_effect=[0, 0, 31])
    with pytest.raises(VaultUnavailable):
        if versions:
            c.writer.find_version(c.binding, c.secret.id, UUID(int=2))
        else:
            c.writer.find(c.binding, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest())
    assert (
        c.metadata.list_secret_versions if versions else c.metadata.list_secrets
    ).call_count == 1


# Existing opaque bindings continue exact reads/reconciliation, but cannot allocate another secret.
def test_legacy_secret_read_survives_and_new_opaque_allocation_is_blocked():
    c = writer_case()
    legacy = c.binding.model_copy(update={"tenancy_name": None})
    c.secret.secret_name = legacy.name
    reference = c.writer.created_reference(
        legacy, c.secret.id, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest()
    )
    assert c.writer.material(reference).get_secret_value() == "synthetic-material"
    c.metadata.create_secret.reset_mock()
    with pytest.raises(VaultUnavailable, match="VAULT_SECRET_INPUT_INVALID"):
        c.writer.create(legacy, SecretStr("synthetic-material"), UUID(int=2))
    c.metadata.create_secret.assert_not_called()


# A matching readable name never adopts another workspace or credential's secret or reads its bytes.
@pytest.mark.parametrize("damage", ["credential", "workspace"])
def test_readable_name_collision_never_adopts_foreign_secret(damage):
    c = writer_case()
    other = c.binding.model_copy(
        update={"credential_id": UUID(int=9)}
        if damage == "credential"
        else {"workspace_id": "other"}
    )
    assert other.name == c.binding.name and other.marker != c.binding.marker
    with pytest.raises(VaultUnavailable):
        c.writer.find(other, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest())
    c.bundles.get_secret_bundle.assert_not_called()
    c.metadata.create_secret.assert_not_called()
    c.metadata.update_secret.assert_not_called()
    c.metadata.schedule_secret_deletion.assert_not_called()


# OCI's accepted schedule can truncate microseconds to milliseconds. Only the exact requested
# instant or its truncated value is valid; adjacent milliseconds still hold.
@pytest.mark.parametrize("offset_us", [0, 498, -1, 1, 1000, -1000])
def test_bootstrap_retirement_readback_exact_millisecond_precision(offset_us):
    from datetime import UTC, datetime, timedelta

    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    planned = datetime(2026, 12, 16, 12, 0, 0, 211498, tzinfo=UTC)
    c.secret.lifecycle_state = "PENDING_DELETION"
    c.secret.time_of_deletion = planned.replace(microsecond=211000) + timedelta(
        microseconds=offset_us
    )
    if offset_us in {0, 498}:
        c.writer.retired_bootstrap(reference, planned)
    else:
        with pytest.raises(VaultUnavailable):
            c.writer.retired_bootstrap(reference, planned)
    c.metadata.schedule_secret_deletion.assert_not_called()


# OCI's acknowledged scheduling state must retry GETs rather than demand another operator action.
@pytest.mark.parametrize("state", ["SCHEDULING_DELETION", "UPDATING"])
@pytest.mark.parametrize("timestamp", ["absent", "exact", "milliseconds"])
def test_bootstrap_retirement_transitional_readback_retries_only_metadata(state, timestamp):
    from copy import copy
    from datetime import UTC, datetime

    from otm.providers.read_backoff_oci import retry_read

    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    planned = datetime(2026, 12, 16, 12, 0, 0, 211498, tzinfo=UTC)
    pending, complete = copy(c.secret), copy(c.secret)
    pending.lifecycle_state = state
    pending.time_of_deletion = (
        None
        if timestamp == "absent"
        else planned.replace(microsecond=211000)
        if timestamp == "milliseconds"
        else planned
    )
    complete.lifecycle_state, complete.time_of_deletion = "PENDING_DELETION", planned
    c.metadata.get_secret.reset_mock()
    c.metadata.get_secret.side_effect = [
        SimpleNamespace(data=pending),
        SimpleNamespace(data=complete),
    ]
    pause = Mock()
    retry_read(lambda: c.writer.retired_bootstrap(reference, planned), pause=pause)
    assert c.metadata.get_secret.call_count == 2
    pause.assert_called_once()
    c.metadata.schedule_secret_deletion.assert_not_called()
    c.bundles.get_secret_bundle.assert_not_called()


# A permanently pending read exhausts the shared bound, while mismatches stop on the first GET.
@pytest.mark.parametrize("state", ["SCHEDULING_DELETION", "UPDATING"])
@pytest.mark.parametrize("damage", [None, "timestamp", "version", "identity", "ownership"])
def test_bootstrap_retirement_readback_exhaustion_and_mismatches(state, damage):
    from datetime import UTC, datetime, timedelta

    from otm.providers.read_backoff_oci import READ_DELAYS, retry_read

    c = writer_case()
    reference = c.writer.reference(c.binding, c.secret.id)
    planned = datetime(2026, 12, 16, tzinfo=UTC)
    c.secret.lifecycle_state, c.secret.time_of_deletion = state, planned
    if damage == "timestamp":
        c.secret.time_of_deletion += timedelta(milliseconds=1)
    elif damage == "version":
        c.secret.current_version_number += 1
    elif damage == "identity":
        c.secret.id += "other"
    elif damage == "ownership":
        c.secret.freeform_tags = {"otm-binding": "other"}
    c.metadata.get_secret.reset_mock()
    pause = Mock()
    with pytest.raises(VaultUnavailable):
        retry_read(lambda: c.writer.retired_bootstrap(reference, planned), pause=pause)
    assert c.metadata.get_secret.call_count == (len(READ_DELAYS) + 1 if damage is None else 1)
    assert pause.call_count == (len(READ_DELAYS) if damage is None else 0)
    c.metadata.schedule_secret_deletion.assert_not_called()
    c.bundles.get_secret_bundle.assert_not_called()


# Custody retains both inventory scope checks and avoids duplicate metadata reads for material.
def test_reconciliation_read_count_retains_post_inventory_guard():
    c = writer_case()
    c.writer.find(c.binding, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest())
    assert c.metadata.list_secrets.call_count == 1
    assert c.metadata.get_secret.call_count == 2
    assert c.metadata.list_secret_versions.call_count == 1
    assert c.bundles.get_secret_bundle.call_count == 1
    c.metadata.reset_mock()
    c.bundles.reset_mock()
    c.writer.material(c.writer.reference(c.binding, c.secret.id))
    assert c.metadata.get_secret.call_count == 2
    assert c.bundles.get_secret_bundle.call_count == 1


# An out-of-band ownership change during version inventory stops custody before reading bytes.
def test_reconciliation_rechecks_owned_metadata_after_version_inventory():
    from copy import copy

    c = writer_case()
    changed = copy(c.secret)
    changed.key_id = "ocid1.key.oc1..other"
    c.metadata.get_secret.side_effect = [
        c.response,
        SimpleNamespace(data=changed, headers={"etag": "changed"}),
    ]
    with pytest.raises(VaultUnavailable):
        c.writer.find(c.binding, UUID(int=2), hashlib.sha256(b"synthetic-material").hexdigest())
    c.bundles.get_secret_bundle.assert_not_called()


# A complete multi-page absence yields to the queue without repeating any successful page/write.
@pytest.mark.parametrize("multipage", [False, True])
def test_signing_stage_defers_missing_version_without_repeating_write(multipage):
    from otm.providers.read_backoff_oci import SigningPropagationPending

    c = writer_case()
    guard = Mock()
    reference = c.writer.reference(c.binding, c.secret.id)
    token = UUID(int=2)
    pages = [SimpleNamespace(data=[], headers={})]
    if multipage:
        pages.insert(0, SimpleNamespace(data=[], headers={"opc-next-page": "second"}))
    c.metadata.list_secret_versions.side_effect = pages
    with pytest.raises(SigningPropagationPending):
        c.writer.stage_version(
            reference,
            SecretStr("synthetic-next"),
            token,
            read_guard=guard,
            defer_visibility=True,
        )
    # An acknowledged async update yields before any read, even when inventory would be empty.
    c.metadata.list_secret_versions.assert_not_called()
    c.metadata.get_secret.assert_called()
    c.metadata.update_secret.assert_called_once()
    assert c.writer.find_version(c.binding, c.secret.id, token, read_guard=guard) is None
    assert c.metadata.list_secret_versions.call_count == len(pages)
    exact = SimpleNamespace(
        name=str(token), secret_id=c.secret.id, version_number=2, time_of_deletion=None
    )
    c.metadata.list_secret_versions.side_effect = [SimpleNamespace(data=[exact], headers={})]
    assert (
        c.writer.find_version(c.binding, c.secret.id, token, read_guard=guard).version_number == 2
    )
    c.metadata.update_secret.assert_called_once()


# Guarded CURRENT publication retries affected reads and leaves uncertain/stale writes single-send.
@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "lag",
        "throttle",
        "revoked",
        "tls",
        "wrapped_tls",
        "denied",
        "wrapped_denied",
        "chained_denied",
        "stale_cas",
        "updating",
        "read429",
        "foreign",
    ],
)
def test_guarded_signing_current_promotion(monkeypatch, mode):
    from otm.providers.read_backoff_oci import SigningPropagationPending

    c = writer_case()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", lambda _: None)
    current = c.writer.reference(c.binding, c.secret.id)
    candidate = current.model_copy(update={"version_number": 2})
    token = UUID(int=2)
    record = SimpleNamespace(
        secret_id=c.secret.id,
        version_number=2,
        name=str(token),
        stages=["PENDING"],
        time_of_deletion=None,
    )
    c.metadata.list_secret_versions.return_value = SimpleNamespace(data=[record], headers={})
    c.metadata.get_secret_version.return_value = SimpleNamespace(data=record)
    c.bundles.get_secret_bundle.return_value.data.version_number = 2
    guard = Mock()
    callback = Mock(side_effect=ValueError("authority revoked") if mode == "revoked" else None)
    original = c.metadata.get_secret.return_value

    # Only the pointer update is mutable; eventual readback and transport failures remain scoped.
    def promote(*args, **kwargs):
        if mode in {"denied", "stale_cas"}:
            status = 403 if mode == "denied" else 412
            raise oci.exceptions.ServiceError(status, "Rejected", {}, "synthetic")
        if mode == "wrapped_denied":
            try:
                raise oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
            except oci.exceptions.ServiceError as error:
                raise oci.exceptions.RequestException(error) from error
        if mode == "chained_denied":
            try:
                raise oci.exceptions.ServiceError(403, "Denied", {}, "synthetic")
            except oci.exceptions.ServiceError as error:
                raise oci.exceptions.ServiceError(429, "Throttled", {}, "synthetic") from error
        if mode == "tls":
            raise oci._vendor.requests.exceptions.SSLError("synthetic")
        if mode == "wrapped_tls":
            try:
                raise oci._vendor.requests.exceptions.SSLError("synthetic")
            except oci._vendor.requests.exceptions.SSLError as error:
                raise oci.exceptions.RequestException(error) from error
        if mode == "success" or mode == "throttle":
            c.secret.current_version_number = 2
        elif mode == "foreign":
            c.secret.current_version_number = 99
        elif mode == "updating":
            c.secret.lifecycle_state = "UPDATING"
        elif mode == "read429":
            c.metadata.get_secret.side_effect = oci.exceptions.ServiceError(
                429, "Throttled", {}, "synthetic"
            )
        if mode == "throttle":
            c.metadata.get_secret.side_effect = [
                oci.exceptions.ServiceError(429, "Throttled", {}, "synthetic"),
                original,
            ]

    c.metadata.update_secret.side_effect = promote
    accepted = {"success", "lag", "throttle", "updating", "read429", "foreign"}
    expected = SigningPropagationPending if mode in accepted else VaultUnavailable
    options = dict(before_send=callback, read_guard=guard, defer_visibility=True)
    digest = hashlib.sha256(b"synthetic-material").hexdigest()
    with pytest.raises(expected):
        c.writer.promote(candidate, current, token, digest, **options)
    assert c.metadata.update_secret.call_count == (0 if mode == "revoked" else 1)
    c.metadata.list_secret_versions.assert_called_once()
    c.metadata.get_secret_version.assert_called_once()


# Only the authenticated, deprecated historical version can receive one conditional schedule.
@pytest.mark.parametrize(
    "condition",
    [
        "ready",
        "already",
        "replay",
        "not_visible",
        "previous",
        "current_drift",
        "pending",
        "bad_target",
        "bad_binding",
        "denied",
        "timeout",
        "revoked",
        "bad_date",
    ],
)
def test_signing_vault_cleanup_is_exact_and_one_send(condition):
    from datetime import UTC, datetime

    from otm.providers.read_backoff_oci import SigningPropagationPending
    from otm.secrets.vault_writer_oci import SecretReference

    c = writer_case()
    binding = c.binding.model_copy(update={"purpose": "automation-key"})
    c.secret.secret_name = binding.name
    c.secret.freeform_tags = {"otm-binding": binding.marker}
    c.secret.current_version_number = 7
    retired, previous, current = [
        SecretReference(binding=binding, secret_ocid=c.secret.id, version_number=n)
        for n in (2, 4, 7)
    ]
    version = SimpleNamespace(
        secret_id=c.secret.id, version_number=2, stages=["DEPRECATED"], time_of_deletion=None
    )
    c.metadata.get_secret_version.return_value = SimpleNamespace(
        data=version, headers={"etag": "retired-etag"}
    )
    guard, authority = Mock(), Mock()
    if condition in {"already", "replay"}:
        version.time_of_deletion = datetime(2030, 1, 1, tzinfo=UTC)
    if condition in {"replay", "not_visible"}:
        authority = None
    if condition == "bad_date":
        version.time_of_deletion = "not an OCI datetime"
    if condition == "previous":
        version.stages = ["PREVIOUS"]
    elif condition == "current_drift":
        c.secret.current_version_number = 8
    elif condition == "pending":
        version.stages = ["DEPRECATED", "PENDING"]
    elif condition == "bad_target":
        version.version_number = 3
    elif condition == "bad_binding":
        previous = previous.model_copy(update={"version_number": 2})
    elif condition == "denied":
        c.metadata.schedule_secret_version_deletion.side_effect = oci.exceptions.ServiceError(
            403, "Denied", {}, "synthetic"
        )
    elif condition == "timeout":
        c.metadata.schedule_secret_version_deletion.side_effect = (
            oci._vendor.requests.exceptions.Timeout("synthetic")
        )
    elif condition == "revoked":
        authority.side_effect = ValueError("revoked")
    expected = (
        None
        if condition in {"already", "replay"}
        else SigningPropagationPending
        if condition in {"ready", "timeout", "previous", "not_visible"}
        else VaultUnavailable
        if condition == "denied"
        else ValueError
    )
    if expected is None:
        c.writer.schedule_retired_version(
            retired, previous, current, read_guard=guard, before_send=authority
        )
    else:
        with pytest.raises(expected):
            c.writer.schedule_retired_version(
                retired, previous, current, read_guard=guard, before_send=authority
            )
    mutation = c.metadata.schedule_secret_version_deletion
    assert mutation.call_count == int(condition in {"ready", "timeout", "denied"})
    if mutation.called:
        assert mutation.call_args.args[:2] == (retired.secret_ocid, 2)
        assert mutation.call_args.kwargs["if_match"] == "retired-etag"
        assert isinstance(mutation.call_args.kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
        authority.assert_called_once()
    c.bundles.get_secret_bundle.assert_not_called()


# A whole-secret write must use the exact owned object, and a final 404 needs positive inventory.
@pytest.mark.parametrize(
    "result",
    [
        "sent",
        "lost",
        "bad_etag",
        "wrong_binding",
        "active",
        "absent",
        "exact_present",
        "bad_inventory",
        "cycle",
        "denied",
    ],
)
def test_terminated_secret_custody_and_readback(result):
    from datetime import UTC, datetime

    from otm.providers.read_backoff_oci import SigningPropagationPending
    from otm.secrets.vault_writer_oci import SecretReference

    case = writer_case()
    binding = case.binding.model_copy(update={"purpose": "automation-key"})
    case.secret.secret_name = binding.name
    case.secret.freeform_tags = {"otm-binding": binding.marker}
    case.secret.time_of_deletion = None
    reference = SecretReference(binding=binding, secret_ocid=case.secret.id, version_number=1)
    guard, fence = Mock(), Mock()
    due = datetime(2030, 2, 1, tzinfo=UTC)
    if result == "wrong_binding":
        case.secret.freeform_tags = {}
        with pytest.raises(ValueError, match="VAULT_SECRET_BINDING_CHANGED"):
            case.writer.terminated_secret(reference, after_due=False, read_guard=guard)
    elif result in {"sent", "lost", "bad_etag", "active"}:
        response = case.writer.terminated_secret(reference, after_due=False, read_guard=guard)
        assert response is case.response
        if result == "lost":
            case.metadata.schedule_secret_deletion.side_effect = oci.exceptions.ServiceError(
                500, "InternalError", {}, "synthetic"
            )
            with pytest.raises(VaultMutationUncertain):
                case.writer.schedule_terminated_secret(reference, response, due, before_send=fence)
        elif result == "bad_etag":
            response.headers["etag"] = "*"
            with pytest.raises(ValueError, match="VAULT_TERMINATION_BINDING_CHANGED"):
                case.writer.schedule_terminated_secret(reference, response, due, before_send=fence)
        elif result == "sent":
            case.writer.schedule_terminated_secret(reference, response, due, before_send=fence)
        if result in {"sent", "lost"}:
            fence.assert_called_once_with()
            case.metadata.schedule_secret_deletion.assert_called_once()
            assert (
                case.metadata.schedule_secret_deletion.call_args.kwargs["if_match"]
                == "synthetic-etag"
            )
            assert case.metadata.schedule_secret_deletion.call_args.args[0] == reference.secret_ocid
    else:
        case.metadata.get_secret.side_effect = oci.exceptions.ServiceError(
            404, "NotAuthorizedOrNotFound", {}, "synthetic"
        )
        inventory = case.metadata.list_secrets
        inventory.return_value.status = 200
        if result == "absent":
            inventory.side_effect = [
                SimpleNamespace(status=200, data=[], headers={"opc-next-page": "p2"}),
                SimpleNamespace(status=200, data=[], headers={}),
            ]
            assert (
                case.writer.terminated_secret(reference, after_due=True, read_guard=guard) is None
            )
            assert [call.kwargs["page"] for call in inventory.call_args_list] == [None, "p2"]
        elif result == "exact_present":
            with pytest.raises(SigningPropagationPending):
                case.writer.terminated_secret(reference, after_due=True, read_guard=guard)
        elif result in {"bad_inventory", "cycle"}:
            inventory.return_value.data = []
            if result == "bad_inventory":
                inventory.return_value.status = 403
            else:
                inventory.return_value.headers["opc-next-page"] = "p2"
            with pytest.raises(ValueError, match="VAULT_TERMINATION_INVENTORY_INCOMPLETE"):
                case.writer.terminated_secret(reference, after_due=True, read_guard=guard)
        else:
            with pytest.raises(ValueError, match="OCI_REFRESH_READ_UNVERIFIED"):
                case.writer.terminated_secret(reference, after_due=False, read_guard=guard)
            inventory.assert_not_called()
    if result not in {"sent", "lost"}:
        fence.assert_not_called()
        case.metadata.schedule_secret_deletion.assert_not_called()
    case.bundles.get_secret_bundle.assert_not_called()
