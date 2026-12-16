#!/usr/bin/env bash
# Only change the daemon on an ephemeral GitHub runner, before any test containers start.
set -euo pipefail
[[ "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${RUNNER_OS:-}" == Linux ]] || {
    echo "Docker mirror setup requires a GitHub-hosted Linux runner" >&2
    exit 1
}

# Use the classic image store for docker run pulls as well as the daemon's build mirror.
# Switching stores hides preloaded images, so this must run before the first build or pull. Docker falls back to Hub on a cache miss.
config=/etc/docker/daemon.json
candidate=$(mktemp)
trap 'rm -f "$candidate"' EXIT
if sudo test -f "$config"; then
    sudo cat "$config"
else
    echo '{}'
fi | jq -e '
    .features["containerd-snapshotter"] = false |
    .["registry-mirrors"] = ["https://mirror.gcr.io"]' > "$candidate"
sudo dockerd --validate --config-file="$candidate"
sudo install -m 600 "$candidate" "$config"
sudo systemctl restart docker
docker info --format '{{json .RegistryConfig.Mirrors}}' |
    jq -e 'any(.[]; rtrimstr("/") == "https://mirror.gcr.io")' >/dev/null
