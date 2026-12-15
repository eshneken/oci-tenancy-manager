"""Numeric financial ordering and privacy-safe CI failure diagnostics."""

from decimal import Decimal

import pytest
from test_tenancy_workflow_units import attach, person, registry

from otm.financial.contracts import CostView
from otm.tenancies.directory import tenancy_directory
from otm.tenancies.views import TenancyQuery

__all__ = ["registry"]


# Sort exact numbers before paging; stale/null values and equal amounts retain stable ordering.
@pytest.mark.parametrize("column", ["actual", "budget", "forecast"])
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_monetary_sorts_before_pagination_with_unknown_last(registry, column, direction):
    owner = person(registry)
    views = {}
    expected = []
    for index in range(13):
        row, _ = attach(registry, owner, name=f"Example child {index}")
        amount = ["2.0000", "100.0000", "10.0000", "2.0000"][index % 4]
        state = "stale" if index == 11 else "current"
        value = None if index == 12 else amount
        views[row["id"]] = CostView(state=state, **{column: value})
        if state == "current" and value is not None:
            expected.append((row["id"], Decimal(value)))
    expected.sort(key=lambda item: str(item[0]))
    expected.sort(key=lambda item: item[1], reverse=direction == "desc")
    known = [item[0] for item in expected]
    unknown = sorted(set(views) - set(known), key=str)
    first = tenancy_directory(
        registry, TenancyQuery(sort=column, direction=direction, page_size=10), views
    )
    second = tenancy_directory(
        registry, TenancyQuery(sort=column, direction=direction, page=2, page_size=10), views
    )
    assert first.total == 13 and first.pages == 2
    assert [item.id for item in (*first.items, *second.items)] == known + unknown


# CI retains source test identity; private parameters and raw errors cannot appear in it.
def test_ci_failure_names_exclude_parameters_and_raw_errors(monkeypatch):
    import importlib
    from pathlib import Path
    from xml.etree.ElementTree import fromstring

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    diagnostics = importlib.import_module("run_backend_postgres_tests").failing_test_identifiers
    cases = list(
        fromstring(
            '<testsuite><testcase classname="tests.test_example" '
            'name="test_expected[private-parameter]"><failure>private SQL and credential</failure>'
            '</testcase><testcase classname="private/path" name="not a source test">'
            '<error>private raw error</error></testcase><testcase classname="tests.test_example" '
            'name="test_pass"/></testsuite>'
        )
    )
    result = diagnostics(cases)
    assert result == [
        {"module": "tests.test_example", "test": "test_expected"},
        {"module": "unknown", "test": "unknown"},
    ]
    assert all("private" not in str(row) for row in result)


# Browser diagnostics strip private path prefixes and errors, reject unknown files and bound output.
def test_ci_browser_locations_are_public_bounded_and_deduplicated(monkeypatch, tmp_path):
    import importlib
    from pathlib import Path
    from xml.etree.ElementTree import Element, SubElement

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    runner = importlib.import_module("run_backend_postgres_tests")
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)
    e2e = tmp_path / "frontend" / "e2e"
    e2e.mkdir(parents=True)
    fixture_source = "const example = true;\n" * 40
    (e2e / "financial-costs.spec.ts").write_text(fixture_source)
    (e2e / "private-person.ts").write_text(fixture_source)
    locations = runner.browser_failure_locations
    case = Element("testcase")
    failure = SubElement(case, "failure")
    failure.text = "private assertion with private data\n" + "\n".join(
        [
            "E   \x1b[2m at /private/user/frontend/e2e/financial-costs.spec.ts:38:14\x1b[0m",
            " at /private/user/frontend/e2e/financial-costs.spec.ts:38:14",
            " at /private/user/frontend/e2e/private-person.ts:7:4",
            " at /private/user/frontend/e2e/financial-costs.spec.ts:0:4",
            " at /private/user/frontend/e2e/financial-costs.spec.ts:999999:4",
            " at /private/user/frontend/e2e/financial-costs.spec.ts:38:9999",
            " at /private/user/frontend/e2e/../../private.ts:7:4",
            " at /private/user/backend/private.py:7:4",
        ]
    )
    expected = {"file": "frontend/e2e/financial-costs.spec.ts", "line": 38, "column": 14}
    assert locations([case]) == [expected]
    assert "private" not in str(locations([case]))
    assert locations([Element("testcase")]) == []
    failure.text = "\n".join(
        f" at /private/user/frontend/e2e/financial-costs.spec.ts:{n}:1" for n in range(1, 30)
    )
    assert len(locations([case])) == 10


# Report fixed failure categories without exposing any message, selector or captured state.
def test_ci_browser_failure_kinds_distinguish_timeouts(monkeypatch):
    import importlib
    from pathlib import Path
    from xml.etree.ElementTree import fromstring

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    classify = importlib.import_module("run_backend_postgres_tests").browser_failure_kinds
    cases = fromstring(
        "<testsuite><testcase><failure>Test timeout of 210000ms exceeded. "
        "private selector</failure>"
        "</testcase><testcase><failure>Timed out 5000ms waiting for expect(private selector)"
        "</failure></testcase><testcase><error>net::ERR_TOO_MANY_RETRIES private endpoint</error>"
        "</testcase><testcase><failure>unrecognized private failure</failure>"
        "</testcase></testsuite>"
    )
    assert classify(cases) == [
        "playwright_test_timeout",
        "playwright_assertion_timeout",
        "chromium_connection_retry_limit",
    ]
    assert classify(
        fromstring(
            "<testsuite><testcase><failure>Timeout: 5000ms E2E_COST_DIRECTORY_RENDER"
            " private selector</failure></testcase><testcase><failure>"
            " E2E_OVERRIDE_EDITOR_HTTP private response</failure></testcase>"
            "<testcase><failure>E2E_OWNERSHIP_TRANSFER_HTTP private response</failure>"
            "</testcase></testsuite>"
        )
    ) == [
        "playwright_assertion_timeout",
        "cost_directory_render",
        "override_editor_http",
        "ownership_transfer_http",
    ]
    assert classify(
        fromstring(
            "<testsuite><testcase><failure>Error: E2E_REQUIRED_USERS_PRESENT_AFTER_FAILURE"
            " private detail</failure></testcase></testsuite>"
        )
    ) == ["required_users_present_after_failure"]
    assert classify(
        fromstring(
            "<testsuite><testcase><failure>E2E_PENDING_REQUIRED_USERS_HTTP"
            " private response</failure></testcase><testcase><failure>"
            "E2E_PENDING_REQUIRED_USERS_RENDER private selector</failure></testcase></testsuite>"
        )
    ) == ["pending_required_users_http", "pending_required_users_render"]
    assert classify([]) == []
