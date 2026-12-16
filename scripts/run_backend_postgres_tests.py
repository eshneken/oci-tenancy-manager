"""Run production database tests only in a fresh, owned loopback PostgreSQL container."""

import argparse
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from docker_test_resources import MAILPIT_IMAGE, docker_failure, pull_test_image, remove_owned
from process_groups import run_python_group

from otm.disposable_images import POSTGRES_IMAGE, verification_image

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ROOT = PROJECT_ROOT / "backend"


# Expose bounded source-style identifiers; parameters, failures, SQL and credentials stay private.
def failing_test_identifiers(cases):
    failing_tests = []
    for case in cases:
        if any(case.find(kind) is not None for kind in ("failure", "error", "skipped")):
            module = case.get("classname", "")
            name = case.get("name", "").split("[", 1)[0]
            failing_tests.append(
                {
                    "module": module
                    if len(module) <= 160 and re.fullmatch(r"tests\.[A-Za-z0-9_.]+", module)
                    else "unknown",
                    "test": name
                    if len(name) <= 160 and re.fullmatch(r"test_[A-Za-z0-9_]+", name)
                    else "unknown",
                }
            )
            # Only emit fixed stage labels. JUnit text may contain private paths and credentials.
            for error in case.findall("error"):
                message = error.get("message", "")
                for phase in ("setup", "teardown"):
                    if message.startswith(f"failed on {phase}"):
                        failing_tests[-1]["phase"] = phase
                for stage in (
                    "NETWORK_FAILED",
                    "START_FAILED",
                    "INSPECT_FAILED",
                    "HTTP_NOT_READY",
                    "SMTP_NOT_READY",
                    "CLEANUP_FAILED",
                ):
                    if "MAIL_CAPTURE_" + stage in (error.text or ""):
                        failing_tests[-1]["mail_capture"] = stage
    return failing_tests


# Reveal only bounded locations in known public browser sources, never raw assertion/context text.
def browser_failure_locations(cases):
    names = {
        "auth.spec.ts",
        "corporate-sign-in.spec.ts",
        "oci-discovery.spec.ts",
        "oci-onboarding.spec.ts",
        "automation-replacement-refresh.spec.ts",
        "oci-recovery-repair.spec.ts",
        "oci-shared-member.spec.ts",
        "oci-tenancy-deletion.spec.ts",
        "administrator-onboarding.spec.ts",
        "signing-key-rotation.spec.ts",
        "simulation.spec.ts",
        "financial-costs.spec.ts",
        "configuration-drift.spec.ts",
        "recovery-network.spec.ts",
        "recovery-access.ts",
        "email-delivery.spec.ts",
        "operation-responsibility.spec.ts",
        "mapping-helpers.ts",
        "configuration-updates.ts",
        "tenancy-overrides.ts",
        "select-audit.ts",
        "baseline-authoring.ts",
        "configuration-drift.ts",
        "shared-membership.ts",
        "ownership-transfer.ts",
        "required-user-observation.ts",
    }
    pattern = re.compile(
        r"^\s*(?:E\s+)?at\s+[^\r\n]*?frontend[/\\]e2e[/\\]"
        r"([a-z0-9][a-z0-9.-]{0,80}\.ts):([1-9][0-9]{0,5}):([1-9][0-9]{0,3})\)?\s*$",
        re.MULTILINE,
    )
    locations = []
    for case in cases:
        for kind in ("failure", "error"):
            failure = case.find(kind)
            if failure is None:
                continue
            text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", failure.text or "")
            for match in pattern.finditer(text):
                name, line, column = match.groups()
                if name not in names:
                    continue
                # Bound numeric positions to public source too, rather than echoing arbitrary IDs.
                try:
                    lines = (PROJECT_ROOT / "frontend" / "e2e" / name).read_text().splitlines()
                except OSError:
                    continue
                if int(line) > len(lines) or int(column) > len(lines[int(line) - 1]) + 1:
                    continue
                location = {
                    "file": "frontend/e2e/" + name,
                    "line": int(line),
                    "column": int(column),
                }
                if location not in locations:
                    locations.append(location)
                if len(locations) >= 10:
                    return locations
    return locations


