"""Release orchestration tests use synthetic API/scanner evidence and never publish images."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location(
    "build_release", SCRIPTS / "build_application_release.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
ROOT = SCRIPTS.parent


# Restore CLI umask changes so unrelated permission tests retain their intended fixture modes.
@pytest.fixture(autouse=True)
def preserve_umask():
    previous = os.umask(0o077)
    os.umask(previous)
    try:
        yield
    finally:
        os.umask(previous)


# Zeroed explicit file metadata prevents local owner/time changes and private workspace inclusion.
def test_deployment_bundle_is_deterministic_and_public(tmp_path, monkeypatch):
    first, schema_hash = MODULE.deployment_source()
    assert MODULE.deployment_source() == (first, schema_hash)
    with tarfile.open(fileobj=io.BytesIO(first)) as archive:
        assert set(archive.getnames()) == {*MODULE.BUNDLE_FILES, "application-settings.schema.json"}
        assert all(item.mode == 0o444 and item.uid == 0 and item.mtime == 0 for item in archive)
        schema = json.load(archive.extractfile("application-settings.schema.json"))
        assert schema["title"] == "ApplicationSettings"
    assert len(schema_hash) == 64


# Scanner and SBOM writes are synthetic; every command remains observable without Docker/network.
def scan_fixture(tmp_path, monkeypatch, *, role="application", fault=None):
    findings = [{"VulnerabilityID": "CVE-2099-0001"}] if fault == "vulnerable" else []
    results = [
        {"Class": "os-pkgs", "Type": "alpine", "Vulnerabilities": findings},
        {"Class": "lang-pkgs", "Type": "python-pkg", "Vulnerabilities": []},
    ]
    if fault == "missing_os":
        results.pop(0)
    elif fault == "missing_language":
        results.pop()
    elif fault == "malformed":
        results[0]["Vulnerabilities"] = {}
    elif fault == "nonlist":
        results = {}
    elif fault == "none":
        results = [None]
    (tmp_path / (role + "-scan.json")).write_text(json.dumps({"Results": results}))
    sbom = {"bomFormat": "CycloneDX", "components": [{"name": "synthetic"}]}
    if fault == "sbom":
        sbom["components"] = []
    (tmp_path / (role + ".cdx.json")).write_text(json.dumps(sbom))
    runner = Mock(return_value="")
    monkeypatch.setattr(MODULE, "command", runner)
    return runner


# Both scan coverage dimensions and complete inventories are required on the actual release bytes.
@pytest.mark.parametrize(
    "fault",
    [None, "missing_os", "missing_language", "malformed", "nonlist", "none", "vulnerable", "sbom"],
)
def test_application_scanning_is_fail_closed(tmp_path, monkeypatch, fault):
    runner = scan_fixture(tmp_path, monkeypatch, fault=fault)
    if fault:
        with pytest.raises(ValueError, match="RELEASE_(SCAN|IMAGE|SBOM)"):
            MODULE.scan_image("example/image:synthetic", tmp_path, "application")
    else:
        fingerprint, accepted = MODULE.scan_image(
            "example/image:synthetic", tmp_path, "application"
        )
        assert len(fingerprint) == 64 and accepted == ()
        assert not any("--ignore-unfixed" in call.args[0] for call in runner.call_args_list)


# The helper never supplies shell=True, ignores exit status or leaks captured command output.
def test_bounded_commands_fail_without_raw_output(monkeypatch, capsys):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b" synthetic ", b""))
    monkeypatch.setattr(MODULE.subprocess, "run", run)
    assert MODULE.command(["docker", "version"]) == "synthetic"
    assert run.call_args.kwargs["timeout"] == 600
    assert "shell" not in run.call_args.kwargs
    run.return_value = subprocess.CompletedProcess(
        [], 1, b"untrusted-output", b"429 private details"
    )
    with pytest.raises(ValueError, match="^RELEASE_COMMAND_FAILED$"):
        MODULE.command(["docker", "version"])
    assert json.loads(capsys.readouterr().out) == {"docker_failure": "PULL_LIMIT"}


# API transport uses verified TLS and a bounded read; fake tokens never reach a network.
def test_github_transport_is_fixed_and_verified(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    opener = Mock(return_value=io.BytesIO(b'{"id":1}'))
    monkeypatch.setattr(MODULE.urllib.request, "urlopen", opener)
    assert MODULE.github_json("/repos/example/atlas/actions/runs/1") == {"id": 1}
    assert opener.call_args.args[0].full_url.startswith("https://api.github.com/repos/")
    assert opener.call_args.kwargs["context"].check_hostname is True
    assert opener.call_args.kwargs["timeout"] == 25


# A publishing job cannot be triggered by PR artifacts or upload its private output directory.
def test_workflow_trust_permissions_and_allowlisted_artifacts():
    workflow = yaml.safe_load((ROOT / ".github/workflows/build-application.yml").read_text())
    assert set(workflow[True]) == {"workflow_run"}
    job = workflow["jobs"]["release"]
    assert job["runs-on"] == "ubuntu-24.04-arm"
    for guard in (
        "conclusion == 'success'",
        "event == 'push'",
        "head_repository.full_name",
        "head_sha == github.sha",
    ):
        assert guard in job["if"]
    assert job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }
    uploads = [
        step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1
    paths = uploads[0]["with"]["path"].splitlines()
    assert {Path(path).name for path in paths} == {
        "release.json",
        "deployment-source.tar",
        "application.cdx.json",
    }
    assert all("*" not in path for path in paths)
    assert sum(step.get("uses", "").startswith("actions/attest@") for step in job["steps"]) == 3
    assert all(
        step["with"]["create-storage-record"] is False
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/attest@")
    )
    assert "environment" not in job
    assert workflow["concurrency"]["cancel-in-progress"] is False


# The complete synthetic API response is reusable without trusting the triggering event's verdict.
def release_environment(tmp_path, monkeypatch):
    repository, source = "example/atlas", "a" * 40
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"workflow_run": {"id": 1, "head_sha": source}}))
    for key, value in {
        "GITHUB_REPOSITORY": repository,
        "GITHUB_SHA": source,
        "GITHUB_RUN_ID": "2",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_OUTPUT": str(tmp_path / "outputs"),
    }.items():
        monkeypatch.setenv(key, value)
    names = [
        "Backend unit coverage",
        "Frontend unit coverage",
        "PostgreSQL and Playwright",
        "Integration / database",
        "Integration / browser",
        "Integration / installer",
        "Security and publication",
        "Documentation and contracts",
    ]
    run = {
        "id": 1,
        "repository": {"full_name": repository},
        "head_repository": {"full_name": repository},
        "head_sha": source,
        "head_branch": "master",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "path": ".github/workflows/checkpoint.yml",
    }
    jobs = {
        "total_count": 8,
        "jobs": [{"name": name, "status": "completed", "conclusion": "success"} for name in names],
    }
    return run, jobs


# API run identity and triggering SHA must match; malformed environment cannot select a URL path.
@pytest.mark.parametrize("fault", [None, "repository", "source", "id", "trigger_sha", "api_id"])
def test_authorization_fetches_independent_evidence(tmp_path, monkeypatch, fault):
    run, jobs = release_environment(tmp_path, monkeypatch)
    if fault == "repository":
        monkeypatch.setenv("GITHUB_REPOSITORY", "../other")
    elif fault == "source":
        monkeypatch.setenv("GITHUB_SHA", "not-a-commit")
    elif fault == "api_id":
        run["id"] = 2
    elif fault in {"id", "trigger_sha"}:
        event = json.loads((tmp_path / "event.json").read_text())
        event["workflow_run"]["id" if fault == "id" else "head_sha"] = (
            True if fault == "id" else "b" * 40
        )
        (tmp_path / "event.json").write_text(json.dumps(event))
    api = Mock(side_effect=[run, jobs])
    monkeypatch.setattr(MODULE, "github_json", api)
    if fault:
        with pytest.raises(ValueError, match="RELEASE_"):
            MODULE.authorize()
    else:
        assert MODULE.authorize() == 1
        assert api.call_count == 2
        assert api.call_args.args[0].endswith("/jobs?filter=latest&per_page=100")


# One successful scan permits a single push; failures cannot write a complete descriptor.
@pytest.mark.parametrize(
    "fault", [None, "architecture", "scan", "registry", "contract", "restricted"]
)
def test_build_once_and_failure_boundaries(tmp_path, monkeypatch, fault):
    release_environment(tmp_path, monkeypatch)
    monkeypatch.setattr(MODULE, "export_source", lambda output, source: ROOT)
    calls = []
    metadata = {
        "schema_revision": MODULE.ScriptDirectory.from_config(
            MODULE.migration_configuration()
        ).get_current_head(),
        "settings_schema_sha256": MODULE.deployment_source()[1],
    }
    monkeypatch.setattr(
        MODULE, "installed_contract", lambda tag: {} if fault == "contract" else metadata
    )

    # Each synthetic Docker result supplies only the minimum evidence for the next boundary.
    def docker(arguments):
        calls.append(arguments)
        if "{{.Os}}/{{.Architecture}}" in arguments:
            return "linux/amd64" if fault == "architecture" else "linux/arm64"
        if "{{json .RepoDigests}}" in arguments:
            name = arguments[-1].rsplit(":", 1)[0]
            return json.dumps([] if fault == "registry" else [name + "@sha256:" + "b" * 64])
        return ""

    # A failed actual-image scan stops before publishing that image.
    def scan(tag, output, role):
        if fault == "scan":
            raise ValueError("RELEASE_IMAGE_VULNERABILITIES")
        return "c" * 64, (("CVE-2026-119586",) if fault == "restricted" else ())

    monkeypatch.setattr(MODULE, "command", docker)
    monkeypatch.setattr(MODULE, "scan_image", scan)
    output = tmp_path / "release"
    if fault and fault != "restricted":
        with pytest.raises(ValueError, match="RELEASE_"):
            MODULE.build(output, 1)
        assert not (output / "release.json").exists()
        if fault in {"architecture", "scan", "contract"}:
            assert not any(arguments[1] == "push" for arguments in calls)
    else:
        assert MODULE.build(output, 1) == "aaaaaaaaaaaa-2-1"
        assert sum(arguments[1] == "build" for arguments in calls) == 1
        assert sum(arguments[1] == "push" for arguments in calls) == 1
        item = MODULE.ReleaseCandidate.model_validate_json((output / "release.json").read_bytes())
        assert item.publication_only_exception == (
            "CVE-2026-119586" if fault == "restricted" else None
        )
        assert item.source_sha == "a" * 40 and item.platform == "linux/arm64"
        assert item.deployment_source_sha256 == MODULE.digest(
            (output / "deployment-source.tar").read_bytes()
        )
        assert "application_digest=sha256:" in (tmp_path / "outputs").read_text()


# CLI rejection reveals no token/raw API response and never continues to a publisher.
def test_cli_rejection_and_success(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["release", "--output", str(tmp_path / "release")])
    publisher = Mock(return_value="synthetic-release-id")
    monkeypatch.setattr(MODULE, "build", publisher)
    monkeypatch.setattr(MODULE, "authorize", Mock(side_effect=ValueError("private-detail")))
    assert MODULE.main() == 1 and publisher.call_count == 0
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"release_stage": "authorize-checkpoint"},
        {"error": "APPLICATION_RELEASE_REJECTED", "reason": "failed"},
    ]
    monkeypatch.setattr(MODULE, "authorize", lambda: 1)
    assert MODULE.main() == 0 and publisher.call_count == 1


# Use real Git in a disposable repository to prove untracked private files never enter source.
def test_committed_export_excludes_local_files(tmp_path, monkeypatch):
    repo, output = tmp_path / "repo", tmp_path / "output"
    repo.mkdir()
    output.mkdir()

    # Only fixed commands in this owned throwaway repository may create its synthetic commit.
    def git(arguments):
        return subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True).stdout

    git(["init"])
    (repo / "public.txt").write_text("synthetic public source")
    git(["add", "public.txt"])
    git(
        [
            "-c",
            "user.name=Synthetic Fixture",
            "-c",
            "user.email=fixture@example.test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "Synthetic source",
        ]
    )
    (repo / "private.txt").write_text("synthetic untracked canary")
    source = git(["rev-parse", "HEAD"]).decode().strip()
    monkeypatch.setattr(MODULE, "command", lambda arguments: git(arguments[1:]))
    context = MODULE.export_source(output, source)
    assert {path.name for path in context.iterdir()} == {"public.txt"}


# Metadata comes from the exact installed image under a networkless, credentialless invocation.
def test_installed_contract_probe_is_inert(monkeypatch):
    runner = Mock(return_value='{"schema_revision":"synthetic","settings_schema_sha256":"example"}')
    monkeypatch.setattr(MODULE, "command", runner)
    assert MODULE.installed_contract("example/image:synthetic")["schema_revision"] == "synthetic"
    arguments = runner.call_args.args[0]
    assert arguments[:5] == ["docker", "run", "--rm", "--network", "none"]
    assert "--read-only" in arguments and "--env" not in arguments
    assert "/opt/venv/bin/python" in arguments
    assert "UNEXPECTED_SQLITE_CLI" in arguments[-1]


# Only bounded, syntactically valid advisory IDs may reach the hosted log on a blocked release.
def test_scan_diagnostics_exclude_report_content(tmp_path, monkeypatch, capsys):
    scan_fixture(tmp_path, monkeypatch)
    path = tmp_path / "application-scan.json"
    report = json.loads(path.read_text())
    findings = [
        {"VulnerabilityID": f"CVE-2099-{n}", "Target": "private"} for n in range(1000, 1021)
    ]
    findings.append({"VulnerabilityID": "CVE-2099-9999\nprivate"})
    report["Results"][0]["Vulnerabilities"] = findings
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="RELEASE_IMAGE_VULNERABILITIES"):
        MODULE.scan_image("example/image:synthetic", tmp_path, "application")
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"release_stage": "save-image"},
        {"release_stage": "vulnerability-scan"},
        {"blocked_findings": 22, "advisories": [f"CVE-2099-{n}" for n in range(1000, 1020)]},
    ]


# A timeout carries argv, which must stay private even if the executor included sensitive inputs.
def test_release_timeout_hides_arguments(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["release", "--output", str(tmp_path / "release")])
    monkeypatch.setattr(MODULE, "authorize", lambda: 1)
    monkeypatch.setattr(
        MODULE, "build", Mock(side_effect=subprocess.TimeoutExpired(["private"], 600))
    )
    assert MODULE.main() == 1
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"release_stage": "authorize-checkpoint"},
        {"release_stage": "prepare-release"},
        {"error": "APPLICATION_RELEASE_REJECTED", "reason": "timeout"},
    ]


# An unavailable signed distro fix must be distinguishable from a registry pull limit.
def test_package_constraint_is_bounded(monkeypatch, capsys):
    result = subprocess.CompletedProcess([], 1, b"", b"ERROR: unable to select packages: private")
    monkeypatch.setattr(MODULE.subprocess, "run", Mock(return_value=result))
    with pytest.raises(ValueError, match="RELEASE_COMMAND_FAILED"):
        MODULE.command(["docker", "build", "private"])
    assert json.loads(capsys.readouterr().out) == {"docker_failure": "PACKAGE_CONSTRAINT"}


# The temporary exception cannot extend to another source, advisory, scan type or package.
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "parent",
        "subject",
        "expired",
        "repository",
        "severity",
        "package",
        "version",
        "fix",
        "id",
        "type",
        "extra",
    ],
)
@pytest.mark.parametrize("release", [67, 68])
def test_sqlite_exception_requires_approved_release(tmp_path, monkeypatch, capsys, fault, release):
    from datetime import UTC, datetime

    scan_fixture(tmp_path, monkeypatch)
    path = tmp_path / "application-scan.json"
    report = json.loads(path.read_text())
    report["Metadata"] = {"ImageConfig": {"architecture": "arm64"}}
    item = {
        "PkgIdentifier": {
            "PURL": "pkg:apk/alpine/sqlite-libs@3.54.1-r0?arch=aarch64&distro=3.24.4"
        },
        "VulnerabilityID": "CVE-2026-119586" if fault != "id" else "CVE-2099-9999",
        "PkgName": "sqlite-libs" if fault != "package" else "other",
        "InstalledVersion": "3.54.1-r0" if fault != "version" else "3.54.0-r0",
        "FixedVersion": "3.54.1-r1" if fault != "fix" else "3.54.1-r2",
        "Severity": "HIGH" if fault != "severity" else "CRITICAL",
    }
    report["Results"][0]["Vulnerabilities"] = [item, item] if fault == "extra" else [item]
    if fault == "type":
        report["Results"][0]["Type"] = "other"
    path.write_text(json.dumps(report))
    monkeypatch.setenv(
        "GITHUB_REPOSITORY",
        "eshneken/oci-tenancy-manager" if fault != "repository" else "example/other",
    )
    monkeypatch.setenv("GITHUB_SHA", "1" * 40)
    if release == 67:
        parent = "badda8db0995589707892703aef7d3584f5805ae"
        subject = "Diagnose OTM release failures and qualify the ARM64 runtime (#67)"
    else:
        parent = "a085ee66df60907d5f929b84f4ba2d84f66a6d34"
        subject = (
            "Harden SMTP tests, consolidate staging gateway IAM and "
            "scope ARM64 SQLite exception (#68)"
        )
    if fault == "parent":
        parent = "2" * 40
    if fault == "subject":
        subject = "unrelated"
    monkeypatch.setattr(MODULE, "command", Mock(return_value=f"parent {parent}\n\n{subject}"))
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 30 if fault == "expired" else 29, tzinfo=UTC)
    monkeypatch.setattr(MODULE, "datetime", clock)
    if fault:
        with pytest.raises(ValueError, match="RELEASE_IMAGE_VULNERABILITIES"):
            MODULE.scan_image("example/image:synthetic", tmp_path, "application")
        assert "publication_only_exception" not in capsys.readouterr().out
    else:
        _, accepted = MODULE.scan_image("example/image:synthetic", tmp_path, "application")
        assert accepted == ("CVE-2026-119586",)
        assert "publication_only_exception" in capsys.readouterr().out
