"""Recovery Console graph persists exact receipts and never repeats accepted child writes."""

import json
from unittest.mock import Mock

import pytest
from test_onboarding_console_oci import console_case
from test_setup_oci import setup_case

from otm.providers.onboarding_console_oci import KEYS
from otm.tenancies.console_setup_oci import apply_child_console
from otm.tenancies.setup_oci_contracts import ChildSetupEvidence


# Real kernel SQL/audit doubles compose the real fixed recipe with an isolated SCIM transport.
def console_setup_case(monkeypatch):
    c, provider = setup_case(), console_case()
    c.kernel.observe_read = Mock(side_effect=lambda identifier, check: check())
    c.provider = provider
    c.kernel.recovery_policy = lambda: provider.console.desired
    monkeypatch.setattr(
        "otm.tenancies.console_setup_oci.ChildConsoleWriter", Mock(return_value=provider.console)
    )
    return c


# Success records eight exact objects and one verified assignment; replay sends no mutation.
def test_console_recipe_persists_all_receipts_and_reuses_original_snapshot(monkeypatch):
    c = console_setup_case(monkeypatch)
    p = c.provider
    result = apply_child_console(
        c.kernel, c.identifier, p.writer, p.binding, p.console.desired, environment="development"
    )
    assert result.revision == "version-2"
    assert set(c.steps) == {"oci:console:" + key for key in (*KEYS, "policy")}
    assert all(
        s["state"] == "verified" and s["effect_knowledge"] == "known" for s in c.steps.values()
    )
    assert c.row["state"] == "queued" and c.row["effect_knowledge"] == "known"
    for value in c.writes:
        serialized = json.dumps(value, default=str)
        assert all(cidr not in serialized for cidr in p.console.desired.allowed_cidrs)
    before = sum(method in {"POST", "PATCH"} for _, method, _ in p.calls)
    assert before == 9
    assert (
        apply_child_console(
            c.kernel,
            c.identifier,
            p.writer,
            p.binding,
            p.console.desired,
            environment="development",
        )
        == result
    )
    assert sum(method in {"POST", "PATCH"} for _, method, _ in p.calls) == before


# Accepted IDs reconcile by GET after restart, with no duplicate network/rule/group creation.
def test_console_recipe_reconciles_accepted_object_before_advancing(monkeypatch):
    c = console_setup_case(monkeypatch)
    p, original = c.provider, c.provider.console.inspect
    p.console.inspect = Mock(side_effect=TimeoutError())
    assert (
        apply_child_console(
            c.kernel,
            c.identifier,
            p.writer,
            p.binding,
            p.console.desired,
            environment="development",
        )
        is None
    )
    assert len(c.steps) == 1
    step = c.steps["oci:console:group"]
    proof = ChildSetupEvidence.model_validate_json(json.dumps(step["last_outcome"]))
    assert proof.safe_code == "OCI_SETUP_RECEIPTED" and proof.receipt is not None
    p.console.inspect = original
    result = apply_child_console(
        c.kernel, c.identifier, p.writer, p.binding, p.console.desired, environment="development"
    )
    assert result.revision == "version-2"
    assert sum(method == "POST" for _, method, _ in p.calls) == 8


# Lost create responses retain an unknown effect; no next object or automatic second create follows.
def test_console_recipe_holds_unknown_object_without_name_adoption(monkeypatch):
    c = console_setup_case(monkeypatch)
    p = c.provider
    p.console.create = Mock(side_effect=TimeoutError())
    assert (
        apply_child_console(
            c.kernel,
            c.identifier,
            p.writer,
            p.binding,
            p.console.desired,
            environment="development",
        )
        is None
    )
    assert (
        apply_child_console(
            c.kernel,
            c.identifier,
            p.writer,
            p.binding,
            p.console.desired,
            environment="development",
        )
        is None
    )
    p.console.create.assert_called_once()
    assert len(c.steps) == 1
    assert c.steps["oci:console:group"]["last_outcome"]["safe_code"] == "OCI_SETUP_NOT_SENT"


# A receipt cannot be promoted with a different ordered rule list or policy scope.
def test_console_recipe_evidence_rejects_wrong_applied_graph(monkeypatch):
    c = console_setup_case(monkeypatch)
    p = c.provider
    apply_child_console(
        c.kernel, c.identifier, p.writer, p.binding, p.console.desired, environment="development"
    )
    step = c.steps["oci:console:policy"]
    evidence = step["last_outcome"]
    for change in (
        {"rules": []},
        {
            "scope": p.scope.model_copy(
                update={"tenancy_ocid": "ocid1.tenancy.oc1..other"}
            ).model_dump(mode="json")
        },
    ):
        with pytest.raises(ValueError):
            ChildSetupEvidence.model_validate_json(
                json.dumps({**evidence, "receipt": {**evidence["receipt"], **change}})
            )


# The actual service composes the owner-clearing recipe as a separate kernel claim and predecessor;
# replay retains original receipts and never patches the already-cleared group a second time.
def test_new_console_recipe_journals_owner_clear_before_network(monkeypatch):
    c = setup_case()
    provider = console_case(ownerless=True)
    c.kernel.observe_read = Mock(side_effect=lambda identifier, check: check())
    c.kernel.recovery_policy = lambda: provider.console.desired
    monkeypatch.setattr(
        "otm.tenancies.console_setup_oci.ChildConsoleWriter", Mock(return_value=provider.console)
    )
    assert apply_child_console(
        c.kernel,
        c.identifier,
        provider.writer,
        provider.binding,
        provider.console.desired,
        environment="development",
        temporary_owner="a" * 32,
    )
    ownership = c.steps["oci:console:group_ownership"]
    assert ownership["state"] == "verified" and ownership["effect_knowledge"] == "known"
    assert c.steps["oci:console:perimeter"]["inputs"]["prerequisites"] == [
        "oci:console:group_ownership"
    ]
    assert all(step["inputs"]["inputs"]["ownerless"] is True for step in c.steps.values())
    sent = len([1 for _, method, _ in provider.calls if method in {"POST", "PATCH"}])
    assert sent == 10
    assert apply_child_console(
        c.kernel,
        c.identifier,
        provider.writer,
        provider.binding,
        provider.console.desired,
        environment="development",
        temporary_owner="a" * 32,
    )
    assert len([1 for _, method, _ in provider.calls if method in {"POST", "PATCH"}]) == sent
