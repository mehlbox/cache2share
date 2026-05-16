"""
check_file_access_log_category.py
=================================
Category-only backfill for file_access_log rows whose category is still empty.

It evaluates those rows against the current CATEGORY_KEYWORDS in app_config.json
and updates only the category column where a category can be derived now.

This script does not alter the table schema or touch any other columns.

Usage:
    DATABASE_URL=postgresql://user:pass@host:5432/db python check_file_access_log_category.py
"""

import argparse
import os
import sys
from collections import Counter

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

import helperfunctions as hf

DEFAULT_BATCH_SIZE = 1000
DEFAULT_CONFIG_PATH = "app_config.json"
DEFAULT_PROGRESS_EVERY = 50000


def run_update(
    engine,
    batch_size: int,
    progress_every: int,
    include_filled: bool,
) -> None:
    with engine.connect() as conn:
        where_clause = "TRUE" if include_filled else "(category IS NULL OR BTRIM(category) = '')"
        mode_label = "all rows" if include_filled else "empty category rows"

        total_target_rows = conn.execute(
            text(f"SELECT count(*) FROM file_access_log WHERE {where_clause}")
        ).scalar() or 0
        total_empty = conn.execute(
            text(
                "SELECT count(*) FROM file_access_log "
                "WHERE category IS NULL OR BTRIM(category) = ''"
            )
        ).scalar() or 0
        print(f"Mode: {mode_label}")
        print(f"Target rows before update: {total_target_rows}")
        print(f"Rows with empty category before update: {total_empty}")

        matched_count = 0
        unmatched_count = 0
        by_category = Counter()
        last_id = 0
        scanned = 0
        updated = 0
        changed_from_existing = 0
        next_progress_at = progress_every if progress_every > 0 else None

        while True:
            rows = conn.execute(
                text(
                    "SELECT id, rel_path, category "
                    "FROM file_access_log "
                    f"WHERE {where_clause} "
                    "AND id > :last_id "
                    "ORDER BY id "
                    "LIMIT :limit"
                ),
                {"last_id": last_id, "limit": batch_size},
            ).fetchall()

            if not rows:
                break

            batch = []
            for row in rows:
                derived_category = hf.extract_category_from_rel_path(row.rel_path)
                scanned += 1

                if derived_category:
                    matched_count += 1
                    existing_category = row.category.strip() if row.category else ""
                    if existing_category != derived_category:
                        updated += 1
                        if existing_category:
                            changed_from_existing += 1
                        by_category[derived_category] += 1
                        batch.append({"id": row.id, "category": derived_category})
                else:
                    unmatched_count += 1

            if batch:
                conn.execute(
                    text("UPDATE file_access_log SET category = :category WHERE id = :id"),
                    batch,
                )
                conn.commit()

            last_id = rows[-1].id
            if next_progress_at is not None and scanned >= next_progress_at:
                print(
                    f"Progress: scanned={scanned}, updated={updated}, "
                    f"still_unmatched={unmatched_count}, last_id={last_id}"
                )
                while next_progress_at is not None and scanned >= next_progress_at:
                    next_progress_at += progress_every

        remaining_empty = conn.execute(
            text(
                "SELECT count(*) FROM file_access_log "
                "WHERE category IS NULL OR BTRIM(category) = ''"
            )
        ).scalar() or 0

        print("")
        print("Update complete.")
        print(f"Rows scanned: {scanned}")
        print(f"Rows updated: {updated}")
        if include_filled:
            print(f"Rows changed from one category to another: {changed_from_existing}")
        print(f"Rows still empty after update: {remaining_empty}")
        print(f"Rows that matched current rules: {matched_count}")
        print(f"Rows still unmatched by current rules: {unmatched_count}")

        if by_category:
            print("Updated rows by category:")
            for category, count in sorted(by_category.items(), key=lambda item: (-item[1], item[0])):
                print(f"  {category}: {count}")
        else:
            print("Updated rows by category: none")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill empty file_access_log.category rows from current CATEGORY_KEYWORDS."
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to app_config.json")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Rows to scan per batch")
    parser.add_argument(
        "--progress-every",
        type=int,
        default=DEFAULT_PROGRESS_EVERY,
        help="Print one progress line every N scanned rows. Use 0 to disable progress output.",
    )
    parser.add_argument(
        "--include-filled",
        action="store_true",
        help="Scan all rows, not just rows where category is empty.",
    )
    args = parser.parse_args()

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("ERROR: DATABASE_URL environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    category_keywords = hf.reload_category_keywords(args.config)

    non_lowercase_keywords = hf.find_non_lowercase_category_keywords(category_keywords)
    if non_lowercase_keywords:
        print("WARNING: Some configured keywords are not lowercase.")
        print("These will not match with the current file-access categorization logic:")
        for category, keyword in non_lowercase_keywords:
            print(f"  {category}: {keyword}")
        print("")

    contradictions = hf.find_category_keyword_contradictions(category_keywords)
    if contradictions:
        print("WARNING: CATEGORY_KEYWORDS contains contradictory overlaps.")
        print("These matches are order-dependent because categorization uses substring matching.")
        for item in contradictions:
            if item["type"] == "duplicate":
                print(
                    f"  duplicate keyword '{item['keyword_a']}' in "
                    f"{item['category_a']} and {item['category_b']} "
                    f"(current order favors {item['winner']})"
                )
            else:
                print(
                    f"  overlapping keywords '{item['keyword_a']}' ({item['category_a']}) and "
                    f"'{item['keyword_b']}' ({item['category_b']}) "
                    f"(current order favors {item['winner']})"
                )
        print("")

    engine = create_engine(url, poolclass=NullPool)
    try:
        run_update(engine, args.batch_size, args.progress_every, args.include_filled)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
