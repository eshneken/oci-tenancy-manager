"""Compare automated full snapshots against the last published employee input."""

from otm.organization.csv_feed import MAX_ROWS
from otm.organization.review_rules import canonical_email

REASONS = {
    "ROW_COUNT_LOW": "Employee count is below the allowed range.",
    "ROW_COUNT_HIGH": "Employee count exceeds the allowed range.",
    "BASELINE_INVALID": "Review the manual baseline and upload a corrected full CSV.",
    "TOP_MANAGER_INVALID": "A top manager is missing or inconsistent with the mapping.",
    "TOP_MANAGER_SET_CHANGED": "The top manager set changed.",
    "REPORTING_PATH_INVALID": "A reporting path is incomplete or unmapped.",
}


# Labels and delegate edits do not change the population authorized by the manual seed.
def definition_key(config):
    return (
        config.policy.source_id,
        config.policy.population_id,
        config.policy.root_email,
        frozenset((lob.id, lob.leader_email) for lob in config.lobs),
        frozenset((merge.old_email, merge.new_email) for merge in config.identity_merges),
    )


# Track root edges separately so a retained hint cannot conceal a reporting change.
def manager_hints(records, config):
    root = config.policy.root_email
    hints = {}
    direct = set()
    for record in records:
        address = canonical_email(config, record.email)
        if address == root:
            continue
        hint = canonical_email(config, record.reported_top_manager_email)
        if canonical_email(config, record.manager_email) == root:
            direct.add(address)
            if hint == root:
                hint = address
        hints[address] = hint
    return hints, direct


# Count source rows only. Retained profiles and referenced managers cannot hide a truncated feed.
def guard_failure(baseline, records, config, candidate):
    size = len(baseline)
    minimum = (3 * size + 3) // 4
    maximum = min(MAX_ROWS, 5 * size // 4)
    if not minimum <= len(records) <= maximum:
        return {
            "code": "ROW_COUNT_LOW" if len(records) < minimum else "ROW_COUNT_HIGH",
            "baseline_rows": size,
            "received_rows": len(records),
            "minimum_rows": minimum,
            "maximum_rows": maximum,
        }
    prior, approved_direct = manager_hints(baseline, config)
    leaders = {lob.leader_email for lob in config.lobs}
    # A direct report may represent only themselves without a segment assignment.
    if not prior or any(
        hint != address if address in approved_direct else hint not in leaders
        for address, hint in prior.items()
    ):
        return {"code": "BASELINE_INVALID"}
    expected = set(prior.values())
    hints, direct = manager_hints(records, config)
    actual = set(hints.values())
    if None in actual:
        return {"code": "TOP_MANAGER_INVALID"}
    if approved_direct != direct or expected != actual:
        return {
            "code": "TOP_MANAGER_SET_CHANGED",
            "missing_managers": len((expected - actual) | (approved_direct - direct)),
            "unexpected_managers": len((actual - expected) | (direct - approved_direct)),
        }
    # A descendants-only baseline already relies on the configured root. Never use a
    # retained employee to fill a new gap or change the separate census eligibility.
    root = config.policy.root_email
    baseline_has_root = any(canonical_email(config, row.email) == root for row in baseline)
    supplied = set(candidate.employee_row_emails)
    if (config.policy.required_root_profile and baseline_has_root and root not in supplied) or any(
        item.code == "MANAGER_PROFILE_MISSING"
        and (baseline_has_root or item.affected_email != root)
        for item in candidate.diagnostics
    ):
        return {"code": "REPORTING_PATH_INVALID"}
    for person in candidate.people:
        if person.email not in supplied or person.email == config.policy.root_email:
            continue
        if person.ancestry != "resolved":
            return {"code": "REPORTING_PATH_INVALID"}
        leader = person.email if person.email in direct else person.accountable_leader_email
        if not leader:
            return {"code": "REPORTING_PATH_INVALID"}
        if hints[person.email] != leader:
            return {"code": "TOP_MANAGER_INVALID"}
    return None
