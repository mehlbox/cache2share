"""
This file needs to be run periodically (e.g. via cron) to update the file index in the database.
To manually trigger an update, run `docker compose exec flask-app python update_fileindex.py` from the project root.
"""
import os
import json
from datetime import date
from time import monotonic
from typing import Optional

from sqlalchemy import bindparam, select, func, update as sa_update

import db
import helperfunctions as hf
from models import Base, FileIndexEntry, FileAccessLog

FOLDER_CONFIG = 'folder_secret_config.json'
TRANSCRIPT_DIRNAME = "Transkription"
TRANSCRIPT_EXT = ".md"
IGNORED_DIRS = {TRANSCRIPT_DIRNAME, "@eaDir", ".app", "#recycle"}

LOG_STRUCTURE_DEPTH = int(os.getenv("INDEX_LOG_STRUCTURE_DEPTH", "0") or 0)
PROGRESS_EVERY_SECS = float(os.getenv("INDEX_PROGRESS_SECS", "30"))
PROGRESS_EVERY_FILES = int(os.getenv("INDEX_PROGRESS_FILES", "5000"))
MAX_ERROR_LOGS = int(os.getenv("INDEX_MAX_ERROR_LOGS", "5"))


def log(message: str):
    print(message, flush=True)


def log_permission_error(path: str, stats: dict):
    stats["perm_errors"] += 1
    if stats["perm_errors"] <= MAX_ERROR_LOGS:
        log(f"Permission denied: {path}")
    elif stats["perm_errors"] == MAX_ERROR_LOGS + 1:
        log("Further permission errors suppressed.")


def skip_dir(name: str) -> bool:
    return name.startswith('.') or name in IGNORED_DIRS


def format_duration(seconds: float) -> str:
    total_secs = int(seconds)
    minutes, secs = divmod(total_secs, 60)
    return f"{minutes}m {secs:02d}s"


def init_db():
    """Create all tables if they do not exist yet."""
    Base.metadata.create_all(db.engine)
    log("Database schema initialized.")


def scan_dir(directory: str, stats: dict):
    """Iteratively scan directories using os.scandir for improved performance."""
    stack = [directory]
    while stack:
        current = stack.pop()
        stats["dirs"] += 1
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if skip_dir(entry.name):
                                stats["skipped_dirs"] += 1
                                continue
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            yield entry
                    except PermissionError:
                        log_permission_error(entry.path, stats)
                    except OSError:
                        log_permission_error(entry.path, stats)
        except PermissionError:
            log_permission_error(current, stats)
        except OSError:
            log_permission_error(current, stats)


def get_hit_count_map(db_session) -> dict[str, int]:
    """Return hit counts keyed by relative path."""
    rel_path_stmt = (
        select(FileAccessLog.rel_path, func.count().label("hit_count"))
        .where(
            FileAccessLog.rel_path.isnot(None),
        )
        .group_by(FileAccessLog.rel_path)
    )
    return {
        row.rel_path: row.hit_count
        for row in db_session.execute(rel_path_stmt).all()
        if row.rel_path
    }


def build_transcript_index(transcript_dir: str, stats: dict):
    try:
        with os.scandir(transcript_dir) as it:
            index = {}
            for entry in it:
                if not entry.is_file(follow_symlinks=False):
                    continue
                name = entry.name
                if not name.endswith(TRANSCRIPT_EXT):
                    continue
                index[name[: -len(TRANSCRIPT_EXT)]] = entry.path
            return index
    except FileNotFoundError:
        return None


def read_text_file(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except UnicodeDecodeError:
        try:
            with open(path, "r", encoding="cp1252") as handle:
                return handle.read()
        except Exception:
            return None
    except Exception:
        return None


def log_structure(root_path, max_depth=None, show_files=False):
    depth_label = "all" if max_depth is None else f"<= {max_depth}"
    log(f"Folder structure (depth {depth_label}) for '{root_path}':")

    def _walk(path, depth):
        if max_depth is not None and depth > max_depth:
            return
        try:
            with os.scandir(path) as it:
                entries = sorted(
                    it, key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower())
                )
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if skip_dir(entry.name):
                            continue
                        indent = "  " * (depth - 1)
                        log(f"{indent}- {entry.name}/")
                        _walk(entry.path, depth + 1)
                    elif show_files:
                        indent = "  " * (depth - 1)
                        log(f"{indent}- {entry.name}")
        except PermissionError:
            indent = "  " * (depth - 1)
            log(f"{indent}- [permission denied]")

    _walk(root_path, depth=1)


