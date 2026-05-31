"""
Migrate SQLite databases (search.db + access_log.db) to PostgreSQL.

run command:
docker compose run --rm flask-app python migrate_to_postgres.py

Development (APP_ENV=development):
  - Allowed to run multiple times: tables are TRUNCATED before each run.

Production (APP_ENV=production):
  - Re-runs the file index migration safely via PostgreSQL upsert.
  - Skips access-log migration if source and target row counts already match.
  - Aborts on ambiguous non-empty access-log targets to avoid duplicate logs.
  - Set FORCE_MIGRATION=1 to bypass these guards if you are sure.
"""

import os
import sqlite3
import sys
from datetime import datetime, timezone, date

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

import db
import helperfunctions as hf
from models import Base, FileIndexEntry, FileAccessLog, FilePathFingerprint

APP_ENV = os.environ.get("APP_ENV", "production")
FORCE_MIGRATION = os.environ.get("FORCE_MIGRATION", "0") == "1"

SQLITE_FILEINDEX = os.environ.get("SQLITE_FILEINDEX_PATH", "search.db")
SQLITE_ACCESSLOG = os.environ.get("SQLITE_ACCESSLOG_PATH", "access_log.db")

BATCH_SIZE = 500


def _parse_sqlite_timestamp(ts_str: str) -> datetime:
    """Parse an ISO-8601 timestamp string from SQLite and return timezone-aware datetime."""
    if not ts_str:
        return datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return datetime.now(timezone.utc)


def _parse_sqlite_date(date_str: str):
    """Parse a YYYY-MM-DD date string; return date object or None."""
    if not date_str:
        return None
    try:
        return date.fromisoformat(date_str.strip())
    except Exception:
        return None


def _target_row_count(engine, table_class) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(f"SELECT COUNT(*) FROM {table_class.__tablename__}")
        ).scalar()


def _sqlite_row_count(path: str, table_name: str) -> int:
    src = sqlite3.connect(path)
    try:
        return src.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
    finally:
        src.close()


def _prepare_target(
    engine,
    table_class,
    label: str,
    *,
    allow_existing: bool = False,
    source_count: int | None = None,
) -> str:
    """Return 'migrate' or 'skip' after applying environment-specific guards."""
    count = _target_row_count(engine, table_class)

    if APP_ENV == "development":
        with engine.connect() as conn:
            conn.execute(
                text(f"TRUNCATE TABLE {table_class.__tablename__} RESTART IDENTITY CASCADE")
            )
            conn.commit()
        print(f"[{label}] Truncated {table_class.__tablename__} (development mode).")
        return "migrate"

    if count == 0:
        return "migrate"

    if FORCE_MIGRATION:
        print(f"[{label}] WARNING: FORCE_MIGRATION=1 - inserting into non-empty table ({count} rows).")
        return "migrate"

    if allow_existing:
        print(f"[{label}] Target already has {count} rows; continuing with upsert migration.")
        return "migrate"

    if source_count is not None and count == source_count:
        print(
            f"[{label}] Target already has {count} rows, matching SQLite source; "
            "skipping to avoid duplicate log entries."
        )
        return "skip"

    print(
        f"[{label}] ERROR: Table '{table_class.__tablename__}' already has {count} rows.\n"
        "  This table is append-only and has no natural uniqueness rule for safe upserts.\n"
        "  If this is intentional, set FORCE_MIGRATION=1 to insert anyway, or clear the target table first.\n"
        "  Aborting."
    )
    sys.exit(1)


