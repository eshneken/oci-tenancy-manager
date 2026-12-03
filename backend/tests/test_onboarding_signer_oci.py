"""Key-upload acceptance cannot substitute for authentication by the permanent child identity."""

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4, uuid5

import oci
import pytest
from test_onboarding_access_oci import access_case
from test_vault_writer_oci import writer_case

from otm.operations.contracts import canonical_hash
from otm.providers.creation_contracts import CreatedChildBinding
from otm.providers.onboarding_access_oci import public_fingerprint
from otm.providers.onboarding_signer_oci import (
    ChildSignerBlocked,
    ChildSignerCandidate,
    inspect_automation_signer,
)
from otm.secrets.vault_writer_oci import SecretBinding, SecretReference
from otm.tenancies.bootstrap_oci import generate_bootstrap_material


# Generate ephemeral key bytes in memory, then use actual typed receipts and SDK-shaped child reads.
def signer_case(monkeypatch, *, created_at=None):
    c = access_case()
    created_at = created_at or datetime(2026, 11, 30, tzinfo=UTC)
    material = generate_bootstrap_material()
    c.material = material
    c.pem = material.public_pem
    fingerprint = public_fingerprint(c.pem)
    key = NS(
        user_id=c.binding.user_ocid,
        fingerprint=fingerprint,
        key_value=c.pem,
        lifecycle_state="ACTIVE",
        time_created=created_at,
    )
    c.identity.list_api_keys.return_value = NS(data=[key], headers={})
    c.identity.upload_api_key.return_value = NS(data=key)
    receipts = {
        kind: c.access.create(
            kind,
            c.binding,
            c.request,
            c.targets,
            before_send=Mock(),
            capture_receipt=Mock(),
            public_pem=c.pem if kind == "key" else None,
        )
        for kind in ("group", "role", "key")
    }
    child = CreatedChildBinding(
        request_key=c.request.operation_id,
        parent_tenancy_ocid=c.scope.parent_tenancy_ocid,
        organization_id="synthetic-org",
        work_request_id="synthetic-request",
        tenancy_ocid=c.scope.tenancy_ocid,
        observed_name="syntheticchild",
        requested_home_region="us-ashburn-1",
    )
    credential = SecretReference(
        binding=SecretBinding(
            workspace_id=c.request.workspace_id,
            credential_id=uuid5(c.request.operation_id, "automation-credential"),
            purpose="automation-key",
        ),
        secret_ocid=writer_case().secret.id,
        version_number=1,
    )
    c.candidate = ChildSignerCandidate(
        child=child,
        subject=c.binding,
        request=c.request,
        credential=credential,
        material_digest=hashlib.sha256(
            material.private_pem.get_secret_value().encode()
        ).hexdigest(),
        public_key=c.pem,
        material_created_at=created_at,
        **receipts,
    )
    c.vault = Mock()
    c.vault.material.return_value = material.private_pem
    c.discovery = Mock()
    c.discovery.discover.return_value = NS(
        parent_tenancy_ocid=child.parent_tenancy_ocid,
        organization_id=child.organization_id,
        tenancies=[
            NS(tenancy_ocid=child.tenancy_ocid, name=child.observed_name, lifecycle_state="ACTIVE")
        ],
    )
    c.identity.get_tenancy.return_value = NS(
        data=NS(id=child.tenancy_ocid, name=child.observed_name, home_region_key="IAD")
    )
    c.identity.list_region_subscriptions.return_value = NS(
        data=[
            NS(is_home_region=True, status="READY", region_name="us-ashburn-1", region_key="IAD")
        ],
        headers={},
    )
    signer = oci.signer.Signer(
        child.tenancy_ocid,
        c.binding.user_ocid,
        fingerprint,
        None,
        private_key_content=material.private_pem.get_secret_value(),
    )
    c.identity.base_client.signer = c.client.base_client.signer = signer

    # Preserve the supplied real signer on both SDK doubles, as the production factory does.
    def factory(scope, signer, *args, **kwargs):
        c.identity.base_client.signer = c.client.base_client.signer = signer
        return c.writer

    c.factory = Mock(side_effect=factory)
    monkeypatch.setattr(
        "otm.providers.onboarding_signer_oci.configured_child_identity_writer", c.factory
    )
    c.clock = lambda: created_at
    c.identity.reset_mock()
    c.client.reset_mock()
    return c


# A real in-memory signer with mocked SDK clients uses only the exact permanent account/version.
def test_permanent_signer_authenticates_and_reads_exact_grants_without_mutations(monkeypatch):
    c = signer_case(monkeypatch)
    proof, users = inspect_automation_signer(
        c.candidate, c.vault, c.writer.mail_policy, c.discovery, c.clock
    )
    assert proof.candidate_hash == canonical_hash(c.candidate.model_dump(mode="json"))
    assert proof.checked_at == c.clock() and users is c.writer
    assert c.request.contact.original_email not in proof.model_dump_json()
    assert c.request.contact.effective_email not in proof.model_dump_json()
    assert "PRIVATE KEY" not in proof.model_dump_json()
    c.vault.material.assert_called_once_with(c.candidate.credential)
    actual_signer = c.factory.call_args.args[1]
    assert actual_signer.api_key == "/".join(
        (c.scope.tenancy_ocid, c.binding.user_ocid, c.candidate.key.fingerprint)
    )
    c.identity.add_user_to_group.assert_not_called()
    c.identity.upload_api_key.assert_not_called()
    c.client.create_user.assert_not_called()
    c.client.create_grant.assert_not_called()


