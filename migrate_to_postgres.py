"""
Migrate SQLite databases (search.db + access_log.db) to PostgreSQL.

run command:
docker compose run --rm flask-app python migrate_to_postgres.py

Development (APP_ENV=development):
  - Allowed to run multiple times: tables are TRUNCATED before each run.

Production (APP_ENV=production):
  - Aborts if target tables are already non-empty (safety guard).
  - Set FORCE_MIGRATION=1 to bypass this guard if you are sure.
"""

import os
import sqlite3
import sys
from datetime import datetime, timezone, date

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

import db
from models import Base, FileIndexEntry, FileAccessLog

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


def _check_or_truncate(engine, table_class, label: str):
    """In development: truncate. In production: abort if non-empty (unless FORCE_MIGRATION)."""
    with engine.connect() as conn:
        count = conn.execute(
            text(f"SELECT COUNT(*) FROM {table_class.__tablename__}")
        ).scalar()

    if APP_ENV == "development":
        with engine.connect() as conn:
            conn.execute(
                text(f"TRUNCATE TABLE {table_class.__tablename__} RESTART IDENTITY CASCADE")
            )
            conn.commit()
        print(f"[{label}] Truncated {table_class.__tablename__} (development mode).")
    else:
        if count > 0 and not FORCE_MIGRATION:
            print(
                f"[{label}] ERROR: Table '{table_class.__tablename__}' already has {count} rows.\n"
                "  Set FORCE_MIGRATION=1 to skip this check (data will NOT be cleared automatically).\n"
                "  Aborting."
            )
            sys.exit(1)
        elif FORCE_MIGRATION and count > 0:
            print(f"[{label}] WARNING: FORCE_MIGRATION=1 – inserting into non-empty table ({count} rows).")


def migrate_fileindex(engine):
    label = "fileindex"
    if not os.path.exists(SQLITE_FILEINDEX):
        print(f"[{label}] SQLite file not found: {SQLITE_FILEINDEX} – skipping.")
        return

    _check_or_truncate(engine, FileIndexEntry, label)

    src = sqlite3.connect(SQLITE_FILEINDEX)
    src.row_factory = sqlite3.Row
    rows = src.execute("SELECT * FROM files").fetchall()
    src.close()
    print(f"[{label}] {len(rows)} rows read from SQLite.")

    db_session = db.SessionFactory()
    converted = 0
    skipped = 0

    for i in range(0, len(rows), BATCH_SIZE):
        batch_raw = rows[i : i + BATCH_SIZE]
        batch = []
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
        db_session.commit()
        converted += len(batch)
        print(f"[{label}]   {converted}/{len(rows)} rows migrated …")

    print(f"[{label}] Done. {converted} rows inserted/updated, {skipped} skipped.")


def migrate_accesslog(engine):
    label = "accesslog"
    if not os.path.exists(SQLITE_ACCESSLOG):
        print(f"[{label}] SQLite file not found: {SQLITE_ACCESSLOG} – skipping.")
        return

    _check_or_truncate(engine, FileAccessLog, label)

    src = sqlite3.connect(SQLITE_ACCESSLOG)
    src.row_factory = sqlite3.Row
    rows = src.execute("SELECT * FROM file_access_log").fetchall()
    src.close()
    print(f"[{label}] {len(rows)} rows read from SQLite.")

    db_session = db.SessionFactory()
    converted = 0

    for i in range(0, len(rows), BATCH_SIZE):
        batch_raw = rows[i : i + BATCH_SIZE]
        batch = [
            {
                "timestamp":  _parse_sqlite_timestamp(r["timestamp"]),
                "rel_path":   r["rel_path"],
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
