"""
migrate_searchlog.py
====================
Migrates the search_log table to the simplified schema:
Use:
docker compose exec flask-app sh -c 'cd /app && python migrate_searchlog.py'

  - Adds column:  daterange TEXT  (German-formatted date range string)
  - Populates daterange from existing datefrom + dateto values
  - Drops columns: status, error, user_agent, datefrom, dateto

Run once against the live database before (or just after) deploying the
updated application code.

Usage:
    DATABASE_URL=postgresql://user:pass@host:5432/db python migrate_searchlog.py
"""

import os
import sys
from datetime import date

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool


def _fmt_daterange(datefrom: str | None, dateto: str | None) -> str:
    def fmt(iso):
        if not iso or not iso.strip():
            return None
        try:
            return date.fromisoformat(iso.strip()).strftime("%d.%m.%Y")
        except ValueError:
            return iso.strip()

    f = fmt(datefrom)
    t = fmt(dateto)
    if f and t:
        return f"{f} – {t}"
    if f:
        return f"ab {f}"
    if t:
        return f"bis {t}"
    return ""


def run_migration(engine):
    with engine.connect() as conn:
        # ------------------------------------------------------------------ #
        # 1. Check which columns currently exist
        # ------------------------------------------------------------------ #
        existing = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'search_log'"
                )
            )
        }
        print(f"Existing columns: {sorted(existing)}")

        # ------------------------------------------------------------------ #
        # 2. Add daterange column (idempotent)
        # ------------------------------------------------------------------ #
        if "daterange" not in existing:
            print("Adding column: daterange")
            conn.execute(text("ALTER TABLE search_log ADD COLUMN daterange TEXT"))
            conn.commit()
        else:
            print("Column daterange already exists – skipping ADD")

        # ------------------------------------------------------------------ #
        # 3. Populate daterange from datefrom + dateto where still NULL
        # ------------------------------------------------------------------ #
        if "datefrom" in existing or "dateto" in existing:
            select_cols = []
            if "datefrom" in existing:
                select_cols.append("datefrom")
            if "dateto" in existing:
                select_cols.append("dateto")

            rows = conn.execute(
                text(
                    f"SELECT id, {', '.join(select_cols)} "
                    "FROM search_log WHERE daterange IS NULL"
                )
            ).fetchall()

            updated = 0
            for row in rows:
                row_id = row[0]
                df = row[1] if "datefrom" in select_cols else None
                dt = row[2] if len(select_cols) == 2 else (row[1] if "dateto" in select_cols else None)
                value = _fmt_daterange(df, dt)
                if value:
                    conn.execute(
                        text("UPDATE search_log SET daterange = :v WHERE id = :id"),
                        {"v": value, "id": row_id},
                    )
                    updated += 1
            conn.commit()
            print(f"Populated daterange for {updated} rows")
        else:
            print("Columns datefrom/dateto not found – skipping daterange population")

        # ------------------------------------------------------------------ #
        # 4. Drop obsolete columns
        # ------------------------------------------------------------------ #
        to_drop = [c for c in ("status", "error", "user_agent", "datefrom", "dateto") if c in existing]
        if to_drop:
            drop_sql = "ALTER TABLE search_log " + ", ".join(f"DROP COLUMN IF EXISTS {c}" for c in to_drop)
            print(f"Dropping columns: {to_drop}")
            conn.execute(text(drop_sql))
            conn.commit()
        else:
            print("No obsolete columns to drop")

        print("Migration complete.")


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
