#!/usr/bin/env python3
"""
migrate_cache_keys.py

Run with:
docker compose run --rm flask-app python migrate_cache_keys.py --dry-run

Migrates diskcache entries from URL-subpath keys
    e.g.  "ShareName/Ordner/datei.mp3"
to absolute filesystem path keys
    e.g.  "/mnt/ShareName/Ordner/datei.mp3"

Background
----------
serve_file() previously used `subpath` (the URL path segment after /media/) as
the diskcache key.  Because the same physical file can be reachable via multiple
share names (e.g. "Fotografen/..." and "app_share/Fotografen/..."), the file
was cached redundantly.

After the fix, serve_file() uses `str(full_path)` – the resolved absolute
filesystem path – as the cache key.  This script migrates existing entries so
the cache does not have to be rebuilt from scratch.

Strategy
--------
* Keys are renamed directly in the SQLite database (cache.db) without copying
  any payload files.  This makes migration instant even for multi-GB entries.
* When two old keys map to the same new key (true duplicates), the entry with
  the higher access_count is kept.  Ties are broken by access_time (newer wins).
  The losing entry's database row AND its on-disk payload file are deleted.

Usage
-----
    # Preview – no changes written:
    python migrate_cache_keys.py --dry-run

    # Apply migration:
    python migrate_cache_keys.py

The script is safe to run while the Flask app is stopped.
Do NOT run it while the app is serving requests.
"""

import argparse
import json
import os
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent

FOLDER_CONFIG_PATH = PROJECT_ROOT / "folder_secret_config.json"

