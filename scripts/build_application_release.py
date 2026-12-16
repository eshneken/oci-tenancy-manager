"""Build/scan/publish one native ARM64 candidate; no OCI access or deployment authority."""

import argparse
import hashlib
import io
import json
import os
import re
import ssl
import subprocess
import tarfile
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import certifi
from alembic.script import ScriptDirectory
from docker_test_resources import docker_failure
from run_container_smoke import SCANNER

from otm.artifact_release import (
    BUNDLE_FILES,
    ReleaseCandidate,
    ReleaseImage,
    validate_checkpoint,
)
from otm.hosted_database import migration_configuration
from otm.settings import ApplicationSettings

ROOT = Path(__file__).resolve().parents[1]


# Standard SHA256 is shared by bundle/SBOM identities; no private file is passed to this helper.
def digest(data):
    return hashlib.sha256(data).hexdigest()


# Zeroed archive metadata makes deployment source independent of local timestamps and ownership.
def deployment_source(root=ROOT):
    schema = json.dumps(
        ApplicationSettings.model_json_schema(), sort_keys=True
    ).encode()
    files = {name: (root / name).read_bytes() for name in BUNDLE_FILES}
    files["application-settings.schema.json"] = schema
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o444
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue(), digest(schema)


# Only a fixed GitHub API endpoint and token from Actions are used; never accept arbitrary URLs.
def github_json(path):
    request = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "Authorization": "Bearer " + os.environ["GH_TOKEN"],
            "Accept": "application/vnd.github+json",
            "User-Agent": "otm-release-build",
        },
    )
    with urllib.request.urlopen(
        request, context=ssl.create_default_context(cafile=certifi.where()), timeout=25
    ) as response:
        return json.loads(response.read(2097152))


# Require trusted push evidence from the current master SHA; never consume PR/cache artifacts.
def authorize():
    repository, source = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    if (
        re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9._-]{0,99}", repository)
        is None
    ):
        raise ValueError("RELEASE_REPOSITORY_INVALID")
    if re.fullmatch(r"[0-9a-f]{40}", source) is None:
        raise ValueError("RELEASE_SOURCE_INVALID")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    trigger = event["workflow_run"]
    run_id = trigger["id"]
    if type(run_id) is not int or run_id < 1:
        raise ValueError("RELEASE_RUN_INVALID")
    run = github_json(f"/repos/{repository}/actions/runs/{run_id}")
    jobs = github_json(
        f"/repos/{repository}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
    )
    if run["id"] != run_id or trigger["head_sha"] != source:
        raise ValueError("RELEASE_TRIGGER_MISMATCH")
    return validate_checkpoint(run, jobs, repository=repository, source_sha=source)


# Announce each boundary before it runs so timeouts also leave a useful last stage.
def stage(name):
    print(json.dumps({"release_stage": name}), flush=True)


# Fixed argv only; errors have a bounded stage label rather than raw subprocess/environment output.
def command(arguments):
    result = subprocess.run(arguments, capture_output=True, check=False, timeout=600)
    if result.returncode:
        if arguments[0] == "docker":
            print(json.dumps({"docker_failure": docker_failure(result.stderr)}))
        raise ValueError("RELEASE_COMMAND_FAILED")
    return result.stdout.decode().strip()


# Limit the operator-approved Alpine lag exception to the single protected squash after #66.
# Read raw commit headers because a shallow checkout hides parents from git log.
def sqlite_publication_exception(result, finding):
    if (
        result.get("Class") != "os-pkgs"
        or result.get("Type") != "alpine"
        or finding.get("VulnerabilityID") != "CVE-2026-119586"
        or finding.get("PkgName") != "sqlite-libs"
        or finding.get("InstalledVersion") != "3.54.1-r0"
        or finding.get("FixedVersion") != "3.54.1-r1"
        or finding.get("Severity") != "HIGH"
        or os.environ.get("GITHUB_REPOSITORY") != "eshneken/oci-tenancy-manager"
        or datetime.now(UTC) >= datetime(2026, 12, 18, tzinfo=UTC)
    ):
        return False
    commit = command(["git", "cat-file", "commit", os.environ["GITHUB_SHA"]])
    headers, _, message = commit.partition("\n\n")
    parents = [line for line in headers.splitlines() if line.startswith("parent ")]
    return parents == ["parent badda8db0995589707892703aef7d3584f5805ae"] and (
        message.partition("\n")[0]
        == "Diagnose OTM release failures and qualify the ARM64 runtime (#67)"
    )


