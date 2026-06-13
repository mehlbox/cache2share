#!/bin/bash
###############################################################################
# Temporary NFS mounts for the preview worker — driven entirely by the config.
#
# There is nothing site-specific in this script: the NFS host, mount options and
# every share (remote export -> local mount point) are read from the same
# preview_worker_config.json the worker uses, so a single config file describes
# both where the originals live and how to reach them.
#
# Usage:
#   manage_mounts.sh up   [config]   # mount every configured share (idempotent)
#   manage_mounts.sh down [config]   # unmount them again
#
# Read-only by design. These mounts are meant to live only for the duration of a
# worker run — run_worker_docker.sh brings them up before the run and tears them
# down afterwards (even on failure). Use this script directly only to debug.
###############################################################################
set -u

ACTION="${1:-}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CONFIG="${2:-${SCRIPT_DIR}/preview_worker_config.json}"

case "$ACTION" in
  up|down) ;;
  *) echo "usage: $0 <up|down> [config]" >&2; exit 2 ;;
esac
[ -f "$CONFIG" ] || { echo "[ERROR] config not found: $CONFIG" >&2; exit 1; }

# Emit one "remote<TAB>local<TAB>host<TAB>options" line per share. Per-share
# host/options override the top-level nfs defaults.
read_shares() {
  python3 - "$CONFIG" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
nfs = cfg.get("nfs") or {}
host = nfs.get("host", "")
opts = nfs.get("options") or "ro,nolock,soft,timeo=5,retrans=3"
for s in cfg.get("shares") or []:
    remote, local = s.get("remote"), s.get("local")
    if not remote or not local:
        continue
    print("\t".join([remote, local, s.get("host", host), s.get("options", opts)]))
PY
}

rc=0
while IFS=$'\t' read -r src mp host opts; do
  [ -n "$mp" ] || continue

  if [ "$ACTION" = up ]; then
    [ -n "$host" ] || { echo "[ERROR] no nfs.host for $mp"; rc=1; continue; }
    if mountpoint -q "$mp"; then
      echo "[INFO] already mounted: $mp"
      continue
    fi
    sudo mkdir -p "$mp"
    echo "[INFO] mounting ${host}:${src} -> ${mp}"
    if sudo mount -t nfs "${host}:${src}" "$mp" -o "$opts"; then
      echo "[OK]   ${mp}"
    else
      echo "[ERROR] failed to mount ${mp} (check NFS enabled + host permissions on the NAS)"
      rc=1
    fi
  else
    if mountpoint -q "$mp"; then
      echo "[INFO] unmounting ${mp}"
      sudo umount "$mp" || { echo "[WARN] umount failed: ${mp}"; rc=1; }
    else
      echo "[INFO] not mounted: ${mp}"
    fi
  fi
done < <(read_shares)

exit $rc
