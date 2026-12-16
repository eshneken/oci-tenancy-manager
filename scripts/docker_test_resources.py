"""Pinned image pulls and ownership-checked Docker cleanup for disposable test resources."""

import json
import os
import re
import subprocess
import time
from unittest.mock import patch

MAILPIT_IMAGE = (
    "axllent/mailpit:v1.32.0@sha256:"
    "0790692be935ea4420d085694f7985b1f692ca6a8771ab0e0bd8ba75ac180498"
)


# Remove label-verified test resources and their anonymous volumes. Return the log outcome
# separately from removal so a failed diagnostic cannot prevent cleanup or pass a run.
def remove_owned(client, name, label, owner, *, kind="container", log_path=None):
    inspected = subprocess.run(
        [client, "inspect", "--type", kind, name], capture_output=True, text=True, timeout=30
    )
    if inspected.returncode:
        errors = inspected.stderr.lower().strip()
        missing = {
            "container": (f"no such container: {name}", f"no such object: {name}"),
            "image": (f"no such image: {name}", f"no such image: {name}:latest"),
            "network": (f"network {name} not found",),
            "volume": (f"get {name}: no such volume",),
        }
        if errors.endswith(missing[kind]):
            return True
        raise RuntimeError("DOCKER_RESOURCE_INSPECTION_FAILED")
    records = json.loads(inspected.stdout)
    if len(records) != 1:
        raise ValueError("DOCKER_RESOURCE_OWNERSHIP_MISMATCH")
    record = records[0]
    metadata = record["Config"] if kind in {"container", "image"} else record
    if (metadata.get("Labels") or {}).get(label) != owner:
        raise ValueError("DOCKER_RESOURCE_OWNERSHIP_MISMATCH")
    # Immutable IDs prevent an inspected container or network name being reused before removal.
    target = name
    if kind in {"container", "network"}:
        target = record["Id"]
        if not re.fullmatch(r"[0-9a-f]{64}", target):
            raise ValueError("DOCKER_RESOURCE_ID_INVALID")
    diagnostics_ok = True
    if log_path is not None:
        try:
            result = subprocess.run(
                [client, "logs", target], capture_output=True, check=False, timeout=10
            )
            log_path.write_bytes(result.stdout + result.stderr)
            diagnostics_ok = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            diagnostics_ok = False
    command = (
        [client, "rm", "--force", "--volumes", target]
        if kind == "container"
        else [client, kind, "rm", target]
    )
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    return diagnostics_ok


# Pull pinned test dependencies separately on fresh CI runners. Only transient downloads
# can repeat. Never retry a container start, test, message submission or digest failure.
def pull_test_image(image):
    if not re.fullmatch(r"[a-z0-9./:-]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("TEST_IMAGE_PIN_REQUIRED")
    for attempt in range(3):
        try:
            result = subprocess.run(["docker", "pull", image], capture_output=True, timeout=90)
            if result.returncode == 0:
                return
            error = result.stderr.lower()
            if b"toomanyrequests" in error or b"429" in error:
                reason = "RATE_LIMIT"
            elif any(
                token in error
                for token in (
                    b"timeout",
                    b"connection reset",
                    b"unexpected eof",
                    b"502 bad gateway",
                    b"503 service unavailable",
                    b"504 gateway timeout",
                )
            ):
                reason = "TRANSIENT"
            else:
                reason = "REJECTED"
        except subprocess.TimeoutExpired:
            reason = "TRANSIENT"
        if reason != "TRANSIENT" or attempt == 2:
            raise RuntimeError("TEST_IMAGE_PULL_" + reason)
        time.sleep(2 ** (attempt + 1))


# Some hosted Docker engines bypass daemon mirrors for pulls by digest. Change only the
# registry for public test images and preserve the entire digest and repository path.
def fixture_image(image):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return image
    repo, digest = image.split("@")
    repo = repo.split(":")[0]
    return "mirror.gcr.io/" + ("" if "/" in repo else "library/") + repo + "@" + digest


# Exercise the real installer on hosted runners with the identical PostgreSQL digest.
# Limit the registry substitution to this synchronous disposable setup call.
def setup_fixture(project, root):
    from otm import local_development

    with patch.object(local_development, "IMAGE", fixture_image(local_development.IMAGE)):
        local_development.setup(project, root)