# Wrong parent/region/scope, key bytes or current assignments cannot authorize permanent setup.
@pytest.mark.parametrize(
    "damage",
    [
        "parent",
        "organization",
        "membership",
        "name",
        "tenancy",
        "region",
        "domain",
        "digest",
        "private",
        "role",
        "group",
        "extra_key",
    ],
)
def test_permanent_signer_rejects_changed_authority_or_material(monkeypatch, damage):
    c = signer_case(monkeypatch)
    if damage == "parent":
        c.discovery.discover.return_value.parent_tenancy_ocid = "ocid1.tenancy.oc1..other"
    elif damage == "organization":
        c.discovery.discover.return_value.organization_id = "other"
    elif damage == "membership":
        c.discovery.discover.return_value.tenancies = []
    elif damage == "name":
        c.discovery.discover.return_value.tenancies[0].name = "other"
    elif damage == "tenancy":
        c.identity.get_tenancy.return_value.data.id = "ocid1.tenancy.oc1..other"
    elif damage == "region":
        c.identity.list_region_subscriptions.return_value.data[0].region_name = "us-phoenix-1"
    elif damage == "domain":
        c.writer.scope = c.scope.model_copy(update={"domain_ocid": "ocid1.domain.oc1..other"})
    elif damage == "digest":
        c.candidate = c.candidate.model_copy(update={"material_digest": "0" * 64})
    elif damage == "private":
        material = generate_bootstrap_material()
        c.vault.material.return_value = material.private_pem
        c.candidate = c.candidate.model_copy(
            update={
                "material_digest": hashlib.sha256(
                    material.private_pem.get_secret_value().encode()
                ).hexdigest()
            }
        )
    elif damage == "role":
        c.client.get_grant.return_value.data.is_fulfilled = False
    elif damage == "group":
        c.identity.get_user_group_membership.return_value.data.user_id = "ocid1.user.oc1..other"
    else:
        c.identity.list_api_keys.return_value.data.append(NS(fingerprint=":".join(["00"] * 16)))
    with pytest.raises(ChildSignerBlocked, match="CHILD_AUTOMATION_UNVERIFIED"):
        inspect_automation_signer(c.candidate, c.vault, c.writer.mail_policy, c.discovery, c.clock)
    c.identity.add_user_to_group.assert_not_called()
    c.client.create_user.assert_not_called()
    c.identity.upload_api_key.assert_not_called()
    c.client.create_grant.assert_not_called()


# Public receipt selection is closed over exact purpose, operation, identity and key fingerprint.
@pytest.mark.parametrize(
    "damage", ["purpose", "request", "credential", "credential_id", "key", "public", "subject"]
)
def test_permanent_signer_candidate_cannot_rebind_inputs(monkeypatch, damage):
    c = signer_case(monkeypatch)
    values = c.candidate.model_dump()
    if damage == "purpose":
        values["subject"]["purpose"] = "recovery"
    elif damage == "request":
        values["request"]["operation_id"] = uuid4()
    elif damage == "credential":
        values["credential"]["binding"]["purpose"] = "bootstrap-key"
    elif damage == "credential_id":
        values["credential"]["binding"]["credential_id"] = uuid4()
    elif damage == "key":
        values["key"]["kind"] = "role"
    elif damage == "public":
        values["public_key"] = generate_bootstrap_material().public_pem
    else:
        values["role"]["subject"]["user_ocid"] = "ocid1.user.oc1..other"
    with pytest.raises(ValueError):
        ChildSignerCandidate.model_validate(values)
    c.vault.material.assert_not_called()


# Even model-copy bypass cannot reach another operation's private Vault version during inspection.
def test_signer_revalidates_operation_credential_before_any_private_read(monkeypatch):
    c = signer_case(monkeypatch)
    other = c.candidate.credential.model_copy(
        update={
            "binding": c.candidate.credential.binding.model_copy(update={"credential_id": uuid4()})
        }
    )
    with pytest.raises(ChildSignerBlocked, match="^CHILD_AUTOMATION_UNVERIFIED$"):
        inspect_automation_signer(
            c.candidate.model_copy(update={"credential": other}),
            c.vault,
            c.writer.mail_policy,
            c.discovery,
            c.clock,
        )
    c.vault.material.assert_not_called()
    c.discovery.discover.assert_not_called()
    c.factory.assert_not_called()


# Stored success and human pauses cannot renew the original cryptographic material lifetime.
@pytest.mark.parametrize(
    "damage",
    ["material_missing", "upload_missing", "material_future", "upload_future", "expired", "valid"],
)
def test_original_key_lifetime_is_required_before_permanent_authority(monkeypatch, damage):
    from datetime import timedelta

    from otm.providers.automation_keys import MAXIMUM_AGE
    from otm.providers.onboarding_signer_oci import require_key_lifetime

    c = signer_case(monkeypatch)
    now = c.clock()
    candidate = c.candidate
    if damage == "material_missing":
        candidate = candidate.model_copy(update={"material_created_at": None})
    elif damage == "upload_missing":
        candidate = candidate.model_copy(
            update={"key": candidate.key.model_copy(update={"uploaded_at": None})}
        )
    elif damage == "material_future":
        candidate = candidate.model_copy(update={"material_created_at": now + timedelta(seconds=1)})
    elif damage == "upload_future":
        candidate = candidate.model_copy(
            update={
                "key": candidate.key.model_copy(update={"uploaded_at": now + timedelta(seconds=1)})
            }
        )
    elif damage == "expired":
        now += MAXIMUM_AGE
    if damage == "valid":
        require_key_lifetime(candidate, now)
    else:
        with pytest.raises(ChildSignerBlocked, match="EXPIRED_OR_UNQUALIFIED"):
            require_key_lifetime(candidate, now)
