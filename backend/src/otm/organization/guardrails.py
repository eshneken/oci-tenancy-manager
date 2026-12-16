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


# Normalize direct leaders who report the root as their own top manager.
def manager_hints(records, config):
    root = config.policy.root_email
    hints = {}
    for record in records:
        address = canonical_email(config, record.email)
        if address == root:
            continue
        hint = canonical_email(config, record.reported_top_manager_email)
        if hint == root and canonical_email(config, record.manager_email) == root:
            hint = address
        hints[address] = hint
    return hints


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
    expected = set(manager_hints(baseline, config).values())
    if not expected or not expected.issubset({lob.leader_email for lob in config.lobs}):
        return {"code": "BASELINE_INVALID"}
    hints = manager_hints(records, config)
    actual = set(hints.values())
    if None in actual:
        return {"code": "TOP_MANAGER_INVALID"}
    if expected != actual:
        return {
            "code": "TOP_MANAGER_SET_CHANGED",
            "missing_managers": len(expected - actual),
            "unexpected_managers": len(actual - expected),
        }
    # Retained historical profiles must not silently complete a truncated incoming path.
    if any(item.code == "MANAGER_PROFILE_MISSING" for item in candidate.diagnostics):
        return {"code": "REPORTING_PATH_INVALID"}
    supplied = set(candidate.employee_row_emails)
    for person in candidate.people:
        if person.email not in supplied or person.email == config.policy.root_email:
            continue
        if person.ancestry != "resolved" or not person.accountable_leader_email:
            return {"code": "REPORTING_PATH_INVALID"}
        if hints[person.email] != person.accountable_leader_email:
            return {"code": "TOP_MANAGER_INVALID"}
    return None
