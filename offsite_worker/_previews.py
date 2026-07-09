"""Preview job. Internal module — the entrypoint is worker.py.

Optional and manual. Runs at the site where the original image files live (fast
local disk). It asks the fileshare app which indexed images still lack a cached
preview, generates the display (1920px "webview") and small (480px thumbnail)
JPEG variants locally, and uploads only those small variants back. The full-size
original therefore never crosses the (slow) link to produce a thumbnail.

Uploads land in the app's size-limited LRU image cache, which viewers normally
fill on demand so that it holds the images people actually open. Warming a whole
library would evict exactly those, which is why worker.py refuses to run this
without an explicit --basefolder and never chains it after `index`.

Dependencies: stdlib + Pillow + requests only. The image/fingerprint logic is
imported from ``imageproc`` (the app's dependency-light module, read from the
repo bind-mount) so the variants are byte-identical to what the app would produce
on-demand — provided the same Pillow version is installed.

Set concurrency > 1 to process N images in parallel — image-resizing on one
overlaps with uploads on another, which is what saturates the uplink. One cursor
is kept, so workers never duplicate each other.
"""
import os
from concurrent.futures import ThreadPoolExecutor, as_completed

import _common as common
import imageproc
from _common import log


def upload_preview(session, server, *, rel_path, fingerprint, variants, timeout, retries):
    files = {
        "image_display": ("display.jpg", variants["image_display"], "image/jpeg"),
        "image_small": ("small.jpg", variants["image_small"], "image/jpeg"),
    }
    data = {"rel_path": rel_path, "fingerprint": fingerprint}
    return common.request_with_retry(
        session, "POST", f"{server}/api/previews/upload",
        data=data, files=files, timeout=timeout, retries=retries,
    )


def process_item(session, server, item, *, basefolder_map, dry_run, timeout, retries, verbose):
    """Resolve, fingerprint, generate and (unless dry-run) upload one image.

    Returns a stats key: 'uploaded', 'skipped', 'errors', or 'dry'. Safe to call
    from a worker thread — it shares the session but keeps no other shared state.
    """
    rel_path = item["rel_path"]
    local = common.resolve_local_path(basefolder_map, item.get("basefolder"), rel_path)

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
    except Exception as exc:
        log(f"  upload failed for {rel_path}: {exc}")
        return "errors"

    if resp.status_code == 200:
        log(f"  uploaded: {rel_path}", verbose_only=True, verbose=verbose)
        return "uploaded"
    log(f"  upload rejected ({resp.status_code}) for {rel_path}: {resp.text[:200]}")
    return "errors"


def run(args, cfg, session, server, basefolder_map):
    batch_size = int(cfg.get("batch_size", 200))
    max_files = args.limit if args.limit is not None else cfg.get("max_files")
    timeout = int(cfg.get("request_timeout", 120))
    retries = int(cfg.get("retries", 3))
    include = "unmapped" if getattr(args, "unmapped_only", False) else cfg.get("include")
    since = cfg.get("since")
    verbose = args.verbose
    concurrency = max(1, args.concurrency if args.concurrency is not None
                      else int(cfg.get("concurrency", 1)))

    if getattr(args, "basefolder", None):
        missing = [b for b in args.basefolder if b not in basefolder_map]
        if missing:
            raise SystemExit(
                f"basefolder(s) not present in this worker's config: {', '.join(missing)}"
            )
        basefolders = sorted(args.basefolder)
    else:
        basefolders = sorted(basefolder_map)

    log(f"Preview worker: basefolders={', '.join(basefolders)}")
    log(f"Concurrency: {concurrency}", verbose_only=True, verbose=verbose)

    stats = {"processed": 0, "uploaded": 0, "skipped": 0, "errors": 0, "dry": 0}
    budget_reached = False

    for page in common.iter_pages(
        session, server, "/api/previews/missing",
        basefolders=basefolders, limit=batch_size, timeout=timeout, retries=retries,
        extra_params={"since": since, "include": include},
    ):
        items = page.get("items", [])
        log(f"Fetched {len(items)} item(s)", verbose_only=True, verbose=verbose)

        page_items = []
        for item in items:
            if max_files is not None and stats["processed"] >= max_files:
                budget_reached = True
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

        if budget_reached:
            log("Reached max_files limit.")
            break

    log("Previews done. processed={processed} uploaded={uploaded} "
        "skipped={skipped} errors={errors}".format(**stats))
    return 0 if stats["errors"] == 0 else 1
