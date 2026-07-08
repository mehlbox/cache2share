"""Local preview generator.

Runs **on the app host** (inside the flask-app container, like update_fileindex.py)
and pre-generates the image_display (1920px) + image_small (480px) JPEG variants
for the app's own local files, writing them straight into `filecache_image` with
the exact `fp:<fingerprint>#<variant>` keys the app serves from.

Unlike tools/preview_worker.py — which is for *remote* sites behind a slow link
and uploads variants over HTTP — this shares the app's disk, Pillow and cache, so
it needs no PREVIEW_API_KEY, no running HTTP endpoint, and no app restart. It is
idempotent: images whose variants are already cached are skipped, so re-runs
(e.g. on cron, after adding photos) are cheap.

Folders come from the same folder_secret_config.json the indexer reads, so
basefolders/paths always agree with the index.

Usage (from the project root, working_dir /app in the container):
    docker compose exec flask-app python generate_previews.py                 # all folders
    docker compose exec flask-app python generate_previews.py "Urlaub am Bodensee"
    docker compose exec flask-app python generate_previews.py --concurrency 4 --dry-run -v
    docker compose exec flask-app python generate_previews.py --write-mapping  # also record rel_path->fingerprint

Only variants matter for fast serving; --write-mapping additionally records the
path->fingerprint rows the app would otherwise compute on first access (the app
trusts those rows for one hour, so their serving benefit is short-lived — the
main, durable win is the warmed cache).
"""
import argparse
import io
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Optional

# Run from the repo root; make sibling modules (config, imageproc, db, models) importable.
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

import diskcache  # noqa: E402
from sqlalchemy.dialects.postgresql import insert as pg_insert  # noqa: E402

import config  # noqa: E402
import imageproc  # noqa: E402
import db  # noqa: E402
from models import FilePathFingerprint  # noqa: E402
from flask_app import auth  # noqa: E402

# These mirror flask_app/app.py's cache wiring. Keep them in sync (or, better,
# factor _create_media_cache + CACHE_DIRS into a shared module both import).
IMAGE_CACHE_DIR = os.path.join(PROJECT_ROOT, "filecache_image")
EVICTION_POLICY = "least-recently-used"

FOLDER_CONFIG = os.path.join(PROJECT_ROOT, "folder_secret_config.json")
IGNORED_DIRS = {"@eaDir", ".app", "#recycle", "Transkription"}


def log(msg):
    print(msg, flush=True)


def open_image_cache():
    """Open filecache_image exactly as the app does, so we never rewrite its
    configured size_limit / eviction policy."""
    cfg = auth.return_app_config()
    size_limit = int(cfg["filecache_size_limit_image"]) * 1024 ** 3
    cache = diskcache.Cache(IMAGE_CACHE_DIR, size_limit=size_limit,
                            eviction_policy=EVICTION_POLICY)
    return cache, size_limit


def load_folders(only_folders: Optional[set]):
    """Yield (foldername, folderpath) from folder_secret_config.json, mirroring
    update_fileindex.py so basefolders line up with the index."""
    with open(FOLDER_CONFIG, "r", encoding="utf-8") as fh:
        config_data = json.load(fh)
    seen = set()
    for entry in config_data:
        for folder in entry.get("folders", []):
            name = folder.get("foldername")
            path = folder.get("folderpath")
            if not name or not path or name in seen:
                continue
            if only_folders is not None and name not in only_folders:
                continue
            seen.add(name)
            yield name, os.path.normpath(path)


def iter_images(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in IGNORED_DIRS]
        for name in filenames:
            if os.path.splitext(name)[1].lower() in config.IMAGE_FILETYPES:
                yield os.path.join(dirpath, name)


def process_one(cache, path, rel_path, *, dry_run, write_mapping, pending_maps):
    """Generate + cache one image's variants. Returns a stats key.

    Thread-safe: diskcache handles concurrent writers; DB mapping rows are
    collected into `pending_maps` and flushed once on the main thread.
    """
    fingerprint = imageproc.build_file_fingerprint(path)
    if not fingerprint:
        return "errors"

    keys = {v: imageproc.build_media_cache_key(fingerprint, v)
            for v in ("image_display", "image_small")}

    already = all(k in cache for k in keys.values())
    if write_mapping:
        pending_maps.append((rel_path, fingerprint))

    if already:
        return "already"
    if dry_run:
        return "would"

    try:
        variants = imageproc.generate_image_variants(path)
    except Exception as exc:  # corrupt/unsupported image — report, keep going
        log(f"  ERROR generating {rel_path}: {exc}")
        return "errors"

    for variant, key in keys.items():
        cache.set(key, io.BytesIO(variants[variant]), read=True)
    return "warmed"


