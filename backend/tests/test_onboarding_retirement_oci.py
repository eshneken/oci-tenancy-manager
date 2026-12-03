"""Temporary cleanup cannot target permanent users, another child or unrelated custody."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import ANY, Mock
from uuid import uuid4

import oci
import pytest
from test_onboarding_bootstrap_oci import handoff_case

from otm.providers.onboarding_bootstrap_oci import inspect_child_bootstrap
from otm.providers.onboarding_identity_oci import ChildUserBinding
from otm.providers.onboarding_retirement_oci import (
    ChildRetirementBlocked,
    ChildRetirementInput,
    ChildRetirementWriter,
)
from otm.tenancies.bootstrap_oci import generate_bootstrap_material


# Use an independently built handoff with a different real permanent signer and synthetic SDK state.
def retirement_case(monkeypatch, key="bootstrap_key"):
    references = Mock()
    monkeypatch.setattr(
        "otm.providers.onboarding_retirement_oci.check_temporary_references", references
    )
    c = handoff_case(monkeypatch)
    c.reference_guard = references
    c.proof, _ = inspect_child_bootstrap(
        c.child, c.handoff, c.prepared, c.vault, c.writer.mail_policy, c.discovery
    )
    c.clock = lambda: datetime(2026, 11, 30, tzinfo=UTC)
    protected = tuple(
        ChildUserBinding(
            scope=c.scope,
            purpose=purpose,
            scim_id=digit * 32,
            user_ocid="ocid1.user.oc1..synthetic" + purpose,
            user_name="otm-" + purpose,
            external_id="synthetic-" + purpose,
        )
        for purpose, digit in (("automation", "1"), ("recovery", "2"), ("owner", "3"))
    )
    material = generate_bootstrap_material()
    signer = oci.signer.Signer(
        c.scope.tenancy_ocid,
        protected[0].user_ocid,
        ":".join(["11"] * 16),
        None,
        private_key_content=material.private_pem.get_secret_value(),
    )
    c.identity.base_client.signer = c.client.base_client.signer = signer
    c.protected = protected
    for user in c.directory.values():
        user.meta = NS(version='W/"synthetic-version"')
    c.automation = NS(
        id=protected[0].scim_id,
        ocid=protected[0].user_ocid,
        active=True,
        domain_ocid=c.scope.domain_ocid,
        tenancy_ocid=c.scope.tenancy_ocid,
    )

    # Before deletion, exact SCIM reads return the original bound directory user.
    def read_user(identifier, **kwargs):
        if identifier == c.automation.id:
            return NS(data=c.automation, headers={})
        return NS(data=next(u for u in c.directory.values() if u.id == identifier), headers={})

    c.client.get_user.side_effect = read_user
    c.identity.list_users.return_value = NS(
        data=[
            NS(
                id=protected[0].user_ocid,
                compartment_id=c.scope.tenancy_ocid,
                lifecycle_state="ACTIVE",
            )
        ],
        headers={},
    )
    c.inputs = ChildRetirementInput(
        logical_key=key,
        handoff=c.proof,
        protected=protected,
        reference=c.prepared.reference if key == "bootstrap_secret" else None,
        deletion_at=c.clock() + timedelta(days=8) if key == "bootstrap_secret" else None,
    )
    if key in {"bootstrap_user", "activation_user"}:
        c.identity.list_api_keys.return_value.data = []
    c.retirement = ChildRetirementWriter(c.writer, c.vault, c.clock)
    c.before, c.capture = Mock(), Mock()
    c.identity.delete_api_key.reset_mock()
    c.client.delete_user.reset_mock()

    # The separate parent Vault writer receives the original bound reference and explicit consent.
    def retire(reference, deletion_at, clock, *, confirmed, before_send, capture_receipt):
        assert reference == c.prepared.reference and confirmed is True
        before_send()
        capture_receipt()

    c.vault.retire_bootstrap.side_effect = retire
    return c


# Exact 404s need a readable permanent account and complete native/SCIM inventories.
def set_user_absent(c, receipt):
    # The deleted target fails while the independent authorization anchor stays readable.
    def read_user(identifier, **kwargs):
        if identifier == c.automation.id:
            return NS(data=c.automation)
        raise oci.exceptions.ServiceError(404, "NotFound", {}, "synthetic absent")

    c.client.get_user.side_effect = read_user
    c.identity.get_user.side_effect = oci.exceptions.ServiceError(
        404, "NotFound", {}, "synthetic absent"
    )
    c.client.list_users.side_effect = None
    c.client.list_users.return_value = NS(data=NS(total_results=0, resources=[]))


# An unexpected activation API key requires review instead of silently deleting a changed account.
def test_activation_extra_key_blocks_before_deletion(monkeypatch):
    c = retirement_case(monkeypatch, "activation_user")
    c.identity.list_api_keys.return_value.data = [NS(fingerprint=":".join(["aa"] * 16))]
    with pytest.raises(ChildRetirementBlocked, match="NOT_SENT"):
        c.retirement.retire(c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture)
    c.before.assert_not_called()
    c.client.delete_user.assert_not_called()


# Every cleanup operation selects only the exact original identity/key, not another account by name.
@pytest.mark.parametrize(
    "key", ["bootstrap_key", "bootstrap_user", "activation_user", "bootstrap_secret"]
)
def test_retirement_writes_only_the_fixed_original_target(monkeypatch, key):
    c = retirement_case(monkeypatch, key)
    receipt = c.retirement.retire(
        c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture
    )
    c.before.assert_called_once()
    c.capture.assert_called_once_with(receipt)
    if key in {"bootstrap_user", "activation_user"}:
        c.reference_guard.assert_called_once()
    else:
        c.reference_guard.assert_not_called()
    if key == "bootstrap_key":
        c.identity.delete_api_key.assert_called_once()
        assert c.identity.delete_api_key.call_args.args[0] == c.handoff.bootstrap_user_ocid
        c.client.delete_user.assert_not_called()
        c.identity.list_api_keys.return_value.data = []
    elif key in {"bootstrap_user", "activation_user"}:
        c.client.delete_user.assert_called_once_with(
            receipt.resource_id, force_delete=True, retry_strategy=ANY
        )
        c.identity.delete_api_key.assert_not_called()
        set_user_absent(c, receipt)
    else:
        c.client.delete_user.assert_not_called()
        c.identity.delete_api_key.assert_not_called()
        c.vault.retire_bootstrap.assert_called_once()
    assert c.retirement.absent(receipt, c.inputs) == receipt
    c.client.create_user.assert_not_called()
    c.client.create_grant.assert_not_called()


# A bootstrap signer, missing consent, scope drift or extra unowned key cannot reach delete.
@pytest.mark.parametrize(
    "damage",
    ["consent", "bootstrap_signer", "domain_signer", "scope", "identity", "key", "extra_key"],
)
def test_retirement_preflight_preserves_all_accounts_on_changed_authority(monkeypatch, damage):
    c = retirement_case(monkeypatch)
    if damage == "bootstrap_signer":
        c.identity.base_client.signer.api_key = "/".join(
            (c.scope.tenancy_ocid, c.handoff.bootstrap_user_ocid, ":".join(["11"] * 16))
        )
    elif damage == "domain_signer":
        c.client.base_client.signer = object()
    elif damage == "scope":
        c.writer.scope = c.scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
    elif damage == "identity":
        c.directory[c.handoff.bootstrap_user_ocid].id = "f" * 32
    elif damage == "key":
        c.identity.list_api_keys.return_value.data[
            0
        ].key_value = generate_bootstrap_material().public_pem
    elif damage == "extra_key":
        c.identity.list_api_keys.return_value.data.append(NS(fingerprint="unknown"))
    with pytest.raises(ChildRetirementBlocked, match="OCI_TEMPORARY_RETIREMENT_NOT_SENT"):
        c.retirement.retire(
            c.inputs, consent=damage != "consent", before_send=c.before, capture_receipt=c.capture
        )
    c.before.assert_not_called()
    c.identity.delete_api_key.assert_not_called()
    c.client.delete_user.assert_not_called()
    c.vault.retire_bootstrap.assert_not_called()


# Not-found is the only accepted user absence; wrong receipts, denied reads and remaining keys hold.
@pytest.mark.parametrize(
    "damage", ["receipt", "key_remains", "denied", "user_remains", "secret_read"]
)
def test_retirement_absence_is_independent_and_exact(monkeypatch, damage):
    key = (
        "bootstrap_secret"
        if damage == "secret_read"
        else "activation_user"
        if damage in {"denied", "user_remains"}
        else "bootstrap_key"
    )
    c = retirement_case(monkeypatch, key)
    receipt = c.retirement.retire(
        c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture
    )
    if damage == "receipt":
        receipt = receipt.model_copy(update={"resource_id": "different"})
    elif damage == "denied":
        c.client.get_user.side_effect = oci.exceptions.ServiceError(
            403, "Denied", {}, "synthetic denied"
        )
    elif damage == "secret_read":
        c.vault.retired_bootstrap.side_effect = TimeoutError()
    with pytest.raises(ChildRetirementBlocked, match="OCI_TEMPORARY_RETIREMENT_UNVERIFIED"):
        c.retirement.absent(receipt, c.inputs)
    assert c.capture.call_count == 1


# Whole-account retirement cannot silently remove a newly installed unmanaged bootstrap API key.
def test_bootstrap_user_retirement_holds_for_unmanaged_keys(monkeypatch):
    c = retirement_case(monkeypatch, "bootstrap_user")
    c.identity.list_api_keys.return_value.data = [NS(fingerprint="unmanaged")]
    with pytest.raises(ChildRetirementBlocked):
        c.retirement.retire(c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture)
    c.client.delete_user.assert_not_called()


# Model-copy bypass cannot cross the immutable protected-user and operation-owned custody guards.
@pytest.mark.parametrize("damage", ["protected", "secret", "date", "unrelated_secret"])
def test_retirement_inputs_cannot_expand_targets(monkeypatch, damage):
    c = retirement_case(monkeypatch, "bootstrap_secret")
    data = c.inputs.model_dump()
    if damage == "protected":
        data["protected"][0]["user_ocid"] = c.handoff.bootstrap_user_ocid
    elif damage == "secret":
        data["reference"]["binding"]["purpose"] = "automation-key"
    elif damage == "date":
        data["deletion_at"] = None
    else:
        data["reference"]["binding"]["credential_id"] = uuid4()
    with pytest.raises(ValueError):
        ChildRetirementInput.model_validate(data)


# Denied or incomplete positive inventories cannot turn masked 404s into successful cleanup.
@pytest.mark.parametrize("damage", ["anchor", "native_missing", "native_target", "scim_target"])
def test_retirement_rejects_ambiguous_absence(monkeypatch, damage):
    c = retirement_case(monkeypatch, "activation_user")
    receipt = c.retirement.retire(
        c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture
    )
    set_user_absent(c, receipt)
    if damage == "anchor":
        c.automation.active = False
    elif damage == "native_missing":
        c.identity.list_users.return_value.data = []
    elif damage == "native_target":
        c.identity.list_users.return_value.data.append(
            NS(
                id=c.handoff.activation_user_ocid,
                compartment_id=c.scope.tenancy_ocid,
                lifecycle_state="ACTIVE",
            )
        )
    else:
        c.client.list_users.return_value.data = NS(
            total_results=1, resources=[NS(id=receipt.resource_id)]
        )
    with pytest.raises(ChildRetirementBlocked, match="OCI_TEMPORARY_RETIREMENT_UNVERIFIED"):
        c.retirement.absent(receipt, c.inputs)
    c.client.delete_user.assert_called_once()


# Optional provider versions never become request headers in cascading temporary-user deletion.
@pytest.mark.parametrize(
    "token", ['W/"synthetic-version"', "*", "", "bad\r\nheader", None, "missing_meta"]
)
def test_user_retirement_does_not_send_compare_token(monkeypatch, token):
    c = retirement_case(monkeypatch, "activation_user")
    if token == "missing_meta":
        c.directory[c.handoff.activation_user_ocid].meta = None
    else:
        c.directory[c.handoff.activation_user_ocid].meta.version = token
    c.retirement.retire(c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture)
    c.before.assert_called_once()
    c.reference_guard.assert_called_once()
    assert "if_match" not in c.client.delete_user.call_args.kwargs


# Oracle omits the optional deletion marker on healthy users; only absent or false is permitted.
@pytest.mark.parametrize("marker", [None, False, True, 0, "false"])
def test_retirement_optional_deletion_marker(monkeypatch, marker):
    c = retirement_case(monkeypatch, "activation_user")
    c.directory[c.handoff.activation_user_ocid].delete_in_progress = marker
    if marker is None or marker is False:
        c.retirement.retire(c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture)
        c.client.delete_user.assert_called_once()
    else:
        with pytest.raises(ChildRetirementBlocked):
            c.retirement.retire(
                c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture
            )
        c.client.delete_user.assert_not_called()


# The reference guard must fail before authority is consumed or a cascading delete is sent.
def test_reference_failure_prevents_user_delete(monkeypatch):
    c = retirement_case(monkeypatch, "bootstrap_user")
    c.reference_guard.side_effect = ValueError("OCI_TEMPORARY_REFERENCES_CHANGED")
    with pytest.raises(ChildRetirementBlocked, match="NOT_SENT"):
        c.retirement.retire(c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture)
    c.before.assert_not_called()
    c.capture.assert_not_called()
    c.client.delete_user.assert_not_called()


# The final exact-user read is independent of earlier discovery and fails before authority/send.
@pytest.mark.parametrize("field", ["id", "ocid", "domain_ocid", "tenancy_ocid", "active"])
def test_latest_user_binding_change_prevents_force_delete(monkeypatch, field):
    from copy import copy

    c = retirement_case(monkeypatch, "bootstrap_user")
    user = copy(c.directory[c.handoff.bootstrap_user_ocid])
    setattr(user, field, False if field == "active" else "different")
    c.client.get_user.side_effect = lambda *args, **kwargs: NS(data=user)
    with pytest.raises(ChildRetirementBlocked, match="NOT_SENT"):
        c.retirement.retire(c.inputs, consent=True, before_send=c.before, capture_receipt=c.capture)
    c.reference_guard.assert_not_called()
    c.before.assert_not_called()
    c.capture.assert_not_called()
    c.client.delete_user.assert_not_called()