# Classify known Playwright failures without publishing assertion text or browser state.
def browser_failure_kinds(cases):
    patterns = {
        "playwright_test_timeout": r"\bTest timeout of [1-9][0-9]{0,7}ms exceeded\.",
        "playwright_assertion_timeout": (
            r"\b(?:Timed out [1-9][0-9]{0,7}ms waiting for expect\(|Timeout:\s+[1-9][0-9]{0,7}ms\b)"
        ),
        "cost_directory_http": r"\bE2E_COST_DIRECTORY_HTTP\b",
        "cost_directory_tenancy": r"\bE2E_COST_DIRECTORY_TENANCY\b",
        "cost_directory_state": r"\bE2E_COST_DIRECTORY_STATE\b",
        "cost_directory_render": r"\bE2E_COST_DIRECTORY_RENDER\b",
        "override_editor_http": r"\bE2E_OVERRIDE_EDITOR_HTTP\b",
        "override_editor_baseline": r"\bE2E_OVERRIDE_EDITOR_BASELINE\b",
        "override_editor_editable": r"\bE2E_OVERRIDE_EDITOR_EDITABLE\b",
        "override_editor_render": r"\bE2E_OVERRIDE_EDITOR_RENDER\b",
        "ownership_transfer_http": r"\bE2E_OWNERSHIP_TRANSFER_HTTP\b",
        "ownership_transfer_completion": r"\bE2E_OWNERSHIP_TRANSFER_COMPLETION\b",
        "override_dialog_entry_focus": r"\bE2E_OVERRIDE_DIALOG_ENTRY_FOCUS\b",
        "override_dialog_close_route": r"\bE2E_OVERRIDE_DIALOG_CLOSE_ROUTE\b",
        "override_dialog_return_focus": r"\bE2E_OVERRIDE_DIALOG_RETURN_FOCUS\b",
        "document_navigation_aborted": r"\bnet::ERR_ABORTED\b",
        "document_connection_refused": r"\bnet::ERR_CONNECTION_REFUSED\b",
        "document_connection_reset": r"\bnet::ERR_CONNECTION_RESET\b",
        "chromium_connection_retry_limit": r"\bnet::ERR_TOO_MANY_RETRIES\b",
        "pending_onboarding_http": r"\bE2E_PENDING_ONBOARDING_HTTP\b",
        "pending_onboarding_tenancy": r"\bE2E_PENDING_ONBOARDING_TENANCY\b",
        "pending_required_users_request": r"\bE2E_PENDING_REQUIRED_USERS_REQUEST\b",
        "pending_required_users_http": r"\bE2E_PENDING_REQUIRED_USERS_HTTP\b",
        "pending_required_users_state": r"\bE2E_PENDING_REQUIRED_USERS_STATE\b",
        "pending_required_users_records": r"\bE2E_PENDING_REQUIRED_USERS_RECORDS\b",
        "pending_required_users_render": r"\bE2E_PENDING_REQUIRED_USERS_RENDER\b",
        "required_users_projection_unavailable": r"\bE2E_REQUIRED_USERS_PROJECTION_UNAVAILABLE\b",
        "required_users_check_pending": r"\bE2E_REQUIRED_USERS_CHECK_PENDING\b",
        "required_users_result_not_current": r"\bE2E_REQUIRED_USERS_RESULT_NOT_CURRENT\b",
        "required_users_result_not_present": r"\bE2E_REQUIRED_USERS_RESULT_NOT_PRESENT\b",
        "required_users_present_after_failure": r"\bE2E_REQUIRED_USERS_PRESENT_AFTER_FAILURE\b",
    }
    failures = [
        item.text or "" for case in cases for item in case if item.tag in {"failure", "error"}
    ]
    return [
        kind
        for kind, pattern in patterns.items()
        if any(re.search(pattern, text) for text in failures)
    ]


