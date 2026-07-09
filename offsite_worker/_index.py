"""Index job. Internal module — the entrypoint is worker.py.

Runs at the site where the original files live (fast local disk). It asks the app
which indexed files still lack a current fingerprint, computes the three columns
that require opening a file — fingerprint, mtime, capture_time — locally, and
uploads them as small JSON batches.

This does NOT replace the app's `update_fileindex.py`. That script owns the
index: it walks the filesystem, creates and deletes rows, and derives every
path-based column. This job only fills three columns of rows that already exist.
It writes database rows and never touches the app's image cache.

Why this exists: those three columns are the only expensive part of an index run.
Over a slow remote mount an `open()` costs roughly 20-70x a `stat()`, so a full
`update_fileindex.py` pass reads every original just to derive metadata. Once
these rows are uploaded, the indexer's mtime reuse gate skips the open entirely
and the run collapses to a metadata-only walk.

Multi-site: a worker only sees the basefolders in its own config, asks only about
those, and uploads only for those. Several locations can run independently and in
any order; none of them needs to cover the whole index.

IMPORTANT — mtime equality. The indexer compares the stored mtime against
`entry.stat().st_mtime` as observed on the *app's* mount, using exact float
equality. If this machine's filesystem reports a different value, the gate never
fires and the upload silently buys nothing. Run `probe` first; it makes that
failure loud instead of invisible.
"""
import os

import _common as common
import imageproc
from _common import log


def _capture_time_iso(local_path, filetype):
    """EXIF capture time as an ISO string, or None.

    Always returned explicitly — the server rejects a row that omits the field.
    The indexer reads capture_time straight back out of any row its reuse gate
    skips, so an absent value would be persisted as "this image has no EXIF".
    """
    dt = imageproc.read_capture_time(local_path, (filetype or "").lower())
    return dt.isoformat() if dt else None


def process_item(item, *, basefolder_map, verbose=False):
    """Compute the three file-derived columns for one indexed file.

    Returns a row dict ready for upload, or None with a stats key. Pure local
    work: one stat, one 48 KiB sampled read, and for images one EXIF header read.
    """
    rel_path = item["rel_path"]
    local = common.resolve_local_path(basefolder_map, item.get("basefolder"), rel_path)

    if not local or not os.path.isfile(local):
        log(f"  skip (not found locally): {rel_path}", verbose_only=True, verbose=verbose)
        return None, "skipped"

    try:
        stat_result = os.stat(local)
        fingerprint = imageproc.build_file_fingerprint(local, stat_result=stat_result)
        if fingerprint is None:
            log(f"  skip (no fingerprint): {rel_path}", verbose_only=True, verbose=verbose)
            return None, "skipped"
        capture_time = _capture_time_iso(local, item.get("filetype"))
    except OSError as exc:
        log(f"  error reading {rel_path}: {exc}")
        return None, "errors"

    return {
        "rel_path": rel_path,
        "filename": item["filename"],
        "fingerprint": fingerprint,
        "mtime": stat_result.st_mtime,
        "capture_time": capture_time,
    }, "computed"


def upload_rows(session, server, rows, *, timeout, retries):
    resp = common.request_with_retry(
        session, "POST", f"{server}/api/index/upload",
        json={"rows": rows}, timeout=timeout, retries=retries,
    )
    return resp


