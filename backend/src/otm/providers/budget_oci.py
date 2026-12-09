"""Acquire exact monthly USD budget facts from the bound child tenancy."""

from decimal import Decimal

from otm.financial.contracts import BudgetCycleFacts, BudgetReadResult
from otm.providers.budget import BudgetReadUnavailable
from otm.providers.read_backoff_oci import read_failure_details, retry_refresh_read


# The existing four-decimal monetary envelope preserves missing amounts and signed spend.
def money(value):
    if value is None:
        return None
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("COST_SOURCE_UNQUALIFIED")
    return f"{amount:.4f}"


# The adapter reads one exact owned budget with the child's current signer and home-region client.
class OciBudgetFacade:
    # Scope, signer material and the commit-time clock are supplied by the existing OCI runtime.
    def __init__(self, policy, budget_client, clock):
        self.policy, self.budget_client, self.clock = policy, budget_client, clock

    # Retain the same signer and client during an eligible Budget GET retry; no writes are involved.
    def read_managed_budget(self, target, stored, at, *, guard):
        writer, binding, current = self.budget_client(target.configuration, guard)
        if (
            binding.object_ocid != target.budget_ocid
            or target.source_access_binding_id != self.policy.access_binding_id
        ):
            raise ValueError("COST_TARGET_CHANGED")
        if writer.scope.billing_currency != "USD":
            raise ValueError("COST_SOURCE_UNQUALIFIED")
        try:
            data = retry_refresh_read(lambda: writer.read_owned_budget(binding), current)
        except Exception as error:
            if str(error) == "OCI_REFRESH_READ_UNVERIFIED" or read_failure_details(error)[
                "read_failure"
            ] in {"http", "network"}:
                raise BudgetReadUnavailable("COST_READ_UNAVAILABLE") from None
            raise
        current()
        return BudgetReadResult(
            budget_ocid=data.id,
            compartment_ocid=data.compartment_id,
            target_type=data.target_type,
            targets=tuple(data.targets),
            cycle_facts=BudgetCycleFacts(
                reset_period=data.reset_period,
                processing_period_type=data.processing_period_type or "UNKNOWN",
                budget_processing_period_start_offset=data.budget_processing_period_start_offset,
                start_date=data.start_date,
                end_date=data.end_date,
            ),
            amount=money(data.amount),
            actual_spend=money(data.actual_spend),
            forecasted_spend=money(data.forecasted_spend),
            time_spend_computed=data.time_spend_computed,
            captured_at=self.clock(),
        )
