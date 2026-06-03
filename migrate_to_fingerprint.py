#!/usr/bin/env python3
"""
Migrate existing installations to fingerprint-based cache keys, access-log rows,
and the dedicated path -> fingerprint fallback table.

Run this while the Flask app is stopped. On older installations that still have
files.fingerprint populated, the migration will extract those mappings before
dropping the legacy column.

The migration is safe to run again. Existing path -> fingerprint links are kept
so a retry cannot replace a current app-generated mapping with historical data.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path

from sqlalchemy import bindparam, select, text, update as sa_update

import db
import config
import imageproc
from models import FileAccessLog
from update_fileindex import init_db

PROJECT_ROOT = Path(__file__).resolve().parent

CACHE_DIRS = {
    "audio": PROJECT_ROOT / "filecache_audio",
    "image": PROJECT_ROOT / "filecache_image",
    "image_full": PROJECT_ROOT / "filecache_image_full",
    "video": PROJECT_ROOT / "filecache_video",
    "other": PROJECT_ROOT / "filecache_other",
}
ORIGINAL_CONTENT_CACHE_LABELS = ("audio", "image_full", "video", "other")
MIGRATION_STATE_PATH = PROJECT_ROOT / ".fingerprint_cache_migration_state.json"
FOLDER_CONFIG_PATH = PROJECT_ROOT / "folder_secret_config.json"


def log(message: str) -> None:
    print(message, flush=True)


def ensure_schema() -> None:
    ddl = [
        "ALTER TABLE file_access_log ADD COLUMN IF NOT EXISTS fingerprint TEXT",
        "CREATE INDEX IF NOT EXISTS idx_file_access_log_fingerprint ON file_access_log (fingerprint)",
        "CREATE TABLE IF NOT EXISTS file_path_fingerprints (relative_path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
        "ALTER TABLE file_path_fingerprints ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ",
        "UPDATE file_path_fingerprints SET updated_at = NOW() WHERE updated_at IS NULL",
        "ALTER TABLE file_path_fingerprints ALTER COLUMN updated_at SET DEFAULT NOW()",
        "ALTER TABLE file_path_fingerprints ALTER COLUMN updated_at SET NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_file_path_fingerprints_fingerprint ON file_path_fingerprints (fingerprint)",
    ]
    with db.engine.connect() as conn:
        for stmt in ddl:
            conn.execute(text(stmt))
        conn.commit()


def drop_legacy_identity_schema() -> None:
    ddl = [
        "DROP INDEX IF EXISTS idx_files_file_identity",
        "DROP INDEX IF EXISTS idx_files_fingerprint",
        "DROP INDEX IF EXISTS idx_file_access_log_file_identity",
        "ALTER TABLE files DROP COLUMN IF EXISTS file_identity",
        "ALTER TABLE files DROP COLUMN IF EXISTS fingerprint",
        "ALTER TABLE file_access_log DROP COLUMN IF EXISTS file_identity",
    ]
    with db.engine.connect() as conn:
        for stmt in ddl:
            conn.execute(text(stmt))
        conn.commit()


def _column_exists(table_name: str, column_name: str) -> bool:
    with db.engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT 1 "
                "FROM information_schema.columns "
                "WHERE table_name = :table_name AND column_name = :column_name "
                "LIMIT 1"
            ),
            {"table_name": table_name, "column_name": column_name},
        ).scalar() is not None


def _insert_missing_path_fingerprint_links(links: dict[str, str]) -> int:
    rows = [
        {
            "relative_path": rel_path,
            "fingerprint": fingerprint,
        }
        for rel_path, fingerprint in links.items()
        if rel_path and fingerprint
    ]
    if not rows:
        return 0

    with db.engine.begin() as conn:
        result = conn.execute(
            text(
                "INSERT INTO file_path_fingerprints (relative_path, fingerprint, updated_at) "
                "VALUES (:relative_path, :fingerprint, NOW()) "
                "ON CONFLICT (relative_path) DO NOTHING"
            ),
            rows,
        )

    return max(result.rowcount or 0, 0)


def seed_path_fingerprint_links() -> dict[str, int]:
    if not _column_exists("files", "fingerprint"):
        return {"seeded": 0, "missing": 0}

    with db.engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT relative_path, fingerprint "
                "FROM files "
                "WHERE relative_path IS NOT NULL AND fingerprint IS NOT NULL"
            )
        ).mappings().all()

    links = {}
    missing = 0
    for row in rows:
        rel_path = row["relative_path"]
        fingerprint = row["fingerprint"]
        if not rel_path or not fingerprint:
            missing += 1
            continue
        links[str(rel_path)] = str(fingerprint)

    seeded = _insert_missing_path_fingerprint_links(links)
    return {"seeded": seeded, "missing": missing}


def seed_path_fingerprint_links_from_access_log() -> dict[str, int]:
    if not _column_exists("file_access_log", "fingerprint"):
        return {"seeded": 0}

    with db.engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT rel_path, fingerprint "
                "FROM file_access_log "
                "WHERE rel_path IS NOT NULL AND fingerprint IS NOT NULL "
                "ORDER BY timestamp ASC, id ASC"
            )
        ).mappings().all()

    links = {
        str(row["rel_path"]): str(row["fingerprint"])
        for row in rows
        if row["rel_path"] and row["fingerprint"]
    }
    return {"seeded": _insert_missing_path_fingerprint_links(links)}


def _load_folder_roots() -> list[tuple[str, str]]:
    try:
        with open(FOLDER_CONFIG_PATH, "r", encoding="utf-8") as fh:
            config_data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []

    roots: list[tuple[str, str]] = []
    for config in config_data:
        for folder in config.get("folders", []):
            foldername = folder.get("foldername")
            folderpath = folder.get("folderpath")
            if not foldername or not folderpath:
                continue
            roots.append((foldername, os.path.normpath(folderpath)))

    roots.sort(key=lambda item: len(item[1]), reverse=True)
    return roots


def _relative_path_from_absolute_path(path: str, folder_roots: list[tuple[str, str]]) -> str | None:
    norm_path = os.path.normpath(path)
    for foldername, root_path in folder_roots:
        prefix = root_path + os.sep
        if norm_path == root_path or norm_path.startswith(prefix):
            rel_part = os.path.relpath(norm_path, root_path).replace(os.sep, "/")
            return f"{foldername}/{rel_part}" if rel_part != "." else foldername
    return None


def seed_path_fingerprint_links_from_cache_entries(links: dict[str, str]) -> dict[str, int]:
    return {"seeded": _insert_missing_path_fingerprint_links(links)}


def load_cache_migration_state() -> tuple[dict[str, str], dict[str, str]]:
    if not MIGRATION_STATE_PATH.exists():
        return {}, {}

    try:
        with open(MIGRATION_STATE_PATH, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}, {}

    legacy_original_key_to_fingerprint = payload.get("legacy_original_key_to_fingerprint", {})
    legacy_identity_to_fingerprint = payload.get("legacy_identity_to_fingerprint", {})
    if not isinstance(legacy_original_key_to_fingerprint, dict) or not isinstance(legacy_identity_to_fingerprint, dict):
        return {}, {}

    return (
        {str(key): str(value) for key, value in legacy_original_key_to_fingerprint.items()},
        {str(key): str(value) for key, value in legacy_identity_to_fingerprint.items()},
    )


def save_cache_migration_state(
    legacy_original_key_to_fingerprint: dict[str, str],
    legacy_identity_to_fingerprint: dict[str, str],
) -> None:
    payload = {
        "legacy_original_key_to_fingerprint": legacy_original_key_to_fingerprint,
        "legacy_identity_to_fingerprint": legacy_identity_to_fingerprint,
    }
    tmp_path = MIGRATION_STATE_PATH.with_name(
        f"{MIGRATION_STATE_PATH.name}.{os.getpid()}.tmp"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=True, sort_keys=True)
        os.replace(tmp_path, MIGRATION_STATE_PATH)
    finally:
        tmp_path.unlink(missing_ok=True)


def clear_cache_migration_state() -> None:
    try:
        MIGRATION_STATE_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def build_rel_path_fingerprint_map() -> dict[str, str]:
    db_session = db.SessionFactory()
    try:
        rows = db_session.execute(
            text(
                "SELECT relative_path, fingerprint "
                "FROM file_path_fingerprints "
                "WHERE relative_path IS NOT NULL AND fingerprint IS NOT NULL"
            )
        ).mappings().all()

        rel_path_to_fingerprint: dict[str, str] = {}
        for row in rows:
            rel_path = row["relative_path"]
            fingerprint = row["fingerprint"]
            if not rel_path or not fingerprint:
                continue
            rel_path_to_fingerprint[rel_path] = fingerprint
        return rel_path_to_fingerprint
    finally:
        db.SessionFactory.remove()


def build_cache_fingerprint_maps() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    legacy_original_key_to_fingerprint, legacy_identity_to_fingerprint = load_cache_migration_state()
    rel_path_to_fingerprint: dict[str, str] = {}
    folder_roots = _load_folder_roots()

    for label in ORIGINAL_CONTENT_CACHE_LABELS:
        cache_dir = CACHE_DIRS[label]
        db_path = cache_dir / "cache.db"
        if not db_path.exists():
            continue

        conn = sqlite3.connect(str(db_path))
        try:
            cur = conn.cursor()
            cur.execute("SELECT key, filename FROM Cache WHERE raw = 1")
            rows = cur.fetchall()
        finally:
            conn.close()

        for key_blob, filename in rows:
            if not filename:
                continue

            key = (
                key_blob.decode("utf-8")
                if isinstance(key_blob, (bytes, bytearray))
                else key_blob
            )
            if not isinstance(key, str):
                continue

            cache_file_path = cache_dir / filename
            fingerprint = imageproc.build_file_fingerprint(cache_file_path)
            if not fingerprint:
                continue

            parsed_key = imageproc.parse_media_cache_key(key)
            if parsed_key is not None:
                token, _variant = parsed_key
                if key.startswith(config.MEDIA_CACHE_KEY_PREFIX):
                    continue
                legacy_identity_to_fingerprint.setdefault(token, fingerprint)
                continue

            legacy_original_key_to_fingerprint.setdefault(key, fingerprint)
            rel_path = _relative_path_from_absolute_path(key, folder_roots)
            if rel_path:
                rel_path_to_fingerprint.setdefault(rel_path, fingerprint)

    save_cache_migration_state(legacy_original_key_to_fingerprint, legacy_identity_to_fingerprint)
    return legacy_original_key_to_fingerprint, legacy_identity_to_fingerprint, rel_path_to_fingerprint


def backfill_access_log_fingerprints(rel_path_to_fingerprint: dict[str, str]) -> dict[str, int]:
    db_session = db.SessionFactory()
    try:
        access_rows = db_session.execute(
            select(FileAccessLog.id, FileAccessLog.rel_path)
            .where(
                FileAccessLog.fingerprint.is_(None),
                FileAccessLog.rel_path.isnot(None),
            )
        ).all()

        updates = []
        counts = {"updated": 0, "missing": 0}
        for row in access_rows:
            fingerprint = rel_path_to_fingerprint.get(row.rel_path)
            if not fingerprint:
                counts["missing"] += 1
                continue
            updates.append({"pk_id": row.id, "fingerprint": fingerprint})

        if updates:
            stmt = sa_update(FileAccessLog.__table__).where(
                FileAccessLog.__table__.c.id == bindparam("pk_id")
            ).values(fingerprint=bindparam("fingerprint"))
            db_session.execute(stmt, updates)
            db_session.commit()
            counts["updated"] = len(updates)

        return counts
    except Exception:
        db_session.rollback()
        raise
    finally:
        db.SessionFactory.remove()


def _cache_variant_for_key(label: str, cache_key_path: str) -> tuple[str, str]:
    if label == "image":
        path_obj = Path(cache_key_path)
        stem = path_obj.stem
        if stem.endswith("_small"):
            source_path = str(path_obj.with_name(stem[:-6] + path_obj.suffix))
            return "image_small", source_path
        return "image_display", cache_key_path
    if label == "image_full":
        return "image_full", cache_key_path
    return "orig", cache_key_path


def _unlink_unreferenced_payloads(
    cache_dir: Path,
    db_path: Path,
    payloads: dict[Path, str],
) -> None:
    if not payloads:
        return

    conn = sqlite3.connect(str(db_path))
    try:
        for payload_path, filename in payloads.items():
            referenced = conn.execute(
                "SELECT 1 FROM Cache WHERE filename = ? LIMIT 1",
                (filename,),
            ).fetchone()
            if referenced:
                continue
            try:
                payload_path.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        conn.close()


def migrate_cache(
    cache_dir: Path,
    label: str,
    legacy_original_key_to_fingerprint: dict[str, str],
    legacy_identity_to_fingerprint: dict[str, str],
) -> dict[str, int]:
    db_path = cache_dir / "cache.db"
    counts = {
        "renamed": 0,
        "already_new": 0,
        "missing_source": 0,
        "unknown_key": 0,
        "duplicate_removed": 0,
        "purged_legacy": 0,
    }

    if not db_path.exists():
        return counts

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    payloads_to_unlink: dict[Path, str] = {}
    try:
        conn.execute("BEGIN")
        cur = conn.cursor()
        cur.execute(
            "SELECT rowid, key, access_time, access_count, filename "
            "FROM Cache WHERE raw = 1 ORDER BY rowid"
        )
        rows = cur.fetchall()

        def purge_legacy_entry(target_rowid: int, target_filename: str | None) -> None:
            conn.execute("DELETE FROM Cache WHERE rowid = ?", (target_rowid,))
            if target_filename:
                payloads_to_unlink[cache_dir / target_filename] = target_filename
            counts["purged_legacy"] += 1

        for rowid, key_blob, access_time, access_count, filename in rows:
            old_key = (
                key_blob.decode("utf-8")
                if isinstance(key_blob, (bytes, bytearray))
                else key_blob
            )
            if not isinstance(old_key, str):
                counts["unknown_key"] += 1
                continue

            new_key = None
            parsed_key = imageproc.parse_media_cache_key(old_key)
            if parsed_key is not None:
                token, variant = parsed_key
                if old_key.startswith(config.MEDIA_CACHE_KEY_PREFIX):
                    counts["already_new"] += 1
                    continue
                fingerprint = legacy_identity_to_fingerprint.get(token)
                if not fingerprint:
                    counts["missing_source"] += 1
                    purge_legacy_entry(rowid, filename)
                    continue
                new_key = imageproc.build_media_cache_key(fingerprint, variant)
            else:
                variant, source_key = _cache_variant_for_key(label, old_key)
                fingerprint = legacy_original_key_to_fingerprint.get(source_key)
                if not fingerprint:
                    counts["missing_source"] += 1
                    purge_legacy_entry(rowid, filename)
                    continue
                new_key = imageproc.build_media_cache_key(fingerprint, variant)

            if not new_key or new_key == old_key:
                counts["already_new"] += 1
                continue

            cur.execute(
                "SELECT rowid, access_time, access_count, filename "
                "FROM Cache WHERE key = ? AND raw = 1",
                (new_key,),
            )
            existing = cur.fetchone()
            if existing:
                ex_rowid, ex_access_time, ex_access_count, ex_filename = existing
                keep_existing = (
                    (ex_access_count or 0) > (access_count or 0)
                    or (
                        (ex_access_count or 0) == (access_count or 0)
                        and (ex_access_time or 0.0) >= (access_time or 0.0)
                    )
                )

                if keep_existing:
                    loser_rowid = rowid
                    loser_filename = filename
                else:
                    loser_rowid = ex_rowid
                    loser_filename = ex_filename

                conn.execute("DELETE FROM Cache WHERE rowid = ?", (loser_rowid,))
                if loser_filename:
                    payloads_to_unlink[cache_dir / loser_filename] = loser_filename

                if not keep_existing:
                    conn.execute(
                        "UPDATE Cache SET key = ? WHERE rowid = ?",
                        (new_key, rowid),
                    )
                    counts["renamed"] += 1

                counts["duplicate_removed"] += 1
                continue

            conn.execute(
                "UPDATE Cache SET key = ? WHERE rowid = ?",
                (new_key, rowid),
            )
            counts["renamed"] += 1

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    _unlink_unreferenced_payloads(cache_dir, db_path, payloads_to_unlink)

    return counts


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate cache keys and access-log rows to fingerprint-based tracking."
    )
    parser.parse_args()

    log("Ensuring schema support for fingerprint ...")
    ensure_schema()
    init_db()

    log("Extracting existing path -> fingerprint links ...")
    seed_counts = seed_path_fingerprint_links()
    log(f"  path_fingerprint_links: seeded={seed_counts['seeded']} missing={seed_counts['missing']}")

    log("Seeding path links from existing access log rows ...")
    access_link_counts = seed_path_fingerprint_links_from_access_log()
    log(f"  access_log_links: seeded={access_link_counts['seeded']}")

    log("Building fingerprint map from cached original files ...")
    (
        legacy_original_key_to_fingerprint,
        legacy_identity_to_fingerprint,
        cache_rel_path_to_fingerprint,
    ) = build_cache_fingerprint_maps()
    cache_link_counts = seed_path_fingerprint_links_from_cache_entries(cache_rel_path_to_fingerprint)
    log(f"  cache_path_links: seeded={cache_link_counts['seeded']}")

    log("Backfilling fingerprints for file access log rows ...")
    rel_path_to_fingerprint = build_rel_path_fingerprint_map()
    access_counts = backfill_access_log_fingerprints(rel_path_to_fingerprint)
    log(f"  access_log: updated={access_counts['updated']} missing={access_counts['missing']}")

    log("Migrating media cache keys to fingerprint variants ...")
    for label, cache_dir in CACHE_DIRS.items():
        counts = migrate_cache(
            cache_dir,
            label,
            legacy_original_key_to_fingerprint,
            legacy_identity_to_fingerprint,
        )
        log(
            f"  [{label}] renamed={counts['renamed']} already_new={counts['already_new']}"
            f" duplicates={counts['duplicate_removed']} missing_source={counts['missing_source']}"
            f" unknown_key={counts['unknown_key']} purged_legacy={counts['purged_legacy']}"
        )

    log("Dropping legacy file_identity schema ...")
    drop_legacy_identity_schema()
    clear_cache_migration_state()
    log("Migration finished.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
