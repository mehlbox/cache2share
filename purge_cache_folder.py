#!/usr/bin/env python3
"""
Interactive cache cleanup tool.

Flow:
1) Ask for a filter string.
2) Match that string against the full cache key path.
3) Preview up to 20 matching entries and show how many are not shown.
4) Ask for permission before deleting.
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

try:
    import diskcache
except ModuleNotFoundError:
    print("Error: python package 'diskcache' is not installed in this environment.", file=sys.stderr)
    print("Install it with: pip install diskcache", file=sys.stderr)
    sys.exit(2)

DEFAULT_CACHE_DIRS = [
    "./filecache_audio",
    "./filecache_image",
    "./filecache_image_full",
    "./filecache_video",
    "./filecache_other",
]
PREVIEW_LIMIT = 20


def discover_cache_dirs() -> List[Path]:
    found: List[Path] = []
    for raw in DEFAULT_CACHE_DIRS:
        p = Path(raw).resolve()
        if (p / "cache.db").exists():
            found.append(p)
    return found


def iter_cache_keys(cache: "diskcache.Cache") -> Iterable[object]:
    if hasattr(cache, "iterkeys"):
        return cache.iterkeys()  # type: ignore[no-any-return]
    return iter(cache)


def normalize_key_path(key: str) -> str:
    path = key.replace("\\", "/")
    while "//" in path:
        path = path.replace("//", "/")
    return path


def collect_matches(cache_dirs: List[Path], filter_text: str) -> Tuple[int, List[Tuple[Path, str]]]:
    scanned_total = 0
    matches: List[Tuple[Path, str]] = []
    needle = filter_text.lower()

    for cache_dir in cache_dirs:
        cache = diskcache.Cache(str(cache_dir))
        try:
            for key in iter_cache_keys(cache):
                scanned_total += 1
                if not isinstance(key, str):
                    continue
                full_path = normalize_key_path(key)
                if needle in full_path.lower():
                    matches.append((cache_dir, full_path))
        finally:
            cache.close()

    return scanned_total, matches


def preview_matches(matches: List[Tuple[Path, str]]) -> None:
    shown = min(PREVIEW_LIMIT, len(matches))
    hidden = len(matches) - shown

    print("\nPreview (up to 20 files):")
    for idx, (cache_dir, full_path) in enumerate(matches[:PREVIEW_LIMIT], start=1):
        print(f"{idx:2d}. [{cache_dir.name}] {full_path}")

    print(f"\nVisible in preview: {shown}")
    print(f"Not visible in preview: {hidden}")


def confirm_delete(total_matches: int) -> bool:
    if total_matches == 0:
        return False

    answer = input(f"\nDelete {total_matches} matching cache files? [y/N]: ").strip().lower()
    return answer in {"y", "yes"}


def delete_matches(matches: List[Tuple[Path, str]]) -> int:
    grouped: Dict[Path, List[str]] = defaultdict(list)
    for cache_dir, full_path in matches:
        grouped[cache_dir].append(full_path)

    deleted_total = 0

    for cache_dir, keys in grouped.items():
        cache = diskcache.Cache(str(cache_dir))
        try:
            deleted_here = 0
            with cache.transact():
                for key in keys:
                    if cache.delete(key):
                        deleted_here += 1
            deleted_total += deleted_here
            print(f"[{cache_dir.name}] deleted {deleted_here}/{len(keys)}")
        finally:
            cache.close()

    return deleted_total


def main() -> int:
    cache_dirs = discover_cache_dirs()
    if not cache_dirs:
        print("No cache directories with cache.db were found.")
        return 1

    print("Detected cache folders:")
    for cache_dir in cache_dirs:
        print(f"- {cache_dir}")

    filter_text = input("\nEnter filter string for full path: ").strip()
    if not filter_text:
        print("No filter entered. Nothing was deleted.")
        return 0

    scanned, matches = collect_matches(cache_dirs, filter_text)
    print(f"\nScanned cache entries: {scanned}")
    print(f"Matching files: {len(matches)}")

    preview_matches(matches)

    if not confirm_delete(len(matches)):
        print("Deletion canceled.")
        return 0

    deleted = delete_matches(matches)
    print(f"\nDone. Deleted {deleted} cache files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