def migrate_fileindex(engine):
    label = "fileindex"
    if not os.path.exists(SQLITE_FILEINDEX):
        print(f"[{label}] SQLite file not found: {SQLITE_FILEINDEX} – skipping.")
        return

    _prepare_target(engine, FileIndexEntry, label, allow_existing=True)

    src = sqlite3.connect(SQLITE_FILEINDEX)
    src.row_factory = sqlite3.Row
    rows = src.execute("SELECT * FROM files").fetchall()
    src.close()
    print(f"[{label}] {len(rows)} rows read from SQLite.")
    source_columns = set(rows[0].keys()) if rows else set()
    has_fingerprint = "fingerprint" in source_columns

    db_session = db.SessionFactory()
    converted = 0
    skipped = 0

    for i in range(0, len(rows), BATCH_SIZE):
        batch_raw = rows[i : i + BATCH_SIZE]
        batch = []
        path_fingerprint_batch = []
        batch_now = datetime.now(timezone.utc)
        for r in batch_raw:
            perf_date = _parse_sqlite_date(r["performance_date"])
            # Skip rows where the unique constraint would conflict when FORCE_MIGRATION is set
            batch.append(
                {
                    "relative_path":    r["relative_path"],
                    "basefolder":       r["basefolder"],
                    "filename":         r["filename"],
                    "filetype":         r["filetype"],
                    "category":         r["category"],
                    "titel":            r["titel"],
                    "name":             r["name"],
                    "performance_date": perf_date,
                    "site":             r["site"],
                    "transcript":       r["transcript"],
                    "hitcount":         r["hitcount"] or 0,
                }
            )
            if has_fingerprint and r["relative_path"] and r["fingerprint"]:
                path_fingerprint_batch.append(
                    {
                        "relative_path": r["relative_path"],
                        "fingerprint": r["fingerprint"],
                        "updated_at": batch_now,
                    }
                )

        stmt = pg_insert(FileIndexEntry).values(batch)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_rel_path_filename",
            set_={
                "basefolder":       stmt.excluded.basefolder,
                "filetype":         stmt.excluded.filetype,
                "category":         stmt.excluded.category,
                "titel":            stmt.excluded.titel,
                "name":             stmt.excluded.name,
                "performance_date": stmt.excluded.performance_date,
                "site":             stmt.excluded.site,
                "transcript":       stmt.excluded.transcript,
                "hitcount":         stmt.excluded.hitcount,
            },
        )
        db_session.execute(stmt)
        if path_fingerprint_batch:
            fp_stmt = pg_insert(FilePathFingerprint).values(path_fingerprint_batch)
            fp_stmt = fp_stmt.on_conflict_do_update(
                index_elements=[FilePathFingerprint.relative_path],
                set_={
                    "fingerprint": fp_stmt.excluded.fingerprint,
                    "updated_at": fp_stmt.excluded.updated_at,
                },
            )
            db_session.execute(fp_stmt)
        db_session.commit()
        converted += len(batch)
        print(f"[{label}]   {converted}/{len(rows)} rows migrated …")

    print(f"[{label}] Done. {converted} rows inserted/updated, {skipped} skipped.")


def migrate_accesslog(engine):
    label = "accesslog"
    if not os.path.exists(SQLITE_ACCESSLOG):
        print(f"[{label}] SQLite file not found: {SQLITE_ACCESSLOG} – skipping.")
        return

    source_count = _sqlite_row_count(SQLITE_ACCESSLOG, "file_access_log")
    action = _prepare_target(
        engine,
        FileAccessLog,
        label,
        source_count=source_count,
    )
    if action == "skip":
        return

    src = sqlite3.connect(SQLITE_ACCESSLOG)
    src.row_factory = sqlite3.Row
    rows = src.execute("SELECT * FROM file_access_log").fetchall()
    src.close()
    print(f"[{label}] {len(rows)} rows read from SQLite.")

    db_session = db.SessionFactory()
    converted = 0

    for i in range(0, len(rows), BATCH_SIZE):
        batch_raw = rows[i : i + BATCH_SIZE]
        source_columns = set(batch_raw[0].keys()) if batch_raw else set()
        has_fingerprint = "fingerprint" in source_columns
        batch = [
            {
                "timestamp":  _parse_sqlite_timestamp(r["timestamp"]),
                "fingerprint": r["fingerprint"] if has_fingerprint else None,
                "rel_path":   r["rel_path"],
                "category":   hf.extract_structure_from_string(r["rel_path"])[0] if r["rel_path"] else None,
                "filesize":   r["filesize"],
                "mime":       r["mime"],
                "city":       r["city"],
                "country":    r["country"],
                "user_agent": r["user_agent"],
                "device_id":  r["device_id"],
                "cached":     bool(r["cached"]) if r["cached"] is not None else None,
                "latitude":   r["latitude"],
                "longitude":  r["longitude"],
            }
            for r in batch_raw
        ]
        db_session.execute(FileAccessLog.__table__.insert(), batch)
        db_session.commit()
        converted += len(batch)
        print(f"[{label}]   {converted}/{len(rows)} rows migrated …")

    print(f"[{label}] Done. {converted} rows inserted.")


def main():
    print(f"Migration starting (APP_ENV={APP_ENV}).")
    print(f"  FileIndex SQLite : {SQLITE_FILEINDEX}")
    print(f"  AccessLog SQLite : {SQLITE_ACCESSLOG}")
    print(f"  PostgreSQL target: {os.environ.get('DATABASE_URL', '(not set)')}\n")

    # Ensure tables exist
    Base.metadata.create_all(db.engine)
    print("Schema verified / created.\n")

    migrate_fileindex(db.engine)
    print()
    migrate_accesslog(db.engine)
    print("\nMigration complete.")
    db.SessionFactory.remove()


if __name__ == "__main__":
    main()
