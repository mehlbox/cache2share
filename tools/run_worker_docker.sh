#!/bin/bash
###############################################################################
# Run the preview worker inside Docker (no Python deps installed on the host).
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
# Any arguments are passed straight through to preview_worker.py, e.g.:
#   ./run_worker_docker.sh --config tools/preview_worker_config.json --dry-run -v
#   ./run_worker_docker.sh --config tools/preview_worker_config.json -v
#
# PREVIEW_API_KEY is read from the host environment if set (overrides the config).
# PREVIEW_WORKER_CONFIG overrides which config file drives the mounts (defaults to
# tools/preview_worker_config.json).
###############################################################################
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TOOLS_DIR="${REPO_ROOT}/tools"
IMAGE="preview-worker:latest"
CONFIG="${PREVIEW_WORKER_CONFIG:-${TOOLS_DIR}/preview_worker_config.json}"

# Mount the configured shares for the lifetime of this run only.
"${TOOLS_DIR}/manage_mounts.sh" up "$CONFIG"
trap '"${TOOLS_DIR}/manage_mounts.sh" down "$CONFIG"' EXIT

echo "[INFO] Building ${IMAGE} ..."
docker build -q -t "${IMAGE}" -f "${TOOLS_DIR}/Dockerfile" "${REPO_ROOT}" >/dev/null

echo "[INFO] Running worker ..."
docker run --rm \
  -v "${REPO_ROOT}:/app:ro" \
  -v "/mnt:/mnt:ro" \
  -e "PREVIEW_API_KEY=${PREVIEW_API_KEY:-}" \
  "${IMAGE}" "$@"
