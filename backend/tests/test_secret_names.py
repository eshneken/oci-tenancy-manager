"""Console names stay readable while legacy metadata and immutable ownership remain stable."""

import hashlib
from uuid import UUID

import pytest

from otm.secrets.names import managed_secret_name
from otm.secrets.vault_writer_oci import SecretBinding


# Each purpose has a readable predictable name, independent of credential rotation attempt IDs.
@pytest.mark.parametrize("purpose", ["bootstrap-key", "automation-key", "recovery-password"])
@pytest.mark.parametrize("name", ["exampletenancy", "a", "a" * 50, "synthetic-child-1"])
def test_new_secret_names_include_frozen_tenancy(purpose, name):
    binding = SecretBinding(
        workspace_id="synthetic", credential_id=UUID(int=1), purpose=purpose, tenancy_name=name
    )
    assert binding.name == f"otm-{purpose}-{name}"
    assert binding.name == managed_secret_name(binding.credential_id, purpose, tenancy_name=name)
    assert len(binding.name) <= 72


# Reject unverified labels; never convert employee data, paths or aliases into names.
@pytest.mark.parametrize(
    "name",
    [
        "",
        "A",
        "example.test",
        "owner@example.test",
        "a/b",
        "a b",
        "-child",
        "child-",
        "a\n",
        "a" * 51,
        7,
        [],
        "../tenancy",
    ],
)
def test_unsafe_secret_tenancy_names_reject(name):
    with pytest.raises(ValueError):
        managed_secret_name(UUID(int=1), "bootstrap-key", tenancy_name=name)
    with pytest.raises(ValueError):
        SecretBinding(
            workspace_id="synthetic",
            credential_id=UUID(int=1),
            purpose="bootstrap-key",
            tenancy_name=name,
        )


# New optional descriptive metadata must not change any historical JSON byte or ownership hash.
def test_legacy_binding_serialization_and_marker_remain_exact():
    original = (
        '{"workspace_id":"synthetic",'
        '"credential_id":"00000000-0000-0000-0000-000000000001","purpose":"bootstrap-key"}'
    )
    legacy = SecretBinding.model_validate_json(original)
    expected = hashlib.sha256(original.encode()).hexdigest()
    assert legacy.model_dump_json() == original and legacy.marker == expected
    assert legacy.name == "otm-bootstrap-key-" + expected[:32]
    named = SecretBinding(**legacy.model_dump(), tenancy_name="exampletenancy")
    assert named.marker == legacy.marker and named.name == "otm-bootstrap-key-exampletenancy"
    assert SecretBinding.model_validate_json(named.model_dump_json()) == named


# Bootstrap retries keep the readable tenancy while independent operation identities cannot collide.
def test_bootstrap_attempt_suffix_preserves_historical_names_and_marker():
    old = SecretBinding(
        workspace_id="synthetic",
        credential_id=UUID(int=1),
        purpose="bootstrap-key",
        tenancy_name="exampletenancy",
    )
    fresh = old.model_copy(update={"name_version": 2})
    other = SecretBinding(
        workspace_id="synthetic",
        credential_id=UUID("12345678-1234-4234-8234-123456789abc"),
        purpose="bootstrap-key",
        tenancy_name="exampletenancy",
        name_version=2,
    )
    assert old.name == "otm-bootstrap-key-exampletenancy"
    assert fresh.name == old.name + "-" + old.credential_id.hex[:12]
    assert fresh.marker == old.marker
    assert other.name != fresh.name
    assert "name_version" not in old.model_dump_json()
    assert SecretBinding.model_validate_json(fresh.model_dump_json()) == fresh


# Permanent credentials and old opaque bindings cannot silently change naming conventions.
@pytest.mark.parametrize(
    "purpose,tenancy",
    [
        ("automation-key", "exampletenancy"),
        ("recovery-password", "exampletenancy"),
        ("bootstrap-key", None),
    ],
)
def test_attempt_name_mode_rejects_unrelated_bindings(purpose, tenancy):
    with pytest.raises(ValueError, match="VAULT_SECRET_NAME_MODE_INVALID"):
        SecretBinding(
            workspace_id="synthetic",
            credential_id=UUID(int=1),
            purpose=purpose,
            tenancy_name=tenancy,
            name_version=2,
        )
