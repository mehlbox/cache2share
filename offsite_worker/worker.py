#!/usr/bin/env python3
"""THE ENTRYPOINT of offsite_worker/. Everything else here is an internal module (_*.py).

Runs at a storage site, where the originals sit on fast local disk, and pushes
small results back to the app over the slow link.

    python worker.py <command> --config worker_config.json

    probe     verify this machine's mtime matches the app's view. Run this FIRST:
              if mtimes disagree, `index` uploads data the app cannot use, and
              nothing will say so.
    status    per-basefolder index coverage, as the server sees it.
    index     compute fingerprint / mtime / capture_time for already-indexed
              files and upload them. Writes database rows only — never a byte of
              the image cache. Safe to schedule; defaults to every share in the
              config.
    previews  generate the 1920px display + 480px thumbnail JPEG variants and
              upload them. Fills the size-limited image cache, so it REQUIRES an
              explicit --basefolder and is never a scheduled job. See below.

WHAT THIS IS NOT
----------------
This does not replace `update_fileindex.py`, and it cannot. That script runs on
the app host and is the authority on what exists: it walks the filesystem,
creates and deletes rows, derives basefolder/category/titel/performance_date from
each path, reads transcripts, and recomputes hit counts.

This worker never walks, never creates a row, never deletes one. It only fills in
the three columns that require opening a file — fingerprint, mtime, capture_time
— for rows the indexer already created. Doing that here, where the bytes are
local, is what lets `update_fileindex.py` skip opening originals over NFS.

    update_fileindex.py   app host    authoritative, required, nightly
    worker.py index       storage     optional accelerator, safe to schedule
    worker.py previews    storage     optional, manual, one folder at a time

PREVIEWS ARE DELIBERATELY AWKWARD
---------------------------------
The image cache is a bounded, demand-filled resource: viewers warm it by opening
images, so it holds what people actually look at. Bulk-generating previews for a
whole library would evict precisely that. So `previews` refuses to run without
--basefolder, and there is no command that chains it after `index`.

Each site's config lists only the shares it can reach, and every request is
scoped to those basefolders. Uploads only ever UPDATE rows the app already
indexed, so several locations can run independently, in any order, and none of
them needs to cover the whole index.

The API key is read from $PREVIEW_API_KEY (preferred) or the config file.
"""
import argparse
import sys

import _common as common
import _index
import _previews
from _common import log


def cmd_status(args, cfg, session, server, basefolder_map):
    timeout = int(cfg.get("request_timeout", 120))
    retries = int(cfg.get("retries", 3))
    params = {"basefolder": sorted(basefolder_map)} if basefolder_map else {}
    resp = common.request_with_retry(
        session, "GET", f"{server}/api/index/status",
        params=params, timeout=timeout, retries=retries,
    )
    if resp.status_code != 200:
        log(f"status failed ({resp.status_code}): {resp.text[:300]}")
        return 1
    data = resp.json()
    log(f"fingerprint version: {data.get('fingerprint_version')}")
    rows = data.get("basefolders", [])
    if not rows:
        log("no matching basefolders on the server")
        return 0
    width = max(len(r["basefolder"] or "") for r in rows)
    log(f"{'basefolder'.ljust(width)}  {'total':>8} {'have_fp':>8} {'stale':>8}  complete")
    for r in rows:
        log(f"{(r['basefolder'] or '').ljust(width)}  {r['total']:>8} "
            f"{r['have_fingerprint']:>8} {r['stale']:>8}  {r['pct_complete']:>5.1f}%")
    return 0


def cmd_probe(args, cfg, session, server, basefolder_map):
    timeout = int(cfg.get("request_timeout", 120))
    retries = int(cfg.get("retries", 3))
    return _index.probe(
        session, server, basefolder_map,
        limit=args.limit or 25, timeout=timeout, retries=retries, verbose=args.verbose,
    )


def cmd_previews(args, cfg, session, server, basefolder_map):
    """Guard the image cache: previews are opt-in, one folder at a time.

    Generated previews are uploaded into a size-limited LRU cache that viewers
    otherwise fill on demand. Sweeping a whole library would evict the images
    people actually opened, so refuse to run library-wide.
    """
    if not args.basefolder:
        raise SystemExit(
            "previews requires an explicit --basefolder (repeatable).\n"
            "  Generated previews are written into the app's size-limited image\n"
            "  cache, which viewers normally fill on demand. Sweeping every share\n"
            "  would evict the images people actually opened. Name the folder you\n"
            "  want warmed, e.g.:\n"
            f"    python worker.py previews --basefolder \"{sorted(basefolder_map)[0]}\"\n"
            f"  available here: {', '.join(sorted(basefolder_map))}"
        )
    return _previews.run(args, cfg, session, server, basefolder_map)


COMMANDS = {
    "probe": cmd_probe,
    "status": cmd_status,
    "index": _index.run,
    "previews": cmd_previews,
}


def build_parser():
    parser = argparse.ArgumentParser(
        description="Remote index/preview worker for the fileshare app. "
                    "Does not replace update_fileindex.py — it only makes it fast.",
    )
    parser.add_argument("command", choices=list(COMMANDS), help="What to run")
    parser.add_argument("--config", help="Path to JSON config file")
    parser.add_argument("--server", help="Override server_base_url")
    parser.add_argument(
        "--basefolder", action="append",
        help="Restrict to this basefolder; repeatable. Must be present in the "
             "worker's own config. Optional for index/probe/status (default: "
             "every share it can see); REQUIRED for previews",
    )
    parser.add_argument("--limit", type=int, help="Max files this run (probe: sample size)")
    parser.add_argument("--concurrency", type=int,
                        help="Images processed in parallel (previews only)")
    parser.add_argument("--unmapped-only", action="store_true",
                        help="previews: only files with no fingerprint mapping yet")
    parser.add_argument("--dry-run", action="store_true", help="Compute but do not upload")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main():
    args = build_parser().parse_args()
    cfg = common.load_config(args.config)

    server = common.resolve_server(args, cfg)
    api_key = common.resolve_api_key(cfg)

    basefolder_map = common.build_basefolder_map(cfg)
    if not basefolder_map:
        raise SystemExit(
            "No basefolders configured: add 'shares' (each with a 'basefolder' + "
            "'local') or a 'basefolder_map' to the config"
        )

    concurrency = max(1, args.concurrency if args.concurrency is not None
                      else int(cfg.get("concurrency", 1)))
    session = common.build_session(api_key, concurrency=concurrency)

    sys.exit(COMMANDS[args.command](args, cfg, session, server, basefolder_map))


if __name__ == "__main__":
    main()