# Start only an ownership-labeled, loopback-bound disposable database; return its private DSN.
def start_database(container_name, label, owner, env, password):
    launch = subprocess.run(
        [
            "docker",
            "run",
            "--detach",
            "--rm",
            "--name",
            container_name,
            "--label",
            label + "=" + owner,
            "--env",
            "POSTGRES_PASSWORD",
            "--env",
            "POSTGRES_USER=otm_test",
            "--env",
            "POSTGRES_DB=otm_backend_test",
            "--publish",
            "127.0.0.1::5432",
            POSTGRES_IMAGE,
        ],
        env=env,
        check=False,
        capture_output=True,
    )
    if launch.returncode:
        raise RuntimeError("POSTGRES_START_" + docker_failure(launch.stderr))
    for _ in range(60):
        ready = subprocess.run(
            [
                "docker",
                "exec",
                container_name,
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "otm_test",
            ],
            capture_output=True,
            check=False,
        )
        if ready.returncode == 0:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("Disposable PostgreSQL did not become ready")
    output = subprocess.check_output(
        [
            "docker",
            "inspect",
            "--format",
            "{{json .NetworkSettings.Ports}}",
            container_name,
        ]
    )
    port = json.loads(output)["5432/tcp"][0]["HostPort"]
    return f"postgresql+psycopg://otm_test:{password}@127.0.0.1:{port}/otm_backend_test"


# Partition slow browser journeys from SQL work without omitting any other marked test module.
def test_lanes():
    installer = "tests/test_sandbox_runtime_postgres.py"
    browsers = sorted(
        {"tests/" + path.name for path in (ROOT / "tests").glob("*_browser_postgres.py")}
        | {"tests/test_notification_mailpit_postgres.py"}
    )
    return {
        "database": ["--ignore=" + path for path in [installer, *browsers]],
        "browser": browsers,
        "installer": [installer],
    }


