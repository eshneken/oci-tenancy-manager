"""Digest-pinned Docker images for disposable databases and verification tools."""

import os


# Address the mirror directly on hosted runners where daemon fallback can exhaust Hub quotas.
# Only the registry path changes. Never take a registry or image digest from the environment.
def verification_image(reference: str) -> str:
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        return reference
    repository = reference if "/" in reference else "library/" + reference
    return "mirror.gcr.io/" + repository


POSTGRES_IMAGE = verification_image(
    "postgres:18.7@sha256:eb63372c1e05c755f55fa30cbd07aecc443676fc6c0fa90b9002d01537841e1a"
)
