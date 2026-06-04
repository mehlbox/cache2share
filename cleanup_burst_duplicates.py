#!/usr/bin/env python3
"""Remove burst-duplicate rows from file_access_log.

Before the cross-worker (tier-2) dedup existed, a single client burst could be
logged once *per Gunicorn worker* — the in-memory tier-1 dedup only covers one
process. This one-off cleanup collapses those slipped-through duplicates so the
historical dashboard numbers match the going-forward rule.

Definition of a duplicate (mirrors the live dedup):
  same device_id AND same identity (COALESCE(fingerprint, rel_path)),
  occurring within WINDOW seconds of the previous access of that pair.
Rows are clustered with a sliding/chaining window (gaps-and-islands); the
EARLIEST row of each cluster is kept and the rest are removed.

Safety:
  * Dry-run by default — prints what *would* be deleted and changes nothing.
    Pass --dry-run to make that intent explicit (same behaviour as the default).
  * --apply deletes the duplicates in a single transaction. The delete is
    PERMANENT — there is no backup; review the dry run first.
  * --apply and --dry-run are mutually exclusive.

Run inside the app container (it has DATABASE_URL and reaches Postgres):
    docker compose exec flask-app python3 cleanup_burst_duplicates.py            # dry run (default)
    docker compose exec flask-app python3 cleanup_burst_duplicates.py --dry-run  # dry run (explicit)
    docker compose exec flask-app python3 cleanup_burst_duplicates.py --apply    # delete
    docker compose exec flask-app python3 cleanup_burst_duplicates.py --window 30 --apply
"""
import argparse
import os
import sys

from sqlalchemy import create_engine, text

# The set of row ids that are burst-duplicates (everything but the earliest row
# of each <=WINDOW-second cluster, per device_id + file identity).
DUP_IDS_SQL = """
WITH ordered AS (
    SELECT id, device_id,
           COALESCE(fingerprint, rel_path) AS identity,
           timestamp,
           LAG(timestamp) OVER (
               PARTITION BY device_id, COALESCE(fingerprint, rel_path)
               ORDER BY timestamp, id
           ) AS prev_ts
    FROM file_access_log
    WHERE device_id IS NOT NULL
      AND COALESCE(fingerprint, rel_path) IS NOT NULL
),
marked AS (
    SELECT id, device_id, identity, timestamp,
           CASE
               WHEN prev_ts IS NULL
                    OR timestamp - prev_ts > make_interval(secs => :window)
               THEN 1 ELSE 0
           END AS new_island
    FROM ordered
),
islands AS (
    SELECT id, device_id, identity, timestamp,
           SUM(new_island) OVER (
               PARTITION BY device_id, identity
               ORDER BY timestamp, id
           ) AS island_no
    FROM marked
),
ranked AS (
    SELECT id,
           ROW_NUMBER() OVER (
               PARTITION BY device_id, identity, island_no
               ORDER BY timestamp, id
           ) AS rn
    FROM islands
)
SELECT id FROM ranked WHERE rn > 1
"""


def _engine():
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit(
            "DATABASE_URL is not set. Run this inside the app container, e.g.:\n"
            "  docker compose exec flask-app python3 cleanup_burst_duplicates.py"
        )
    return create_engine(url)


def dry_run(conn, window):
    total = conn.execute(text("SELECT count(*) FROM file_access_log")).scalar()
    dup_count = conn.execute(
        text(f"SELECT count(*) FROM ({DUP_IDS_SQL}) d"), {"window": window}
    ).scalar()

    print(f"window                 : {window}s")
    print(f"rows in file_access_log: {total}")
    print(f"burst duplicates       : {dup_count}")
    if total:
        print(f"would remain           : {total - dup_count} "
              f"({(total - dup_count) / total * 100:.2f}% of current)")

    if not dup_count:
        print("\nNothing to clean up.")
        return

    sample = conn.execute(
        text(f"""
            WITH dups AS ({DUP_IDS_SQL})
            SELECT COALESCE(f.fingerprint, f.rel_path) AS identity,
                   f.rel_path,
                   count(*) AS removable
            FROM file_access_log f
            JOIN dups ON dups.id = f.id
            GROUP BY identity, f.rel_path
            ORDER BY removable DESC
            LIMIT 10
        """),
        {"window": window},
    ).all()
    print("\nTop files by removable duplicate rows:")
    for r in sample:
        print(f"  {r.removable:>5}  {r.rel_path}")

    print("\nDry run only — no rows deleted. Re-run with --apply to delete "
          "(PERMANENT — there is no backup).")


def apply(conn, window):
    # Materialise the duplicate ids once so the delete operates on an identical,
    # race-free set even if the live app logs a new row mid-run.
    conn.execute(text("DROP TABLE IF EXISTS _burst_dup_ids"))
    conn.execute(
        text(f"CREATE TEMP TABLE _burst_dup_ids AS {DUP_IDS_SQL}"),
        {"window": window},
    )
    dup_count = conn.execute(text("SELECT count(*) FROM _burst_dup_ids")).scalar()
    if not dup_count:
        print("Nothing to clean up — no burst duplicates found.")
        return

    deleted = conn.execute(text(
        "DELETE FROM file_access_log WHERE id IN (SELECT id FROM _burst_dup_ids)"
    )).rowcount

    remaining = conn.execute(text("SELECT count(*) FROM file_access_log")).scalar()
    print(f"window        : {window}s")
    print(f"deleted       : {deleted} burst-duplicate row(s)")
    print(f"remaining rows: {remaining}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                      help="actually delete the burst duplicates (PERMANENT)")
    mode.add_argument("--dry-run", action="store_true",
                      help="report only, change nothing (this is also the default)")
    ap.add_argument("--window", type=int, default=30,
                    help="burst window in seconds (default: 30, matches the live dedup)")
    args = ap.parse_args()

    if args.window <= 0:
        sys.exit("--window must be a positive number of seconds.")

    engine = _engine()
    with engine.begin() as conn:  # single transaction; rolls back on error
        if args.apply:
            apply(conn, args.window)
        else:
            dry_run(conn, args.window)


if __name__ == "__main__":
    main()
