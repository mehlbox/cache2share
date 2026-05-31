#!/usr/bin/env python3
"""Report or delete stale diskcache payload files missing from the cache index."""

from __future__ import annotations

import argparse
import os
import sqlite3
import time
from pathlib import Path


CACHE_DIRS = (
    Path("filecache_audio"),
    Path("filecache_image"),
    Path("filecache_image_full"),
    Path("filecache_video"),
    Path("filecache_other"),
)
DB_FILES = {"cache.db", "cache.db-shm", "cache.db-wal"}


def human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def tracked_payloads(cache_dir: Path) -> set[str]:
    db_path = cache_dir / "cache.db"
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as connection:
        return {
            filename
            for (filename,) in connection.execute(
                "SELECT filename FROM Cache WHERE filename IS NOT NULL"
            )
        }


def find_stale_orphans(cache_dir: Path, cutoff: float) -> list[Path]:
    tracked = tracked_payloads(cache_dir)
    stale = []
    for root, _, filenames in os.walk(cache_dir):
        for filename in filenames:
            path = Path(root) / filename
            relative_path = path.relative_to(cache_dir).as_posix()
            if relative_path in DB_FILES or relative_path in tracked:
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    stale.append(path)
            except FileNotFoundError:
                pass
    return stale


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=24,
        help="Only report files older than this age (default: 24).",
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        help="Delete matching files. Without this flag, the command is read-only.",
    )
    parser.add_argument(
        "--cull",
        action="store_true",
        help="Cull tracked LRU entries until each cache is within its configured size limit.",
    )
    args = parser.parse_args()

    cutoff = time.time() - max(0, args.min_age_hours) * 3600
    total_count = 0
    total_bytes = 0

    for cache_dir in CACHE_DIRS:
        if not (cache_dir / "cache.db").is_file():
            continue
        stale = find_stale_orphans(cache_dir, cutoff)
        stale_bytes = sum(path.stat().st_size for path in stale if path.exists())
        total_count += len(stale)
        total_bytes += stale_bytes
        print(f"{cache_dir}: {len(stale)} stale orphans, {human_bytes(stale_bytes)}")
        if args.delete:
            for path in stale:
                path.unlink(missing_ok=True)

    action = "Deleted" if args.delete else "Would delete"
    print(f"{action} {total_count} stale orphan files, {human_bytes(total_bytes)}")

    if args.cull:
        try:
            import diskcache
        except ModuleNotFoundError:
            parser.error("--cull requires the diskcache package; run this command inside the app container")
        for cache_dir in CACHE_DIRS:
            if not (cache_dir / "cache.db").is_file():
                continue
            cache = diskcache.Cache(str(cache_dir))
            try:
                before = cache.volume()
                removed = cache.cull(retry=True)
                after = cache.volume()
                print(
                    f"{cache_dir}: culled {removed} tracked entries, "
                    f"{human_bytes(before)} -> {human_bytes(after)}"
                )
            finally:
                cache.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
