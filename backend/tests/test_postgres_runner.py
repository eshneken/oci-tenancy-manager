"""Integration lanes retain every test and clean every ownership-labeled disposable database."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import run_backend_postgres_tests as runner


# Browser classification changes execution placement, never collection or required marker gates.
def test_lanes_cover_each_module_exactly_once():
    lanes = runner.test_lanes()
    ignored = {item.removeprefix("--ignore=") for item in lanes["database"]}
    for path in (runner.ROOT / "tests").glob("test_*.py"):
        name = "tests/" + path.name
        assert sum((name not in ignored, name in lanes["browser"], name in lanes["installer"])) == 1
    assert "tests/test_configuration_repair_browser_postgres.py" in lanes["browser"]
    assert "tests/test_notification_mailpit_postgres.py" in lanes["browser"]
    assert "tests/test_creation_dispatch_postgres.py" not in ignored
    assert lanes["installer"] == ["tests/test_sandbox_runtime_postgres.py"]


# Database credentials reach Docker only through the environment; the listener remains loopback.
def test_disposable_database_launch_is_owned_and_private(monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(runner.subprocess, "run", run)
    monkeypatch.setattr(
        runner.subprocess,
        "check_output",
        Mock(return_value=json.dumps({"5432/tcp": [{"HostPort": "54321"}]}).encode()),
    )
    credential = "synthetic"
    dsn = runner.start_database(
        "otm-owned", "otm.test.postgres", "owner", {"POSTGRES_PASSWORD": credential}, credential
    )
    command = run.call_args_list[0].args[0]
    assert "127.0.0.1::5432" in command and "otm.test.postgres=owner" in command
    assert credential not in command
    assert run.call_args_list[0].kwargs["env"] == {"POSTGRES_PASSWORD": credential}
    assert "127.0.0.1:54321/otm_backend_test" in dsn


# A second-lane startup failure still attempts label-checked cleanup for both attempted resources.
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_lane_start_cleans_all_owned_databases(tmp_path, monkeypatch, cleanup_fails):
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runner.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0)))
    monkeypatch.setattr(
        runner, "start_database", Mock(side_effect=["private-dsn", RuntimeError("START_BLOCKED")])
    )
    cleanup = Mock(side_effect=[RuntimeError("CLEANUP_BLOCKED"), None] if cleanup_fails else None)
    monkeypatch.setattr(runner, "remove_owned", cleanup)
    with pytest.raises(
        RuntimeError,
        match="OWNED_TEST_DATABASE_CLEANUP_FAILED" if cleanup_fails else "START_BLOCKED",
    ):
        runner.main()
    assert cleanup.call_count == 2
    names = [call.args[1] for call in cleanup.call_args_list]
    assert names[0].endswith("-database") and names[1].endswith("-browser")
    assert all(call.args[2] == "otm.test.postgres" for call in cleanup.call_args_list)
    assert cleanup.call_args_list[0].args[3] == cleanup.call_args_list[1].args[3]


# The test-only idle-poll override cannot accidentally alter independent Mailpit qualification.
def test_responsive_polling_rejects_other_journeys_before_startup(monkeypatch):
    import subprocess

    from test_sandbox_runtime_postgres import run_browser_runtime

    startup = Mock()
    monkeypatch.setattr(subprocess, "Popen", startup)
    with pytest.raises(ValueError, match="RESPONSIVE_POLLING_REQUIRES_SIMULATION_JOURNEY"):
        run_browser_runtime(Mock(), "e2e/email-delivery.spec.ts", responsive_polling=True)
    startup.assert_not_called()


# A failed Docker launch must identify the cause without printing registry or command details.
@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (b"toomanyrequests", "PULL_LIMIT"),
        (b"503 Service Unavailable", "REGISTRY_UNAVAILABLE"),
        (b"unfamiliar failure", "UNCLASSIFIED"),
    ],
)
def test_docker_launch_reports_only_safe_category(monkeypatch, message, reason):
    result = SimpleNamespace(returncode=125, stderr=message + b" sensitive fixture")
    monkeypatch.setattr(runner.subprocess, "run", Mock(return_value=result))
    with pytest.raises(RuntimeError, match=f"^POSTGRES_START_{reason}$"):
        runner.start_database("test", "label", "owner", {}, "synthetic")


# Registry selection must keep both official and namespaced images pinned on every runner.
@pytest.mark.parametrize("repository", ["postgres", "axllent/mailpit", "aquasec/trivy"])
def test_verification_image_preserves_digest(monkeypatch, repository):
    from otm.disposable_images import verification_image

    reference = repository + ":1@sha256:" + "a" * 64
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    assert verification_image(reference) == reference
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    prefix = "mirror.gcr.io/library/" if repository == "postgres" else "mirror.gcr.io/"
    assert verification_image(reference) == prefix + reference