# Preserve the complete scan and SBOM. Any additional finding blocks the whole image.
def scan_image(tag, output, role):
    archive = output / (role + ".tar")
    stage("save-image")
    command(["docker", "save", "--output", str(archive), tag])
    base = [
        "docker",
        "run",
        "--rm",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--tmpfs",
        "/tmp:mode=1777",
        "--mount",
        f"type=bind,src={output},dst=/scan",
        SCANNER,
        "image",
        "--cache-dir",
        "/scan/cache",
        "--input",
        f"/scan/{role}.tar",
    ]
    stage("vulnerability-scan")
    command(
        [
            *base,
            "--scanners",
            "vuln",
            "--severity",
            "HIGH,CRITICAL",
            "--format",
            "json",
            "--output",
            f"/scan/{role}-scan.json",
            "--exit-code",
            "0",
        ]
    )
    report = json.loads((output / (role + "-scan.json")).read_text())
    results = report.get("Results") if isinstance(report, dict) else None
    if (
        not isinstance(results, list)
        or any(not isinstance(result, dict) for result in results)
        or not {"os-pkgs", "lang-pkgs"}.issubset(
            {result.get("Class") for result in results}
        )
    ):
        raise ValueError("RELEASE_SCAN_COVERAGE_REQUIRED")
    for result in results:
        findings = result.get("Vulnerabilities")
        if findings is not None and (
            not isinstance(findings, list)
            or any(not isinstance(item, dict) for item in findings)
        ):
            raise ValueError("RELEASE_SCAN_FINDINGS_INVALID")
    findings = [
        item for result in results for item in result.get("Vulnerabilities") or []
    ]
    accepted = ()
    if len(findings) == 1:
        result = next(result for result in results if result.get("Vulnerabilities"))
        if sqlite_publication_exception(result, findings[0]):
            accepted = ("CVE-2026-119586",)
            print(
                json.dumps(
                    {
                        "publication_only_exception": accepted,
                        "package": "sqlite-libs-3.54.1-r0",
                    }
                )
            )
    if findings and not accepted:
        # Log only advisory IDs. Keep paths and package metadata private.
        advisories = sorted(
            {
                item["VulnerabilityID"]
                for item in findings
                if isinstance(item.get("VulnerabilityID"), str)
                and re.fullmatch(
                    r"CVE-[0-9]{4}-[0-9]{4,12}|GHSA-(?:[a-z0-9]{4}-){2}[a-z0-9]{4}",
                    item["VulnerabilityID"],
                )
            }
        )
        print(
            json.dumps(
                {"blocked_findings": len(findings), "advisories": advisories[:20]}
            )
        )
        raise ValueError("RELEASE_IMAGE_VULNERABILITIES")
    sbom = output / (role + ".cdx.json")
    stage("generate-sbom")
    command([*base, "--format", "cyclonedx", "--output", "/scan/" + sbom.name])
    inventory = json.loads(sbom.read_text())
    if (
        not isinstance(inventory, dict)
        or inventory.get("bomFormat") != "CycloneDX"
        or not inventory.get("components")
    ):
        raise ValueError("RELEASE_SBOM_REQUIRED")
    return digest(sbom.read_bytes()), accepted


# A committed archive excludes local/untracked files before Docker's additional deny-default filter.
def export_source(output, source):
    archive_path = output / "committed-source.tar"
    command(["git", "archive", "--format=tar", "--output", str(archive_path), source])
    context = output / "source"
    context.mkdir()
    with tarfile.open(archive_path) as archive:
        archive.extractall(context, filter="data")
    return context