def updatefileindex():
    total_start = monotonic()
    db_session = db.SessionFactory()
    totals = {"folders": 0, "scanned": 0, "deleted": 0}
    hitcount_by_relpath = get_hit_count_map(db_session)

    with open(FOLDER_CONFIG, "r", encoding="utf-8") as f:
        config_data = json.load(f)

    for config in config_data:
        for folder in config.get("folders", []):
            totals["folders"] += 1
            foldername = folder.get("foldername")
            log(f"Processing folder: {foldername}")
            raw_folderpath = folder.get("folderpath")
            norm_folderpath = os.path.normpath(raw_folderpath)

            if not os.path.isdir(norm_folderpath):
                log(f"WARNING: Folder path does not exist or is not a directory: '{norm_folderpath}' — skipping '{foldername}'")
                continue

            try:
                top_level_entries = list(os.scandir(norm_folderpath))
            except PermissionError:
                log(f"WARNING: Permission denied reading '{norm_folderpath}' — skipping '{foldername}'")
                continue
            except OSError:
                log(f"WARNING: Error reading '{norm_folderpath}' — skipping '{foldername}'")
                continue

            if not top_level_entries:
                log(f"WARNING: Folder appears empty (possibly not mounted): '{norm_folderpath}' — skipping '{foldername}'")
                continue

            if LOG_STRUCTURE_DEPTH > 0:
                log_structure(norm_folderpath, max_depth=LOG_STRUCTURE_DEPTH, show_files=False)

            base_prefix = norm_folderpath + os.sep
            base_len = len(base_prefix)
            scanned_files = []
            scan_stats = {"dirs": 0, "skipped_dirs": 0, "perm_errors": 0}
            transcript_cache = {}
            transcripts_read = 0
            transcript_errors = 0

            site = None
            if foldername == "Gottesdienste Speyer":
                site = "Speyer"
            elif foldername == "Gottesdienste Schwegenheim":
                site = "Schwegenheim"

            start_time = monotonic()
            last_log_time = start_time
            next_log_count = PROGRESS_EVERY_FILES
            scanned_count = 0
            last_log_count = 0

            extract_structure = hf.extract_structure_from_string
            extract_date = hf.extract_date_from_string

            for entry in scan_dir(norm_folderpath, scan_stats):
                transcript = None
                scanned_count += 1
                entry_path = entry.path

                if entry_path.startswith(base_prefix):
                    rel_part = entry_path[base_len:]
                else:
                    rel_part = os.path.relpath(entry_path, norm_folderpath)

                rel_part = rel_part.replace(os.sep, "/")
                relative_path = f"{foldername}/{rel_part}"
                name_root, name_ext = os.path.splitext(entry.name)
                filetype = name_ext.lower()
                hit_count = hitcount_by_relpath.get(relative_path, 0)

                parent_dir = os.path.dirname(entry_path)
                transcript_index = transcript_cache.get(parent_dir)
                if transcript_index is None and parent_dir not in transcript_cache:
                    transcript_dir = os.path.join(parent_dir, TRANSCRIPT_DIRNAME)
                    transcript_index = build_transcript_index(transcript_dir, scan_stats)
                    transcript_cache[parent_dir] = transcript_index
                if transcript_index:
                    transcript_path = transcript_index.get(name_root)
                    if transcript_path:
                        try:
                            with open(transcript_path, "r", encoding="utf-8") as tf:
                                transcript = tf.read()
                            transcripts_read += 1
                        except Exception:
                            transcript_errors += 1

                if transcript is None and filetype == ".sng":
                    sng_text = read_text_file(entry_path)
                    if sng_text is not None:
                        transcript = sng_text
                        transcripts_read += 1
                    else:
                        transcript_errors += 1

                category, titel, name = extract_structure(entry.name)
                date_str = extract_date(relative_path)
                performance_date = date.fromisoformat(date_str) if date_str else None

                scanned_files.append(
                    {
                        "relative_path":    relative_path,
                        "basefolder":       foldername,
                        "filename":         entry.name,
                        "filetype":         filetype,
                        "category":         category,
                        "titel":            titel,
                        "name":             name,
                        "performance_date": performance_date,
                        "site":             site,
                        "transcript":       transcript,
                        "hitcount":         hit_count,
                    }
                )

                now = monotonic()
                if scanned_count >= next_log_count or (now - last_log_time) >= PROGRESS_EVERY_SECS:
                    elapsed = max(now - start_time, 0.0001)
                    window_elapsed = max(now - last_log_time, 0.0001)
                    window_count = scanned_count - last_log_count
                    window_rate = window_count / window_elapsed
                    log(
                        f"  progress: {scanned_count} files, {scan_stats['dirs']} dirs,"
                        f" {window_rate:.1f} files/s"
                    )
                    last_log_time = now
                    last_log_count = scanned_count
                    next_log_count = scanned_count + PROGRESS_EVERY_FILES

            dir_count = scan_stats["dirs"]
            file_count = scanned_count
            elapsed = max(monotonic() - start_time, 0.0001)
            avg_rate = file_count / elapsed
            log(
                f"Scan summary for '{foldername}': {dir_count} dirs,"
                f" {file_count} files, {avg_rate:.1f} files/s avg"
            )
            if scan_stats["skipped_dirs"]:
                log(f"  skipped dirs: {scan_stats['skipped_dirs']}")
            if scan_stats["perm_errors"]:
                log(f"  permission errors: {scan_stats['perm_errors']}")
            if transcripts_read or transcript_errors:
                log(f"  transcripts: {transcripts_read} read, {transcript_errors} errors")
            log("updating database...")
            scan_duration = format_duration(elapsed)

            # Safety guard: if no files were scanned, refuse to delete any DB entries.
            # This prevents wiping the index when a folder is unmounted or inaccessible.
            if scanned_count == 0:
                log(f"WARNING: No files found in '{foldername}' — skipping deletion to protect existing index entries.")
                db_session.commit()
                continue

            # Safety guard: if the scan hit any filesystem read/stat errors, assume
            # the folder may have been only partially visible (e.g. offline NFS path)
            # and refuse to delete rows from the existing index.
            if scan_stats["perm_errors"]:
                log(
                    f"WARNING: Scan errors in '{foldername}' — skipping deletion to protect existing index entries."
                )
                ids_to_delete = []
            else:
                ids_to_delete = None

            # Remove DB entries for files under this basefolder that no longer exist on disk.
            pattern = foldername + "/%"
            existing_rows = db_session.execute(
                select(FileIndexEntry.id, FileIndexEntry.relative_path)
                .where(FileIndexEntry.relative_path.like(pattern))
            ).all()

            existing_by_relpath = {
                row.relative_path: row.id
                for row in existing_rows
                if row.relative_path
            }
            rows_to_update = []
            rows_to_insert = []
            claimed_ids = set()
            for file_data in scanned_files:
                target_id = existing_by_relpath.get(file_data["relative_path"])
                if target_id is not None and target_id not in claimed_ids:
                    rows_to_update.append({"pk_id": target_id, **file_data})
                    claimed_ids.add(target_id)
                else:
                    rows_to_insert.append(file_data)

            if ids_to_delete is None:
                ids_to_delete = [
                    row.id
                    for row in existing_rows
                    if row.id not in claimed_ids
                ]

            deleted_count = len(ids_to_delete)
            totals["deleted"] += deleted_count
            if ids_to_delete:
                db_session.execute(
                    FileIndexEntry.__table__.delete().where(
                        FileIndexEntry.id.in_(ids_to_delete)
                    )
                )

            if rows_to_update:
                stmt = sa_update(FileIndexEntry.__table__).where(
                    FileIndexEntry.__table__.c.id == bindparam("pk_id")
                ).values(
                    relative_path=bindparam("relative_path"),
                    basefolder=bindparam("basefolder"),
                    filename=bindparam("filename"),
                    filetype=bindparam("filetype"),
                    category=bindparam("category"),
                    titel=bindparam("titel"),
                    name=bindparam("name"),
                    performance_date=bindparam("performance_date"),
                    site=bindparam("site"),
                    transcript=bindparam("transcript"),
                    hitcount=bindparam("hitcount"),
                )
                db_session.execute(stmt, rows_to_update)

            if rows_to_insert:
                db_session.execute(FileIndexEntry.__table__.insert(), rows_to_insert)

            db_session.commit()
            totals["scanned"] += scanned_count
            log(f"Indexed {scanned_count} files (deleted {deleted_count}) in '{foldername}'")
            log(f"Scan duration for '{foldername}': {scan_duration}")

    total_elapsed = max(monotonic() - total_start, 0.0001)
    log(
        f"Index update finished: folders={totals['folders']},"
        f" files indexed={totals['scanned']}, removed={totals['deleted']}"
    )
    log(f"Total index duration: {format_duration(total_elapsed)}")
    db.SessionFactory.remove()
    return "File index updated successfully"


if __name__ == "__main__":
    init_db()
    updatefileindex()
    print("Done.")