def flush_mappings(pending_maps):
    """Upsert collected rel_path -> fingerprint rows (batched), like the app's
    _upsert_fingerprint_for_rel_path but in bulk."""
    if not pending_maps:
        return 0
    now = datetime.now().astimezone()
    rows = [{"relative_path": rp, "fingerprint": fp, "updated_at": now}
            for rp, fp in pending_maps]
    session = db.SessionFactory()
    try:
        for i in range(0, len(rows), 500):
            batch = rows[i:i + 500]
            stmt = pg_insert(FilePathFingerprint).values(batch)
            stmt = stmt.on_conflict_do_update(
                index_elements=["relative_path"],
                set_={"fingerprint": stmt.excluded.fingerprint,
                      "updated_at": stmt.excluded.updated_at},
            )
            session.execute(stmt)
        session.commit()
        return len(rows)
    except Exception as exc:
        session.rollback()
        log(f"  WARNING: mapping upsert failed: {exc}")
        return 0
    finally:
        db.SessionFactory.remove()


def run(folder_name, folder_path, *, cache, concurrency, dry_run, write_mapping, verbose):
    if not os.path.isdir(folder_path):
        log(f"WARNING: '{folder_path}' is not a directory — skipping '{folder_name}'")
        return {}

    base_prefix = folder_path + os.sep
    paths = sorted(iter_images(folder_path))
    total = len(paths)
    log(f"Folder '{folder_name}': {total} image(s) under {folder_path}")
    if not total:
        return {}

    def rel_of(p):
        rest = p[len(base_prefix):] if p.startswith(base_prefix) else os.path.relpath(p, folder_path)
        return f"{folder_name}/{rest.replace(os.sep, '/')}"

    stats = {"warmed": 0, "already": 0, "would": 0, "errors": 0}
    pending_maps = []
    start = time.monotonic()
    done = 0

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futs = {
            pool.submit(process_one, cache, p, rel_of(p),
                        dry_run=dry_run, write_mapping=write_mapping,
                        pending_maps=pending_maps): p
            for p in paths
        }
        for fut in as_completed(futs):
            status = fut.result()
            stats[status] = stats.get(status, 0) + 1
            done += 1
            if verbose and status in ("warmed", "would"):
                log(f"  {status}: {rel_of(futs[fut])}")
            if done % 50 == 0 or done == total:
                rate = done / max(time.monotonic() - start, 1e-6)
                log(f"  progress: {done}/{total} ({rate:.1f}/s) "
                    f"warmed={stats['warmed']} already={stats['already']} "
                    f"would={stats['would']} errors={stats['errors']}")

    if write_mapping and not dry_run:
        n = flush_mappings(pending_maps)
        log(f"  recorded {n} path->fingerprint mapping(s)")

    log(f"Folder '{folder_name}' done in {time.monotonic() - start:.0f}s: "
        f"warmed={stats['warmed']} already-cached={stats['already']} "
        f"would-warm={stats['would']} errors={stats['errors']}")
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("folders", nargs="*", help="Only these foldernames (default: all configured)")
    ap.add_argument("--concurrency", type=int, default=3, help="Images processed in parallel (default 3)")
    ap.add_argument("--dry-run", action="store_true", help="Report what would be warmed; write nothing")
    ap.add_argument("--write-mapping", action="store_true",
                    help="Also upsert rel_path->fingerprint rows (see module docstring)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    only_folders = set(args.folders) or None
    folders = list(load_folders(only_folders))
    if only_folders:
        missing = only_folders - {name for name, _ in folders}
        if missing:
            log(f"WARNING: no such configured folder(s): {', '.join(sorted(missing))}")
    if not folders:
        raise SystemExit("No matching folders in folder_secret_config.json")

    cache, size_limit = open_image_cache()
    log(f"Cache: {IMAGE_CACHE_DIR} (size_limit={size_limit / 1024**3:.0f} GiB, {EVICTION_POLICY})")
    log(f"Concurrency: {args.concurrency}"
        f"{'  [DRY RUN]' if args.dry_run else ''}"
        f"{'  [+mapping]' if args.write_mapping else ''}")

    totals = {"warmed": 0, "already": 0, "would": 0, "errors": 0}
    overall = time.monotonic()
    try:
        for name, path in folders:
            stats = run(name, path, cache=cache, concurrency=args.concurrency,
                        dry_run=args.dry_run, write_mapping=args.write_mapping,
                        verbose=args.verbose)
            for k, v in stats.items():
                totals[k] = totals.get(k, 0) + v
    finally:
        cache.close()

    log(f"All done in {time.monotonic() - overall:.0f}s. "
        f"warmed={totals['warmed']} already-cached={totals['already']} "
        f"would-warm={totals['would']} errors={totals['errors']}")
    return 0 if totals["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