# Run all integration lanes locally or one selected hosted lane, then remove its owned containers.
def main(lane_name=None) -> int:
    artifacts = PROJECT_ROOT / ".local-dev/quality"
    artifacts.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="backend-postgres-", dir=artifacts))
    owner = uuid4().hex
    container_name = "otm-backend-test-" + owner[:12]
    label = "otm.test.postgres"
    password = secrets.token_hex(24)
    # Explicit connection values plus removal of inherited libpq overrides protect the target.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.pop("PYTEST_ADDOPTS", None)
    env["POSTGRES_PASSWORD"] = password
    launched = []
    try:
        if os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted":
            pull_test_image(POSTGRES_IMAGE)
            pull_test_image(verification_image(MAILPIT_IMAGE))
        # Rebuild the exact locked frontend so browser tests cannot pass against stale assets.
        build_environment = {
            key: value
            for key, value in env.items()
            if not key.startswith("OTM_") and key != "POSTGRES_PASSWORD"
        }
        with (directory / "frontend-build.log").open("w") as log:
            for arguments in (
                ["npm", "ci", "--ignore-scripts"],
                ["npm", "run", "contracts:check"],
                ["npm", "run", "build"],
            ):
                built = subprocess.run(
                    arguments,
                    cwd=PROJECT_ROOT / "frontend",
                    env=build_environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
                if built.returncode:
                    summary = {
                        "status": "fail",
                        "stage": "frontend-build",
                        "exit": built.returncode,
                    }
                    (directory / "summary.json").write_text(json.dumps(summary) + "\n")
                    print(json.dumps(summary))
                    return 1
        connections = {}
        lanes = test_lanes()
        if lane_name is not None:
            lanes = {lane_name: lanes[lane_name]}
        for lane in lanes:
            if lane == "installer":
                continue
            name = container_name + "-" + lane
            launched.append(name)
            connections[lane] = start_database(name, label, owner, env, password)
        # Frontend dependencies are built once above. Browser lanes consume that fixed build.
        # Each database gets independent migrations; installer scenarios own their own runtimes.
        started_ms = time.time_ns() // 1_000_000
        deadline = time.monotonic() + 900

        # Bound all lanes by the original aggregate deadline and isolate all private output.
        def run_lane(name, selection):
            lane_env = env.copy()
            lane_env.pop("OTM_BACKEND_TEST_DATABASE_URL", None)
            if name != "installer":
                lane_env["OTM_BACKEND_TEST_DATABASE_URL"] = connections[name]
            return run_python_group(
                [
                    "-m",
                    "pytest",
                    "-q",
                    "-m",
                    "postgres",
                    "--tb=short",
                    *selection,
                    "--junitxml=" + str(directory / (name + ".xml")),
                    "--basetemp=" + str(directory / "tmp" / name),
                ],
                cwd=ROOT,
                env=lane_env,
                timeout=max(0, deadline - time.monotonic()),
            )

        (directory / "tmp").mkdir()
        with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            futures = {
                name: pool.submit(run_lane, name, selection) for name, selection in lanes.items()
            }
            results = {name: future.result() for name, future in futures.items()}
        ended_ms = time.time_ns() // 1_000_000
        cases = []
        evidence_valid = True
        for name, result in results.items():
            (directory / (name + ".log")).write_text(result.stdout.replace(password, "[REDACTED]"))
            try:
                lane_cases = list(ElementTree.parse(directory / (name + ".xml")).iter("testcase"))
                evidence_valid = evidence_valid and bool(lane_cases)
                cases.extend(lane_cases)
            except (OSError, ParseError, DefusedXmlException):
                evidence_valid = False
        counts = {
            kind: sum(case.find(kind) is not None for case in cases)
            for kind in ("failure", "error", "skipped")
        }
        passed = (
            all(result.returncode == 0 and not result.timed_out for result in results.values())
            and evidence_valid
            and bool(cases)
            and not any(counts.values())
        )
        failing_tests = failing_test_identifiers(cases)
        summary = {
            "status": "pass" if passed else "fail",
            "failing_tests": failing_tests,
            "browser_failure_locations": browser_failure_locations(cases),
            "browser_failure_kinds": browser_failure_kinds(cases),
            # Keep symptoms paired with the failing source when several browser cases fail together.
            "browser_failures": [
                {"locations": locations, "kinds": browser_failure_kinds([case])}
                for case in cases
                if (locations := browser_failure_locations([case]))
            ],
            "tests": len(cases),
            **counts,
            "pytest_exit": {name: result.returncode for name, result in results.items()},
            "timed_out": any(result.timed_out for result in results.values()),
            "valid_test_evidence": evidence_valid and bool(cases),
            "database": "disposable Docker PostgreSQL 18.7",
            "persistent_database_used": False,
            "frontend_built_from_current_source": True,
            "browser_integration_included": "browser" in lanes or "installer" in lanes,
            "artifacts": str(directory.relative_to(PROJECT_ROOT)),
        }
    finally:
        try:
            # Scrub all owned disposable runtime credentials, including installer qualification DBs.
            disposable_credentials = {password}
            for state_path in (directory / "tmp").rglob("state.json"):
                try:
                    state = json.loads(state_path.read_text())
                    disposable_credentials.update(
                        value
                        for key, value in state.items()
                        if key in {"owner_password", "api_password", "worker_password"}
                        and isinstance(value, str)
                        and value
                    )
                except (OSError, ValueError, AttributeError):
                    continue
            # Short tracebacks plus exact redaction retain failures without connection arguments.
            for path in directory.rglob("*"):
                if path.is_file() and path.suffix in {".log", ".xml"}:
                    content = path.read_text(errors="replace")
                    for credential in disposable_credentials:
                        content = content.replace(credential, "[REDACTED]")
                    path.write_text(content)
        finally:
            # Report cleanup must never prevent removal of the container owned by this run.
            cleanup_failures = []
            for name in launched:
                try:
                    remove_owned("docker", name, label, owner)
                except Exception:
                    cleanup_failures.append(name)
            if cleanup_failures:
                raise RuntimeError("OWNED_TEST_DATABASE_CLEANUP_FAILED") from None
    (directory / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    if passed and lane_name and env.get("GITHUB_OUTPUT"):
        with Path(env["GITHUB_OUTPUT"]).open("a") as outputs:
            outputs.write(f"{lane_name}={started_ms},{ended_ms}\n")
    print(json.dumps(summary))
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=tuple(test_lanes()))
    raise SystemExit(main(parser.parse_args().lane))