def probe(session, server, basefolder_map, *, limit, timeout, retries, verbose=False):
    """Verify that this machine's mtime matches what the app's mount reports.

    Samples stale rows, stats them locally, and asks the server to stat the same
    files on its own mount. Prints a verdict. This is the one precondition the
    whole design rests on, so it gets its own command.
    """
    basefolders = sorted(basefolder_map)
    sample = []
    for page in common.iter_pages(
        session, server, "/api/index/stale",
        basefolders=basefolders, limit=min(limit, 500), timeout=timeout, retries=retries,
    ):
        for item in page.get("items", []):
            local = common.resolve_local_path(basefolder_map, item.get("basefolder"), item["rel_path"])
            if local and os.path.isfile(local):
                try:
                    sample.append({"rel_path": item["rel_path"], "mtime": os.stat(local).st_mtime})
                except OSError:
                    continue
            if len(sample) >= limit:
                break
        if len(sample) >= limit:
            break

    if not sample:
        log("probe: no stale rows resolvable locally — nothing to compare.")
        log("       (if the index is already complete, this is expected)")
        return 0

    resp = common.request_with_retry(
        session, "POST", f"{server}/api/index/mtime_probe",
        json={"paths": sample}, timeout=timeout, retries=retries,
    )
    if resp.status_code != 200:
        log(f"probe failed ({resp.status_code}): {resp.text[:300]}")
        return 1

    data = resp.json()
    log(f"probe: checked={data['checked']} matches={data['matches']} "
        f"mismatches={data['mismatches']}")
    if verbose or data["mismatches"]:
        for r in data["results"]:
            if r["status"] != "match":
                log(f"  {r['status']}: {r['rel_path']} "
                    f"worker={r.get('worker_mtime')} server={r.get('server_mtime')} "
                    f"delta={r.get('delta')}")

    if data["gate_would_fire"]:
        log("probe: OK — mtimes agree exactly; the indexer's reuse gate will fire.")
        return 0
    log("probe: FAIL — mtimes differ. Uploading rows would NOT speed up the indexer,")
    log("       because the reuse gate compares mtime with exact float equality.")
    return 1


def run(args, cfg, session, server, basefolder_map):
    batch_size = int(cfg.get("index_batch_size", cfg.get("batch_size", 500)))
    batch_size = max(1, min(batch_size, 1000))
    timeout = int(cfg.get("request_timeout", 120))
    retries = int(cfg.get("retries", 3))
    verbose = args.verbose
    max_files = args.limit if args.limit is not None else cfg.get("max_files")

    if getattr(args, "basefolder", None):
        wanted = [b for b in args.basefolder if b in basefolder_map]
        missing = [b for b in args.basefolder if b not in basefolder_map]
        if missing:
            raise SystemExit(
                f"basefolder(s) not present in this worker's config: {', '.join(missing)}"
            )
        basefolders = sorted(wanted)
    else:
        basefolders = sorted(basefolder_map)

    log(f"Index worker: basefolders={', '.join(basefolders)}")
    stats = {"seen": 0, "computed": 0, "uploaded": 0, "skipped": 0, "errors": 0, "unknown": 0}

    pending = []

    def flush():
        if not pending:
            return
        if args.dry_run:
            log(f"  would upload {len(pending)} row(s)")
            stats["uploaded"] += len(pending)
            pending.clear()
            return
        resp = upload_rows(session, server, pending, timeout=timeout, retries=retries)
        if resp.status_code != 200:
            log(f"  upload rejected ({resp.status_code}): {resp.text[:300]}")
            stats["errors"] += len(pending)
        else:
            body = resp.json()
            stats["uploaded"] += body.get("updated", 0)
            stats["unknown"] += body.get("unknown", 0)
            if body.get("unknown"):
                log(f"  {body['unknown']} row(s) unknown to the index "
                    f"(e.g. {', '.join(body.get('unknown_paths', [])[:3])})",
                    verbose_only=True, verbose=verbose)
        pending.clear()

    budget_reached = False
    for page in common.iter_pages(
        session, server, "/api/index/stale",
        basefolders=basefolders, limit=batch_size, timeout=timeout, retries=retries,
    ):
        items = page.get("items", [])
        log(f"Fetched {len(items)} stale row(s)", verbose_only=True, verbose=verbose)

        for item in items:
            if max_files is not None and stats["seen"] >= max_files:
                budget_reached = True
                break
            stats["seen"] += 1
            row, status = process_item(item, basefolder_map=basefolder_map, verbose=verbose)
            stats[status] = stats.get(status, 0) + 1
            if row is not None:
                pending.append(row)
                if len(pending) >= batch_size:
                    flush()

        if budget_reached:
            log("Reached max_files limit.")
            break

    flush()
    log("Index done. seen={seen} computed={computed} uploaded={uploaded} "
        "skipped={skipped} unknown={unknown} errors={errors}".format(**stats))
    return 0 if stats["errors"] == 0 else 1
