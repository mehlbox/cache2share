#!/usr/bin/env python3
"""Remote preview worker.

Runs at the site where the original image files live (fast local disk). It asks
the fileshare app which indexed images still lack a cached preview, generates the
display (1920px "webview") and small (480px thumbnail) JPEG variants locally, and
uploads only those small variants back. The full-size original therefore never
crosses the (slow) link to the app just to produce a thumbnail.

Dependencies: stdlib + Pillow + requests only. The image/fingerprint logic is
imported from ``imageproc`` (a copy of the app's dependency-light module ships
next to this script) so the variants are byte-identical to what the app would
produce on-demand — provided the same Pillow version is installed.

Usage:
    python preview_worker.py --config preview_worker_config.json [--dry-run] [-v]
    python preview_worker.py --config preview_worker_config.json --concurrency 4 -v
    python preview_worker.py --server https://share.example.com --basefolder "Fotografen"

Set --concurrency N (or "concurrency" in the config) to process N images in
parallel — image-resizing on one overlaps with uploads on another, which is what
saturates the uplink. One cursor is kept, so workers never duplicate each other.

The API key is read from $PREVIEW_API_KEY (preferred) or the config file.
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

# Ensure the bundled config.py / imageproc.py (same dir, or repo root) are importable.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

import config  # noqa: E402
import imageproc  # noqa: E402

# Guard against silently drifting from the app's fingerprint scheme.
_EXPECTED_FINGERPRINT_VERSION = "fp2"
if config.FINGERPRINT_VERSION != _EXPECTED_FINGERPRINT_VERSION:
    raise SystemExit(
        f"config fingerprint version is {config.FINGERPRINT_VERSION!r}, "
        f"expected {_EXPECTED_FINGERPRINT_VERSION!r}. Re-sync config.py with the app."
    )


def log(msg, *, verbose_only=False, verbose=False):
    if verbose_only and not verbose:
        return
    print(msg, flush=True)


def load_config(path):
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise SystemExit(f"Config {path} must be a JSON object")
    return data


def build_basefolder_map(config):
    """Derive {basefolder -> local mount point} from the config.

    The ``shares`` list is the single source of truth shared with the mount
    script: each share that carries a ``basefolder`` is an indexed image source,
    mapped to its ``local`` path. An explicit ``basefolder_map`` still wins if
    present (legacy configs), and entries merge so either form works.
    """
    mapping = {}
    for share in config.get("shares") or []:
        basefolder = share.get("basefolder")
        local = share.get("local")
        if basefolder and local:
            mapping[basefolder] = local
    # Explicit map takes precedence / supplements the derived one.
    mapping.update(config.get("basefolder_map") or {})
    return mapping


def resolve_local_path(basefolder_map, basefolder, rel_path):
    """Map an index rel_path (e.g. 'Fotografen/2024/img.jpg') to a local file.

    Mirrors the app's `root, *parts = rel_path.split('/')`: the first segment is
    the share name, the rest is the path beneath the mapped local root.
    """
    parts = rel_path.split("/")
    if not parts:
        return None
    root = parts[0]
    rest = parts[1:]
    local_root = basefolder_map.get(root) or basefolder_map.get(basefolder)
    if not local_root:
        return None
    return os.path.join(local_root, *rest)


def fetch_missing(session, server, *, basefolder, since, include, limit, cursor, timeout):
    params = {"limit": limit, "cursor": cursor}
    if basefolder:
        params["basefolder"] = basefolder
    if since:
        params["since"] = since
    if include:
        params["include"] = include
    resp = session.get(f"{server}/api/previews/missing", params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def upload_preview(session, server, *, rel_path, fingerprint, variants, timeout, retries):
    files = {
        "image_display": ("display.jpg", variants["image_display"], "image/jpeg"),
        "image_small": ("small.jpg", variants["image_small"], "image/jpeg"),
    }
    data = {"rel_path": rel_path, "fingerprint": fingerprint}
    attempt = 0
    while True:
        attempt += 1
        try:
            resp = session.post(
                f"{server}/api/previews/upload",
                data=data,
                files=files,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            if attempt > retries:
                raise
            backoff = min(2 ** attempt, 30)
            log(f"  upload error ({exc}); retry {attempt}/{retries} in {backoff}s")
            time.sleep(backoff)
            continue

        if resp.status_code in (401, 403):
            raise SystemExit(f"Authentication failed ({resp.status_code}); check PREVIEW_API_KEY.")
        if 500 <= resp.status_code < 600 and attempt <= retries:
            backoff = min(2 ** attempt, 30)
            log(f"  server {resp.status_code}; retry {attempt}/{retries} in {backoff}s")
            time.sleep(backoff)
            continue
        return resp


def process_item(session, server, item, *, basefolder_map, dry_run, timeout, retries, verbose):
    """Resolve, fingerprint, generate and (unless dry-run) upload one image.

    Returns a stats key: 'uploaded', 'skipped', 'errors', or 'dry'. Safe to call
    from a worker thread — it shares the session but keeps no other shared state.
    """
    rel_path = item["rel_path"]
    local = resolve_local_path(basefolder_map, item.get("basefolder"), rel_path)

    if not local or not os.path.isfile(local):
        log(f"  skip (not found locally): {rel_path}", verbose_only=True, verbose=verbose)
        return "skipped"

    try:
        fingerprint = imageproc.build_file_fingerprint(local)
        if fingerprint is None:
            log(f"  skip (no fingerprint): {rel_path}", verbose_only=True, verbose=verbose)
            return "skipped"
        indexed_fp = item.get("fingerprint")
        if indexed_fp and indexed_fp != fingerprint:
            log(f"  note: {rel_path} changed since index (fingerprint differs)",
                verbose_only=True, verbose=verbose)
        variants = imageproc.generate_image_variants(local)
    except Exception as exc:
        log(f"  error generating preview for {rel_path}: {exc}")
        return "errors"

    if dry_run:
        log(f"  would upload: {rel_path} ({fingerprint})")
        return "dry"

    try:
        resp = upload_preview(
            session, server,
            rel_path=rel_path, fingerprint=fingerprint, variants=variants,
            timeout=timeout, retries=retries,
        )
    except requests.RequestException as exc:
        log(f"  upload failed for {rel_path}: {exc}")
        return "errors"

    if resp.status_code == 200:
        log(f"  uploaded: {rel_path}", verbose_only=True, verbose=verbose)
        return "uploaded"
    log(f"  upload rejected ({resp.status_code}) for {rel_path}: {resp.text[:200]}")
    return "errors"


def run(args):
    config = load_config(args.config)

    server = (args.server or config.get("server_base_url") or "").rstrip("/")
    if not server:
        raise SystemExit("server_base_url is required (config or --server)")

    api_key = os.environ.get("PREVIEW_API_KEY") or config.get("api_key")
    if not api_key:
        raise SystemExit("API key required: set $PREVIEW_API_KEY or 'api_key' in config")

    basefolder_map = build_basefolder_map(config)
    if not basefolder_map:
        raise SystemExit(
            "No basefolders configured: add 'shares' (each with a 'basefolder' + "
            "'local') or a 'basefolder_map' to the config"
        )

    batch_size = int(config.get("batch_size", 200))
    max_files = args.limit if args.limit is not None else config.get("max_files")
    timeout = int(config.get("request_timeout", 120))
    retries = int(config.get("retries", 3))
    include = "unmapped" if args.unmapped_only else config.get("include")
    since = config.get("since")
    verbose = args.verbose
    concurrency = max(1, args.concurrency if args.concurrency is not None
                      else int(config.get("concurrency", 1)))

    session = requests.Session()
    session.headers["X-Preview-Api-Key"] = api_key
    # Size the connection pool to the worker count so concurrent uploads reuse
    # keep-alive sockets instead of warning / blocking on a full pool.
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=concurrency, pool_maxsize=concurrency
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    log(f"Concurrency: {concurrency}", verbose_only=True, verbose=verbose)

    stats = {"processed": 0, "uploaded": 0, "skipped": 0, "errors": 0}
    cursor = 0

    while True:
        try:
            page = fetch_missing(
                session, server,
                basefolder=args.basefolder, since=since, include=include,
                limit=batch_size, cursor=cursor, timeout=timeout,
            )
        except requests.RequestException as exc:
            raise SystemExit(f"Failed to fetch missing list: {exc}")

        items = page.get("items", [])
        log(f"Fetched {len(items)} item(s) (cursor={cursor})", verbose_only=True, verbose=verbose)

        # Take only as many items as the max_files budget allows, then process
        # the page concurrently: one cursor/fetch loop, N images in flight.
        page_items = []
        for item in items:
            if max_files is not None and stats["processed"] >= max_files:
                break
            stats["processed"] += 1
            page_items.append(item)

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [
                pool.submit(
                    process_item, session, server, item,
                    basefolder_map=basefolder_map, dry_run=args.dry_run,
                    timeout=timeout, retries=retries, verbose=verbose,
                )
                for item in page_items
            ]
            for fut in as_completed(futures):
                status = fut.result()
                if status in stats:
                    stats[status] += 1

        next_cursor = page.get("next_cursor")
        if next_cursor is None:
            break
        if max_files is not None and stats["processed"] >= max_files:
            log("Reached max_files limit.")
            break
        cursor = next_cursor

    log(
        "Done. processed={processed} uploaded={uploaded} "
        "skipped={skipped} errors={errors}".format(**stats)
    )
    return 0 if stats["errors"] == 0 else 1


def main():
    parser = argparse.ArgumentParser(description="Generate and upload image previews to the fileshare app.")
    parser.add_argument("--config", help="Path to JSON config file")
    parser.add_argument("--server", help="Override server_base_url")
    parser.add_argument("--basefolder", help="Only process this basefolder")
    parser.add_argument("--limit", type=int, help="Max files to process this run")
    parser.add_argument("--concurrency", type=int,
                        help="Images to process in parallel (default 1, or 'concurrency' in config)")
    parser.add_argument("--unmapped-only", action="store_true",
                        help="Only fetch files with no fingerprint mapping yet (bulk first pass)")
    parser.add_argument("--dry-run", action="store_true", help="Resolve + generate but do not upload")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
