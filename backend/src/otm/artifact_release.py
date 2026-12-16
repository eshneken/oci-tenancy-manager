"""Immutable ARM64 release identities; matching evidence never authenticates its source."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from otm.contracts import Contract

# The scan and staging gates share one exclusive UTC deadline for the SQLite exception.
SQLITE_EXCEPTION_EXPIRES_AT = datetime(2026, 12, 30, tzinfo=UTC)

# Only the two protected squash commits approved for publication can carry this exception.
SQLITE_EXCEPTION_SOURCES = frozenset(
    {
        "a085ee66df60907d5f929b84f4ba2d84f66a6d34",
        "7ba9d8b858ef66625695753108d8414cd3c9d8d8",
    }
)

# Explicit public source only; never include a workspace directory, private config or test captures.
BUNDLE_FILES = (
    "backend/src/otm/kubernetes_release.py",
    "backend/config/staging.application.toml",
    "backend/config/production.application.toml",
)

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SourceSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Repository = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9._-]{0,99}$")]


# The digest identifies published bytes; the SBOM hash identifies the separately attested inventory.
class ReleaseImage(Contract):
    # Only the expected release's GHCR repository is allowed by the containing candidate.
    repository: Annotated[str, Field(pattern=r"^ghcr\.io/[a-z0-9/._-]{3,180}$")]
    # Registry manifest digest, not a mutable version or branch tag.
    digest: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    # SHA256 of the exact CycloneDX document attached to this image's attestation.
    sbom_sha256: Sha256


# Closed nonsecret metadata connects one successful protected build to its immutable artifacts.
class ReleaseCandidate(Contract):
    # Format 2 accepts only a single application image.
    format_version: Literal[2] = 2
    # Lowercase GitHub owner/repository, also determining the permitted GHCR image name.
    repository: Repository
    # Exact protected-master commit used by Checkpoint, build context and provenance.
    source_sha: SourceSha
    # Successful Checkpoint run; its repository/path/source/job results are independently checked.
    checkpoint_run_id: Annotated[int, Field(ge=1)]
    # Publishing workflow run and attempt distinguish retry artifacts without mutable release IDs.
    build_run_id: Annotated[int, Field(ge=1)]
    # Retry number within this publishing run; retry artifacts always receive a distinct ID.
    build_attempt: Annotated[int, Field(ge=1)]
    # One native architecture in V1; no unqualified multiarch index or amd64 substitution.
    platform: Literal["linux/arm64"] = "linux/arm64"
    # Application installed once and used for API, workers, migration and maintenance commands.
    application: ReleaseImage
    # Exact deterministic public deployment-source archive; private environment renders differ.
    deployment_source_sha256: Sha256
    # Embedded Alembic head; schema-changing releases retain the approved maintenance procedure.
    schema_revision: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_]{1,128}$")]
    # Canonical application-settings JSON schema from this exact installed source revision.
    settings_schema_sha256: Sha256

    # Retain the original signed key. Omit it on clean builds and check expiry at staging use.
    publication_only_exception: Literal["CVE-2026-119586"] | None = None

    # Prevent image repository substitution at artifact boundaries.
    @model_validator(mode="after")
    def exact_images(self):
        if self.application.repository != "ghcr.io/" + self.repository:
            raise ValueError("RELEASE_ARTIFACT_SCOPE_MISMATCH")
        return self

    # An ID locates a candidate; it grants no staging acceptance or deployment authority.
    @property
    def release_id(self):
        return f"{self.source_sha[:12]}-{self.build_run_id}-{self.build_attempt}"

    # Deterministic bytes are the subject of the release descriptor's provenance attestation.
    def canonical_bytes(self):
        return json.dumps(
            self.model_dump(mode="json", exclude_none=True), sort_keys=True, separators=(",", ":")
        ).encode()

    # Whole-candidate identity includes image digest, SBOM, bundle, schema and source.
    @property
    def fingerprint(self):
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


# Callers must verify provenance first. Recheck eligibility at use, even after earlier acceptance.
# No API, CLI or deployment workflow accepts a caller-supplied pass flag through this helper.
def match_staging_acceptance(candidate, *, trusted_repository, accepted_fingerprint):
    candidate = ReleaseCandidate.model_validate(candidate)
    if candidate.repository != trusted_repository or candidate.fingerprint != accepted_fingerprint:
        raise ValueError("STAGING_CANDIDATE_MISMATCH")
    if candidate.publication_only_exception is not None:
        if (
            candidate.repository != "eshneken/oci-tenancy-manager"
            or candidate.source_sha not in SQLITE_EXCEPTION_SOURCES
        ):
            raise ValueError("STAGING_EXCEPTION_SCOPE_MISMATCH")
        if datetime.now(UTC) >= SQLITE_EXCEPTION_EXPIRES_AT:
            raise ValueError("STAGING_EXCEPTION_EXPIRED")
    return candidate


# GitHub API evidence must identify the exact workflow and successful required jobs on master.
def validate_checkpoint(run, jobs, *, repository, source_sha):
    if (
        run.get("repository", {}).get("full_name") != repository
        or run.get("head_repository", {}).get("full_name") != repository
        or run.get("head_sha") != source_sha
        or run.get("head_branch") != "master"
        or run.get("event") != "push"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or run.get("path") != ".github/workflows/checkpoint.yml"
        or type(run.get("id")) is not int
        or run["id"] < 1
    ):
        raise ValueError("RELEASE_CHECKPOINT_UNTRUSTED")
    required = {
        "Backend unit coverage",
        "Frontend unit coverage",
        "PostgreSQL and Playwright",
        "Security and publication",
        "Documentation and contracts",
    }
    # Runs through Checkpoint 190 used five jobs. Keep older published builds verifiable.
    number = run.get("run_number")
    if not (type(number) is int and 1 <= number <= 190):
        required.update(
            {"Integration / database", "Integration / browser", "Integration / installer"}
        )
    entries = jobs.get("jobs", [])
    if (
        jobs.get("total_count") != len(required)
        or len(entries) != len(required)
        or {entry.get("name") for entry in entries} != required
        or any(
            entry.get("status") != "completed" or entry.get("conclusion") != "success"
            for entry in entries
        )
    ):
        raise ValueError("RELEASE_REQUIRED_CHECKS_INCOMPLETE")
    return run["id"]
