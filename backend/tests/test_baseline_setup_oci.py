"""The full baseline sequence retains per-object IDs and resumes only incomplete verification."""

from unittest.mock import Mock

from test_onboarding_baseline_oci import baseline_case
from test_setup_oci import setup_case

from otm.tenancies.baseline_setup_oci import apply_child_baseline


# Actual adapters and claim kernel compose against synthetic SDK responses and compiled SQL doubles.
def test_full_baseline_pipeline_resumes_exact_object_after_readback_outage():
    c, b = setup_case(), baseline_case()
    factory = Mock(return_value=b.writer)
    b.quotas.get_quota.side_effect = TimeoutError("synthetic readback outage")
    assert (
        apply_child_baseline(
            c.kernel, c.identifier, c.child.scope, b.scope, b.writer.baseline, factory
        )
        is None
    )
    assert c.row["effect_knowledge"] == "unknown"
    b.identity.create_policy.assert_called_once()
    b.quotas.create_quota.assert_called_once()
    b.budgets.create_budget.assert_not_called()
    b.quotas.get_quota.side_effect = None
    complete = apply_child_baseline(
        c.kernel, c.identifier, c.child.scope, b.scope, b.writer.baseline, factory
    )
    assert set(complete) == set(b.writer.keys())
    assert c.row["state"] == "queued" and c.row["effect_knowledge"] == "known"
    assert len(c.steps) == len(b.writer.keys())
    for creator in b.creators.values():
        creator.assert_called_once()
    assert all(step["state"] == "verified" for step in c.steps.values())
    assert complete["tag:Environment"].parent_ocid == complete["namespace"].object_ocid
    assert complete["default:Environment"].parent_ocid == complete["tag:Environment"].object_ocid
    assert (
        apply_child_baseline(
            c.kernel, c.identifier, c.child.scope, b.scope, b.writer.baseline, factory
        )
        == complete
    )
    for creator in b.creators.values():
        creator.assert_called_once()


# A factory cannot use a different pinned recipe or target scope behind an approved plan.
def test_baseline_factory_scope_mismatch_stops_before_any_mutation():
    import pytest

    c, b = setup_case(), baseline_case()
    wrong = b.scope.model_copy(update={"tenancy_ocid": "ocid1.tenancy.oc1..other"})
    with pytest.raises(ValueError, match="OCI_BASELINE_FACTORY_CHANGED"):
        apply_child_baseline(
            c.kernel, c.identifier, c.child.scope, wrong, b.writer.baseline, lambda *args: b.writer
        )
    assert c.steps == {}
    for creator in b.creators.values():
        creator.assert_not_called()