CACHE_DIRS = {
    "audio":      PROJECT_ROOT / "filecache_audio",
    "image":      PROJECT_ROOT / "filecache_image",
    "image_full": PROJECT_ROOT / "filecache_image_full",
    "video":      PROJECT_ROOT / "filecache_video",
    "other":      PROJECT_ROOT / "filecache_other",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_share_map() -> dict[str, str]:
    """Return {foldername: resolved_absolute_folderpath} from folder_secret_config.json.

    If the same foldername appears under multiple secrets the first occurrence
    wins (they must point to the same physical path anyway).
    """
    with open(FOLDER_CONFIG_PATH, encoding="utf-8") as fh:
        config = json.load(fh)

    share_map: dict[str, str] = {}
    for item in config:
        for folder in item.get("folders", []):
            name = folder["foldername"]
            path = str(Path(folder["folderpath"]).resolve())
            if name not in share_map:
                share_map[name] = path
    return share_map


def old_key_to_new_key(old_key: str, share_map: dict[str, str]) -> str | None:
    """Convert a relative subpath cache key to an absolute filesystem path key.

    Returns None when the key is already absolute or the share name is unknown.
    """
    if old_key.startswith("/"):
        return None  # already a full-path key – nothing to do

    parts = old_key.split("/")
    if not parts or not parts[0]:
        return None

    root = parts[0]
    rest = parts[1:]

    base_path = share_map.get(root)
    if base_path is None:
        return None  # share name not found in config

    new_path = Path(base_path).joinpath(*rest) if rest else Path(base_path)
    return str(new_path.resolve())


# ---------------------------------------------------------------------------
# Per-cache migration
# ---------------------------------------------------------------------------

def migrate_cache(
    cache_dir: Path,
    label: str,
    share_map: dict[str, str],
    dry_run: bool,
) -> None:
    db_path = cache_dir / "cache.db"
    if not db_path.exists():
        print(f"  [{label}] cache.db not found – skipping.")
        return

    print(f"\n[{label}]  {db_path}")

    conn = sqlite3.connect(str(db_path), isolation_level=None)  # autocommit off below
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("BEGIN")

        cur = conn.cursor()

        # Fetch all string-keyed rows (raw=1 → key stored as UTF-8 bytes).
        # Ordered by rowid so the first occurrence of each canonical path is
        # processed before potential duplicates.
        cur.execute(
            "SELECT rowid, key, access_time, access_count, filename "
            "FROM Cache WHERE raw = 1 ORDER BY rowid"
        )
        rows = cur.fetchall()

        counts = {
            "renamed":   0,
            "duplicate_removed": 0,
            "already_absolute":  0,
            "unknown_share":     0,
            "error":     0,
        }

        for rowid, key_blob, access_time, access_count, filename in rows:
            # Decode key
            try:
                old_key: str = (
                    key_blob.decode("utf-8")
                    if isinstance(key_blob, (bytes, bytearray))
                    else key_blob
                )
            except UnicodeDecodeError:
                print(f"  WARN  rowid={rowid}: cannot decode key blob – skipping.")
                counts["error"] += 1
                continue

            new_key = old_key_to_new_key(old_key, share_map)

            if new_key is None:
                if old_key.startswith("/"):
                    counts["already_absolute"] += 1
                else:
                    print(f"  DEL   unknown share in key: {old_key!r}")
                    if not dry_run:
                        conn.execute("DELETE FROM Cache WHERE rowid = ?", (rowid,))
                        if filename:
                            file_to_delete = cache_dir / filename
                            try:
                                file_to_delete.unlink(missing_ok=True)
                            except OSError as exc:
                                print(f"  WARN  could not delete {file_to_delete}: {exc}")
                    counts["unknown_share"] += 1
                continue

            # Check whether the target key already exists in the DB.
            # Keys must be passed as str (TEXT) – diskcache stores string keys
            # with TEXT affinity, not as BLOB.
            cur.execute(
                "SELECT rowid, access_time, access_count, filename "
                "FROM Cache WHERE key = ? AND raw = 1",
                (new_key,),
            )
            existing = cur.fetchone()

            if existing:
                ex_rowid, ex_access_time, ex_access_count, ex_filename = existing

                # Decide which entry to keep based on access_count, then access_time.
                keep_existing = (
                    (ex_access_count or 0) > (access_count or 0)
                    or (
                        (ex_access_count or 0) == (access_count or 0)
                        and (ex_access_time or 0.0) >= (access_time or 0.0)
                    )
                )

                if keep_existing:
                    # Existing new-key entry wins → delete this old-key row.
                    loser_rowid    = rowid
                    loser_filename = filename
                    print(
                        f"  DUP   keep existing | del old  "
                        f"old={old_key!r}  new={new_key!r}"
                    )
                else:
                    # Current old-key row wins → delete the existing new-key row,
                    # then rename current row to the new key.
                    loser_rowid    = ex_rowid
                    loser_filename = ex_filename
                    print(
                        f"  DUP   keep current  | del exist "
                        f"old={old_key!r}  new={new_key!r}"
                    )

                if not dry_run:
                    # Remove the losing DB row.
                    conn.execute("DELETE FROM Cache WHERE rowid = ?", (loser_rowid,))

                    # Remove the losing payload file (if any).
                    if loser_filename:
                        file_to_delete = cache_dir / loser_filename
                        try:
                            file_to_delete.unlink(missing_ok=True)
                        except OSError as exc:
                            print(f"  WARN  could not delete {file_to_delete}: {exc}")

                    # If the current row won, rename it to the new key.
                    if not keep_existing:
                        conn.execute(
                            "UPDATE Cache SET key = ? WHERE rowid = ?",
                            (new_key, rowid),
                        )

                counts["duplicate_removed"] += 1
                if not keep_existing:
                    counts["renamed"] += 1

            else:
                # No collision – plain rename.
                print(f"  REN   {old_key!r}  →  {new_key!r}")
                if not dry_run:
                    conn.execute(
                        "UPDATE Cache SET key = ? WHERE rowid = ?",
                        (new_key, rowid),
                    )
                counts["renamed"] += 1

        if not dry_run:
            conn.execute("COMMIT")
        else:
            conn.execute("ROLLBACK")

        print(
            f"  → renamed={counts['renamed']}  "
            f"duplicates_removed={counts['duplicate_removed']}  "
            f"already_absolute={counts['already_absolute']}  "
            f"unknown_share={counts['unknown_share']}  "
            f"errors={counts['error']}"
        )

    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate diskcache keys from URL-subpath to absolute filesystem path."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be changed without writing anything.",
    )
    args = parser.parse_args()

    if args.dry_run:
        print("=" * 60)
        print("DRY RUN – no changes will be written")
        print("=" * 60)

    share_map = load_share_map()
    print(f"\nLoaded {len(share_map)} share mappings from {FOLDER_CONFIG_PATH}:")
    for name, path in sorted(share_map.items()):
        print(f"  {name!r:40s} → {path!r}")

    for label, cache_dir in CACHE_DIRS.items():
        migrate_cache(cache_dir, label, share_map, dry_run=args.dry_run)

    print()
    if args.dry_run:
        print("Dry run complete.  Re-run without --dry-run to apply.")
    else:
        print("Migration complete.")


if __name__ == "__main__":
    main()
