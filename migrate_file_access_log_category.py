"""
migrate_file_access_log_category.py
===================================
Adds file_access_log.category and backfills it for existing rows.

Run once against the live database after deploying the model/schema change.

Usage:
    DATABASE_URL=postgresql://user:pass@host:5432/db python migrate_file_access_log_category.py
"""

import os
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

import helperfunctions as hf

BATCH_SIZE = 1000


def _derive_category(rel_path: str | None) -> str | None:
    if not rel_path:
        return None
    return hf.extract_structure_from_string(rel_path)[0]


def run_migration(engine):
    with engine.connect() as conn:
        existing = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'file_access_log'"
                )
            )
        }
        print(f"Existing columns: {sorted(existing)}")

        if "category" not in existing:
            print("Adding column: category")
            conn.execute(text("ALTER TABLE file_access_log ADD COLUMN category TEXT"))
            conn.commit()
        else:
            print("Column category already exists - skipping ADD")

        total_null = conn.execute(
            text("SELECT count(*) FROM file_access_log WHERE category IS NULL")
        ).scalar() or 0
        print(f"Rows with NULL category before backfill: {total_null}")

        updated = 0
        left_null = 0
        last_id = 0

        while True:
            rows = conn.execute(
                text(
                    "SELECT id, rel_path "
                    "FROM file_access_log "
                    "WHERE category IS NULL AND id > :last_id "
                    "ORDER BY id "
                    "LIMIT :limit"
                ),
                {"last_id": last_id, "limit": BATCH_SIZE},
            ).fetchall()

            if not rows:
                break

            batch = []
            for row in rows:
                category = _derive_category(row.rel_path)
                if category is None:
                    left_null += 1
                    continue
                batch.append({"id": row.id, "category": category})

            if batch:
                conn.execute(
                    text("UPDATE file_access_log SET category = :category WHERE id = :id"),
                    batch,
                )
                conn.commit()
                updated += len(batch)

            last_id = rows[-1].id
            print(
                f"Processed up to id {last_id}: updated={updated}, "
                f"still unresolved in processed rows={left_null}"
            )

        remaining_null = conn.execute(
            text("SELECT count(*) FROM file_access_log WHERE category IS NULL")
        ).scalar() or 0
        print(f"Backfill complete. Updated {updated} rows.")
        print(f"Rows still NULL after backfill: {remaining_null}")


def main():
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("ERROR: DATABASE_URL environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    engine = create_engine(url, poolclass=NullPool)
    try:
        run_migration(engine)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
