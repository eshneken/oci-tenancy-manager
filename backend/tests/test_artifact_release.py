"""Candidates bind every promoted byte to one exact successful protected build."""

import copy
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from otm.artifact_release import ReleaseCandidate, match_staging_acceptance, validate_checkpoint

REPOSITORY = "example/forge"
SHA = "a" * 40


# Synthetic artifact references cannot identify a real application, person or cloud resource.
def candidate():
    image = {
        "repository": "ghcr.io/" + REPOSITORY,
        "digest": "sha256:" + "b" * 64,
        "sbom_sha256": "c" * 64,
    }
    return ReleaseCandidate.model_validate(
        {
            "repository": REPOSITORY,
            "source_sha": SHA,
            "checkpoint_run_id": 1,
            "build_run_id": 2,
            "build_attempt": 1,
            "application": image,
            "deployment_source_sha256": "d" * 64,
            "schema_revision": "0001_example",
            "settings_schema_sha256": "e" * 64,
        }
    )


# Event success alone is insufficient: path, source and every required job must agree.
def checkpoint():
    run = {
        "id": 1,
        "repository": {"full_name": REPOSITORY},
        "head_repository": {"full_name": REPOSITORY},
        "head_sha": SHA,
        "head_branch": "master",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "path": ".github/workflows/checkpoint.yml",
    }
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
    jobs = {
        "total_count": 8,
        "jobs": [{"name": name, "status": "completed", "conclusion": "success"} for name in names],
    }
    return run, jobs


# Stable canonical bytes survive JSON roundtrips and never embed a fabricated acceptance flag.
def test_candidate_identity_and_roundtrip():
    item = candidate()
    assert item.release_id == "aaaaaaaaaaaa-2-1"
    assert ReleaseCandidate.model_validate_json(item.canonical_bytes()) == item
    assert len(item.fingerprint) == 64
    assert "qualified" not in json.loads(item.canonical_bytes())
    assert (
        match_staging_acceptance(
            item, trusted_repository=REPOSITORY, accepted_fingerprint=item.fingerprint
        )
        == item
    )


# Any promoted image, bundle, SBOM, settings/schema or source change invalidates prior acceptance.
@pytest.mark.parametrize(
    "field",
    [
        "source_sha",
        "build_run_id",
        "deployment_source_sha256",
        "settings_schema_sha256",
        "schema_revision",
        "application",
    ],
)
def test_changed_candidate_cannot_reuse_staging_acceptance(field):
    original = candidate()
    raw = original.model_dump()
    if field in {"application"}:
        raw[field]["digest"] = "sha256:" + "f" * 64
    elif field == "build_run_id":
        raw[field] = 3
    elif field == "schema_revision":
        raw[field] = "0002_example"
    elif field == "source_sha":
        raw[field] = "f" * 40
    else:
        raw[field] = "f" * 64
    changed = ReleaseCandidate.model_validate(raw)
    with pytest.raises(ValueError, match="STAGING_CANDIDATE_MISMATCH"):
        match_staging_acceptance(
            changed, trusted_repository=REPOSITORY, accepted_fingerprint=original.fingerprint
        )
    with pytest.raises(ValueError, match="STAGING_CANDIDATE_MISMATCH"):
        match_staging_acceptance(
            original, trusted_repository="another/forge", accepted_fingerprint=original.fingerprint
        )


# Scope mistakes, mutable tags, coercion never parse as releases.
@pytest.mark.parametrize(
    "fault", ["repository", "platform", "tag", "image", "extra", "boolean", "legacy"]
)
def test_candidate_contract_rejections(fault):
    raw = candidate().model_dump()
    if fault == "repository":
        raw["repository"] = "other/forge"
    elif fault == "platform":
        raw["platform"] = "linux/386"
    elif fault == "tag":
        raw["application"]["digest"] = "latest"
    elif fault == "image":
        raw["application"]["repository"] = "ghcr.io/other/application"
    elif fault == "extra":
        raw["staging_approved"] = True
    elif fault == "legacy":
        raw["format_version"] = 1
    elif fault == "boolean":
        raw["build_run_id"] = True
    with pytest.raises(ValidationError):
        ReleaseCandidate.model_validate(raw)


# A complete trusted run supplies only its integer evidence reference.
def test_complete_checkpoint():
    run, jobs = checkpoint()
    assert validate_checkpoint(run, jobs, repository=REPOSITORY, source_sha=SHA) == 1


# A legacy five-job receipt is valid only within the pre-matrix workflow history.
def test_historical_checkpoint_layout():
    run, jobs = checkpoint()
    jobs["jobs"] = [job for job in jobs["jobs"] if not job["name"].startswith("Integration /")]
    jobs["total_count"] = len(jobs["jobs"])
    run["run_number"] = 190
    assert validate_checkpoint(run, jobs, repository=REPOSITORY, source_sha=SHA) == run["id"]
    run["run_number"] = 191
    with pytest.raises(ValueError, match="RELEASE_REQUIRED_CHECKS_INCOMPLETE"):
        validate_checkpoint(run, jobs, repository=REPOSITORY, source_sha=SHA)


