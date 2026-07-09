#!/bin/bash
###############################################################################
# Run the remote worker inside Docker (no Python deps installed on the host).
#
# Self-contained run: it mounts the NFS shares declared in the config TEMPORARILY,
# runs the worker, then unmounts them again — even if the worker fails. Nothing
# stays mounted between runs, and nothing here is site-specific: edit the config,
# not this script.
#
# Steps:
#   1. manage_mounts.sh up    — mount the configured shares read-only
#   2. docker build + run     — repo bind-mounted ro at /app, host /mnt ro
#   3. manage_mounts.sh down  — unmount the shares (via EXIT trap)
#
# Any arguments are passed straight through to offsite_worker/worker.py — the single
# entrypoint of offsite_worker/ — e.g.:
#   ./run_worker_docker.sh probe  --config offsite_worker/worker_config.json
#   ./run_worker_docker.sh index  --config offsite_worker/worker_config.json -v
#   ./run_worker_docker.sh previews --basefolder "Fotografen" --config offsite_worker/worker_config.json
#
# Run `probe` before relying on `index`: it checks that this machine's mtime
# matches what the app sees, which is what lets the indexer skip reading files.
# `previews` is optional and manual, and requires an explicit --basefolder.
#
# PREVIEW_API_KEY is read from the host environment if set (overrides the config).
# WORKER_CONFIG overrides which config file drives the mounts (defaults to
# offsite_worker/worker_config.json). PREVIEW_WORKER_CONFIG is still honoured.
###############################################################################
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORKER_DIR="${REPO_ROOT}/offsite_worker"
IMAGE="fileshare-offsite-worker:latest"
CONFIG="${WORKER_CONFIG:-${PREVIEW_WORKER_CONFIG:-${WORKER_DIR}/worker_config.json}}"

# Mount the configured shares for the lifetime of this run only.
"${WORKER_DIR}/manage_mounts.sh" up "$CONFIG"
trap '"${WORKER_DIR}/manage_mounts.sh" down "$CONFIG"' EXIT

echo "[INFO] Building ${IMAGE} ..."
docker build -q -t "${IMAGE}" -f "${WORKER_DIR}/Dockerfile" "${REPO_ROOT}" >/dev/null

echo "[INFO] Running worker ..."
docker run --rm \
  -v "${REPO_ROOT}:/app:ro" \
  -v "/mnt:/mnt:ro" \
  -e "PREVIEW_API_KEY=${PREVIEW_API_KEY:-}" \
  "${IMAGE}" "$@"