# Probe the installed package without networking, credentials, a database or a listening server.
def installed_contract(tag):
    code = (
        "import hashlib,json; from alembic.script import ScriptDirectory; "
        "from otm.hosted_database import migration_configuration; "
        "from otm.settings import ApplicationSettings; "
        "print(json.dumps({'schema_revision':ScriptDirectory.from_config("
        "migration_configuration()).get_current_head(),'settings_schema_sha256':hashlib.sha256("
        "json.dumps(ApplicationSettings.model_json_schema(),sort_keys=True).encode()).hexdigest()}))"
    )
    return json.loads(
        command(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                tag,
                "/opt/venv/bin/python",
                "-c",
                code,
            ]
        )
    )


# Build once locally, scan those bytes, then push and bind their immutable registry digests.
def build(output, checkpoint):
    repository = os.environ["GITHUB_REPOSITORY"]
    source = os.environ["GITHUB_SHA"]
    run_id, attempt = (
        int(os.environ["GITHUB_RUN_ID"]),
        int(os.environ["GITHUB_RUN_ATTEMPT"]),
    )
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    stage("export-source")
    source_root = export_source(output, source)
    stage("deployment-contract")
    bundle, settings_hash = deployment_source(source_root)
    (output / "deployment-source.tar").write_bytes(bundle)
    identities = {}
    expected_contract = {
        "schema_revision": ScriptDirectory.from_config(
            migration_configuration()
        ).get_current_head(),
        "settings_schema_sha256": settings_hash,
    }
    for role, context, dockerfile, suffix in (("application", ".", "Dockerfile", ""),):
        name = "ghcr.io/" + repository + suffix
        tag = f"{name}:build-{run_id}-{attempt}"
        stage("build-image")
        command(
            [
                "docker",
                "build",
                "--pull",
                "--platform",
                "linux/arm64",
                "--label",
                "org.opencontainers.image.source=https://github.com/" + repository,
                "--label",
                "org.opencontainers.image.revision=" + source,
                "--file",
                str(source_root / dockerfile),
                "--tag",
                tag,
                str(source_root / context),
            ]
        )
        stage("verify-architecture")
        architecture = command(
            ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", tag]
        )
        if architecture != "linux/arm64":
            raise ValueError("RELEASE_ARM64_REQUIRED")
        stage("verify-installed-contract")
        if role == "application" and installed_contract(tag) != expected_contract:
            raise ValueError("RELEASE_INSTALLED_CONTRACT_MISMATCH")
        sbom_hash, accepted = scan_image(tag, output, role)
        # Scan before publishing; a later failure leaves no complete candidate.
        stage("push-ghcr")
        command(["docker", "push", tag])
        stage("verify-registry-digest")
        references = json.loads(
            command(
                ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", tag]
            )
        )
        matching = [
            ref.removeprefix(name + "@")
            for ref in references
            if ref.startswith(name + "@")
        ]
        if len(matching) != 1:
            raise ValueError("RELEASE_REGISTRY_DIGEST_REQUIRED")
        identities[role] = ReleaseImage(
            repository=name, digest=matching[0], sbom_sha256=sbom_hash
        )
    stage("release-metadata")
    candidate = ReleaseCandidate(
        repository=repository,
        source_sha=source,
        checkpoint_run_id=checkpoint,
        build_run_id=run_id,
        build_attempt=attempt,
        application=identities["application"],
        publication_only_exception=accepted[0] if accepted else None,
        deployment_source_sha256=digest(bundle),
        schema_revision=expected_contract["schema_revision"],
        settings_schema_sha256=settings_hash,
    )
    (output / "release.json").write_bytes(candidate.canonical_bytes())
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        for role in ("application",):
            stream.write(f"{role}_name={identities[role].repository}\n")
            stream.write(f"{role}_digest={identities[role].digest}\n")
        stream.write("release_id=" + candidate.release_id + "\n")
    return candidate.release_id


# No caller supplies a successful Checkpoint ID: Actions evidence is fetched and checked first.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    os.umask(0o077)
    try:
        stage("authorize-checkpoint")
        checkpoint = authorize()
        stage("prepare-release")
        print(build(options.output.resolve(), checkpoint))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        # Exceptions can include raw provider responses, private paths or process arguments.
        reason = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "failed"
        print(json.dumps({"error": "APPLICATION_RELEASE_REJECTED", "reason": reason}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