# PR/fork/manual/spoofed-workflow and mismatched-SHA runs cannot activate publication authority.
@pytest.mark.parametrize(
    "field,value",
    [
        ("repository", {"full_name": "fork/forge"}),
        ("head_repository", {"full_name": "fork/forge"}),
        ("head_sha", "b" * 40),
        ("head_branch", "feature"),
        ("event", "pull_request"),
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("path", ".github/workflows/spoofed.yml"),
        ("id", True),
        ("id", 0),
    ],
)
def test_untrusted_checkpoint_rejected(field, value):
    run, jobs = checkpoint()
    run[field] = value
    with pytest.raises(ValueError, match="RELEASE_CHECKPOINT_UNTRUSTED"):
        validate_checkpoint(run, jobs, repository=REPOSITORY, source_sha=SHA)


# Skips, duplicates, partial pagination and unknown checks never mean all passed.
@pytest.mark.parametrize("fault", ["skip", "missing", "count", "name", "running"])
def test_required_jobs_are_exhaustive(fault):
    run, jobs = checkpoint()
    jobs = copy.deepcopy(jobs)
    if fault == "skip":
        jobs["jobs"][0]["conclusion"] = "skipped"
    elif fault == "missing":
        jobs["jobs"].pop()
    elif fault == "duplicate":
        jobs["jobs"][0] = jobs["jobs"][1]
    elif fault == "count":
        jobs["total_count"] = 100
    elif fault == "name":
        jobs["jobs"][0]["name"] = "Unknown required check"
    else:
        jobs["jobs"][0]["status"] = "running"
    with pytest.raises(ValueError, match="RELEASE_REQUIRED_CHECKS_INCOMPLETE"):
        validate_checkpoint(run, jobs, repository=REPOSITORY, source_sha=SHA)


# Use synthetic image data to test past and future protected sources.
def marked_candidate(source):
    data = candidate().model_dump()
    data.update(
        repository="eshneken/oci-tenancy-manager",
        source_sha=source,
        platform="linux/arm64",
        publication_only_exception="CVE-2026-119586",
    )
    data["application"]["repository"] = "ghcr.io/" + data["repository"]
    return ReleaseCandidate.model_validate(data)


# A previous match cannot authorize reuse at the deadline. Clean builds remain eligible.
@pytest.mark.parametrize(
    "source",
    [
        "a085ee66df60907d5f929b84f4ba2d84f66a6d34",
        "7ba9d8b858ef66625695753108d8414cd3c9d8d8",
        SHA,
    ],
)
def test_staging_rechecks_sqlite_deadline(source):
    marked = marked_candidate(source)
    clean = marked.model_copy(update={"publication_only_exception": None})
    assert "publication_only_exception" not in json.loads(clean.canonical_bytes())
    assert marked.fingerprint != clean.fingerprint
    assert ReleaseCandidate.model_validate_json(marked.canonical_bytes()) == marked
    deadline = datetime(2026, 12, 30, tzinfo=UTC)
    evidence = dict(trusted_repository=marked.repository, accepted_fingerprint=marked.fingerprint)
    with patch("otm.artifact_release.datetime", wraps=datetime) as clock:
        clock.now.return_value = deadline - timedelta(microseconds=1)
        assert match_staging_acceptance(marked, **evidence) == marked
        clock.now.assert_called_once_with(UTC)
        for instant in (deadline, deadline + timedelta(days=1)):
            clock.now.return_value = instant
            with pytest.raises(ValueError, match="STAGING_EXCEPTION_EXPIRED"):
                match_staging_acceptance(marked, **evidence)
            assert (
                match_staging_acceptance(
                    clean,
                    trusted_repository=clean.repository,
                    accepted_fingerprint=clean.fingerprint,
                )
                == clean
            )


# Exception evidence cannot substitute for a trusted repository, source, fingerprint or advisory.
def test_sqlite_marker_preserves_staging_identity_checks():
    marked = marked_candidate("a085ee66df60907d5f929b84f4ba2d84f66a6d34")
    with patch("otm.artifact_release.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 29, tzinfo=UTC)
        for repo, fingerprint in [(REPOSITORY, marked.fingerprint), (marked.repository, "0" * 64)]:
            with pytest.raises(ValueError, match="STAGING_CANDIDATE_MISMATCH"):
                match_staging_acceptance(
                    marked, trusted_repository=repo, accepted_fingerprint=fingerprint
                )
        other = candidate().model_copy(
            update={
                "source_sha": marked.source_sha,
                "platform": marked.platform,
                "publication_only_exception": marked.publication_only_exception,
            }
        )
        with pytest.raises(ValueError, match="STAGING_EXCEPTION_SCOPE_MISMATCH"):
            match_staging_acceptance(
                other, trusted_repository=other.repository, accepted_fingerprint=other.fingerprint
            )
        with pytest.raises(ValueError, match="STAGING_CANDIDATE_MISMATCH"):
            match_staging_acceptance(
                marked_candidate(SHA),
                trusted_repository=marked.repository,
                accepted_fingerprint=marked.fingerprint,
            )
        with pytest.raises(ValidationError):
            match_staging_acceptance(
                marked.model_copy(update={"publication_only_exception": "CVE-2099-1111"}),
                trusted_repository=marked.repository,
                accepted_fingerprint=marked.fingerprint,
            )


# Signed ARM64 exception evidence cannot be transferred to an AMD64 image.
def test_reject_amd64_exception():
    data = marked_candidate(SHA).model_dump()
    data["platform"] = "linux/amd64"
    with pytest.raises(ValidationError, match="RELEASE_EXCEPTION_PLATFORM_MISMATCH"):
        ReleaseCandidate.model_validate(data)
