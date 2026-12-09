"""Qualify the single managed Budget read and its guarded retry boundary."""

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import Mock

import oci
import pytest
from test_financial_values import NOW, example

from otm.providers.budget import BudgetReadUnavailable
from otm.providers.budget_oci import OciBudgetFacade, money


# The OCI adapter retains one materialized signer and retries only the affected budget GET.
@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "partial",
        "foreign",
        "scope",
        "currency",
        "throttled",
        "exhausted",
        "denied",
        "revoked",
        "post_read_revoked",
        "foreign_response",
    ],
)
def test_oci_budget_refresh_reads_bound_object_only(case, monkeypatch):
    c = example()
    budget = c.target.budget_ocid
    child = c.target.configuration.tenancy_ocid
    binding = NS(object_ocid=budget if case != "foreign" else "foreign")
    writer = Mock(scope=NS(billing_currency="EUR" if case == "currency" else "USD"))
    data = NS(
        id=budget,
        compartment_id=child,
        target_type="COMPARTMENT",
        targets=[child],
        reset_period="MONTHLY",
        processing_period_type="MONTH",
        budget_processing_period_start_offset=1,
        start_date=None,
        end_date=None,
        amount=25.5,
        actual_spend=0,
        forecasted_spend=Decimal("3.1254"),
        time_spend_computed=NOW,
    )
    if case == "partial":
        data.processing_period_type = None
        data.actual_spend = data.forecasted_spend = None
    guard = Mock()
    materialize = Mock(return_value=(writer, binding, guard))
    facade = OciBudgetFacade(c.policy, materialize, Mock(return_value=NOW))
    target = (
        c.target
        if case != "scope"
        else c.target.model_copy(
            update={"source_access_binding_id": c.target.configuration.tenancy_id}
        )
    )
    writer.read_owned_budget.return_value = data
    sleep = Mock()
    monkeypatch.setattr("otm.providers.read_backoff_oci.read_sleep", sleep)
    throttle = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "synthetic")
    if case in {"throttled", "revoked"}:
        writer.read_owned_budget.side_effect = [throttle, data]
    if case in {"revoked", "post_read_revoked"}:
        guard.side_effect = [None, ValueError("COST_TARGET_CHANGED")]
    if case == "exhausted":
        writer.read_owned_budget.side_effect = throttle
    if case == "denied":
        writer.read_owned_budget.side_effect = oci.exceptions.ServiceError(
            403, "Denied", {}, "synthetic"
        )
    if case == "foreign_response":
        writer.read_owned_budget.side_effect = ValueError("BASELINE_OWNERSHIP_UNVERIFIED")
    errors = {
        "foreign": "COST_TARGET_CHANGED",
        "scope": "COST_TARGET_CHANGED",
        "currency": "COST_SOURCE_UNQUALIFIED",
        "revoked": "COST_TARGET_CHANGED",
        "post_read_revoked": "COST_TARGET_CHANGED",
        "foreign_response": "BASELINE_OWNERSHIP_UNVERIFIED",
    }
    if case in errors:
        with pytest.raises(ValueError, match=errors[case]):
            facade.read_managed_budget(target, None, NOW, guard=guard)
    elif case in {"denied", "exhausted"}:
        with pytest.raises(BudgetReadUnavailable):
            facade.read_managed_budget(target, None, NOW, guard=guard)
    else:
        observed = facade.read_managed_budget(target, None, NOW, guard=guard)
        assert observed.amount == "25.5000"
        if case == "partial":
            assert observed.cycle_facts.processing_period_type == "UNKNOWN"
            assert observed.actual_spend is None and observed.forecasted_spend is None
        else:
            assert (observed.actual_spend, observed.forecasted_spend) == ("0.0000", "3.1254")
    expected_reads = (
        0
        if case in {"foreign", "scope", "currency"}
        else 4
        if case == "exhausted"
        else 2
        if case == "throttled"
        else 1
    )
    assert writer.read_owned_budget.call_count == expected_reads
    assert sleep.call_count == {"exhausted": 3, "throttled": 1, "revoked": 1}.get(case, 0)
    materialize.assert_called_once_with(target.configuration, guard)


# Non-finite OCI numeric values cannot become reportable spend.
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_oci_budget_amount_rejects_nonfinite(value):
    with pytest.raises(ValueError, match="COST_SOURCE_UNQUALIFIED"):
        money(value)
