"""Verify exact OCI name reservations and safe canonical Console rename reconciliation."""

from types import SimpleNamespace as NS

import pytest
from test_recovery_replacement_oci import replacement_case

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_console_oci import ChildConsoleBlocked, ChildConsoleObjectDrift
from otm.providers.recovery_console_names_oci import check_console_names, rename_console_object


# Only an exact receipted occupant passes a complete, authorized inventory check.
@pytest.mark.parametrize(
    ("fault", "error"),
    [
        (None, None),
        ("foreign", "NAME_OCCUPIED"),
        ("duplicate", "NAME_OCCUPIED"),
        ("filtered", "NAME_OCCUPIED"),
        ("truncated", "INVENTORY_UNVERIFIED"),
        ("malformed", "INVENTORY_UNVERIFIED"),
    ],
)
def test_console_name_inventory_enforces_exact_scope(fault, error):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    receipt = c.receipts["group"]
    row = dict(c.objects["Groups", receipt.resource_id])
    name = row["displayName"]
    if fault == "foreign":
        row["domainOcid"] = "unexpected"
    elif fault == "filtered":
        row["displayName"] = "different-group"
    records = [row, row] if fault == "duplicate" else [row]
    count = 2 if fault == "truncated" else len(records)
    response = None if fault == "malformed" else {"Resources": records, "totalResults": count}
    reader.client.base_client.call_api.side_effect = None
    reader.client.base_client.call_api.return_value = NS(status=200, data=response)
    if error:
        with pytest.raises(ValueError, match=error):
            check_console_names(reader, ("group", "displayName", name, receipt))
    else:
        check_console_names(reader, ("group", "displayName", name, receipt))


# Read-only reconciliation accepts only the exact canonical field value on the sealed object.
@pytest.mark.parametrize(
    "mode", ["already_named", "unknown_ack", "foreign_id", "foreign_name", "receipt"]
)
def test_canonical_name_reconciliation_never_repeats_patch(mode):
    c = replacement_case(ownerless=True)
    reader = c.provider.console_writer(c.subject, c.plan.request.operation_id, reading=True)
    receipt = c.receipts["group"]
    field, canonical = reader.resource_name("group", canonical=True)
    previous = reader.resource_name("group")[1]
    live = c.objects["Groups", receipt.resource_id]
    if mode == "foreign_id":
        live["ocid"] = "ocid1.group.oc1..syntheticchanged"
    elif mode == "foreign_name":
        live[field] = "unrelated-name"

    # A fenced write with a missing acknowledgement starts directly at positive readback.
    def step(name, mutate, verify, *, reconcile, observe):
        assert reconcile
        if mode == "already_named":
            return observe()
        if mode == "receipt":
            return verify(receipt.model_copy(update={"payload_hash": "f" * 64}))
        return verify(None)

    before = len(c.calls)
    if mode in {"already_named", "unknown_ack"}:
        assert rename_console_object(reader, receipt, previous, {field: canonical}, field, step)
    elif mode == "receipt":
        with pytest.raises(ValueError, match="NAME_CUSTODY_CHANGED"):
            rename_console_object(reader, receipt, previous, {field: canonical}, field, step)
    else:
        with pytest.raises(ChildConsoleBlocked, match="READ_UNVERIFIED"):
            rename_console_object(reader, receipt, previous, {field: canonical}, field, step)
    assert all(method == "GET" for _, method, _ in c.calls[before:])


# Legacy receipts permit the canonical alias on the same exact group and members.
def test_legacy_sealed_group_has_only_one_canonical_alias():
    c = replacement_case(ownerless=True)
    writer = c.provider.console_writer(c.binding, c.plan.request.operation_id, reading=True)
    writer.legacy_canonical_names = True
    field, canonical = writer.resource_name("group", canonical=True)
    receipt = c.receipts["group"]
    live = c.objects["Groups", receipt.resource_id]
    payload = writer.payload("group", {})
    legacy = receipt.model_copy(update={"payload_hash": canonical_hash(payload)})
    assert writer.inspect(legacy, {}) == legacy
    owner_receipt = c.receipts["group_ownership"]
    assert writer.inspect(owner_receipt, {"group": legacy}) == owner_receipt
    writer.read_values.clear()
    live[field] = "another-group"
    with pytest.raises(ChildConsoleObjectDrift, match="READBACK_CHANGED"):
        writer.inspect(legacy, {})
