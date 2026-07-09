"""
cache_analyzer.py (READ-ONLY)

Collects statistics about DiskCache-backed caches (audio, image, video, other)
by inspecting their SQLite DBs in STRICT READ-ONLY mode (no writes, no cache
opens). Used by the admin statistics page.

Per cache it reports:
  - Directory usage and file count (filesystem)
  - Entry count and total payload (sum of size column)
  - Size stats: avg, min, max
  - Oldest / newest access time, plus the 10 oldest and 10 newest entries
  - Expired entry count (if expire_time is present)
"""

import os
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

# Column heuristics (actual names in your DB appear to include: access_time, expire_time, size, key)
EXPIRE_COLS = ["expire_time"]  # best-effort
SIZE_CANDIDATES = ["size", "bytes", "value_size", "data_size"]
KEY_CANDIDATES = ["key", "path", "name", "url", "k"]


def human_bytes(n: Optional[int]) -> str:
    if n is None:
        return "N/A"
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB", "PB", "EB"):
        if n < step:
            return f"{n:.2f} {unit}"
        n /= step
    return f"{n:.2f} ZB"


def dir_usage_and_files(path: str) -> tuple:
    """Return (total_bytes, file_count) for a directory tree in a single walk."""
    total = 0
    count = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            try:
                total += os.path.getsize(fp)
                count += 1
            except OSError:
                pass
    return total, count


def open_ro(db_path: str) -> Optional[sqlite3.Connection]:
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def list_tables(cur: sqlite3.Cursor) -> List[str]:
    cur.execute("""
        SELECT name FROM sqlite_master
        WHERE type='table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
    """)
    return [r[0] for r in cur.fetchall()]


def table_info(cur: sqlite3.Cursor, name: str) -> Dict[str, Dict[str, Any]]:
    cur.execute(f"PRAGMA table_info({name})")
    info = {}
    for cid, cname, ctype, *_ in cur.fetchall():
        info[cname] = {"cid": cid, "ctype": ctype}
    return info


def pick_first_present(cols: List[str], options: List[str]) -> Optional[str]:
    lower = {c.lower(): c for c in cols}
    for opt in options:
        if opt in lower:
            return lower[opt]
    return None


def fmt_epoch(v: Optional[float]) -> str:
    if v is None:
        return "N/A"
    try:
        fv = float(v)
        if fv <= 0 or fv > 1e11:
            return str(v)
        return datetime.utcfromtimestamp(fv).isoformat() + "Z"
    except Exception:
        return str(v)


def key_preview(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (bytes, bytearray)):
        try:
            s = v.decode("utf-8", errors="strict")
            return s[:120] + ("…" if len(s) > 120 else "")
        except Exception:
            hx = v.hex()
            return "0x" + (hx[:120] + ("…" if len(hx) > 120 else ""))
    s = str(v)
    return s[:120] + ("…" if len(s) > 120 else "")


# ---------------------------------------------------------------------------
# Web-friendly data collection (returns dicts, no printing)
# ---------------------------------------------------------------------------

def collect_cache_stats(label: str, directory: str, size_limit_bytes: int) -> Dict[str, Any]:
    """Return a stats dict for a single DiskCache directory. Read-only."""
    result: Dict[str, Any] = {
        "label": label,
        "directory": directory,
        "size_limit_bytes": size_limit_bytes,
        "size_limit_human": human_bytes(size_limit_bytes),
        "dir_exists": False,
        "disk_usage_bytes": None,
        "disk_usage_human": "N/A",
        "usage_pct": 0.0,
        "file_count": None,
        "entry_count": None,
        "payload_bytes": None,
        "payload_human": "N/A",
        "avg_bytes": None,
        "avg_human": "N/A",
        "min_bytes": None,
        "min_human": "N/A",
        "max_bytes": None,
        "max_human": "N/A",
        "oldest_access": None,
        "newest_access": None,
        "expired_count": None,
        "oldest_entries": [],   # list of {time, key, size_human}
        "newest_entries": [],   # list of {time, key, size_human}
        "entries_error": None,
        "error": None,
    }

    if not os.path.isdir(directory):
        result["error"] = "Verzeichnis nicht gefunden"
        return result

    result["dir_exists"] = True

    # Disk usage (filesystem walk)
    try:
        usage, file_count = dir_usage_and_files(directory)
        result["disk_usage_bytes"] = usage
        result["disk_usage_human"] = human_bytes(usage)
        result["file_count"] = file_count
        if size_limit_bytes > 0:
            result["usage_pct"] = round(min(usage / size_limit_bytes * 100, 100), 1)
    except Exception as exc:
        result["error"] = f"Disk-Nutzung Fehler: {exc}"

    db_path = os.path.join(directory, "cache.db")
    conn = open_ro(db_path)
    if not conn:
        result["error"] = (result.get("error") or "") + " | DB nicht lesbar"
        return result

    now_epoch = int(time.time())
    try:
        cur = conn.cursor()
        tables = list_tables(cur)
        probe = next((n for n in tables if n.lower() == "cache"), None) or (tables[0] if tables else None)
        if not probe:
            result["error"] = "Keine Tabellen in DB"
            return result

        cols_info = table_info(cur, probe)
        colnames = list(cols_info.keys())
        lower = [c.lower() for c in colnames]

        time_col = next((c for c in colnames if c.lower() == "access_time"), None)
        size_col_l = pick_first_present(lower, [c.lower() for c in SIZE_CANDIDATES])
        size_col = next((c for c in colnames if c.lower() == size_col_l), None) if size_col_l else None
        key_col_l = pick_first_present(lower, [c.lower() for c in KEY_CANDIDATES])
        key_col = next((c for c in colnames if c.lower() == key_col_l), None) if key_col_l else None
        expire_col_l = pick_first_present(lower, [c.lower() for c in EXPIRE_COLS])
        expire_col = next((c for c in colnames if c.lower() == expire_col_l), None) if expire_col_l else None

        # Entry count
        cur.execute(f"SELECT COUNT(*) FROM {probe}")
        result["entry_count"] = cur.fetchone()[0]

        # Size stats
        if size_col:
            cur.execute(f"""
                SELECT SUM({size_col}), AVG({size_col}), MIN({size_col}), MAX({size_col})
                FROM {probe}
                WHERE {size_col} IS NOT NULL
            """)
            row = cur.fetchone()
            total_b, avg_b, min_b, max_b = row
            result["payload_bytes"] = int(total_b or 0)
            result["payload_human"] = human_bytes(result["payload_bytes"])
            result["avg_bytes"] = int(avg_b or 0) if avg_b is not None else None
            result["avg_human"] = human_bytes(result["avg_bytes"]) if result["avg_bytes"] is not None else "N/A"
            result["min_bytes"] = int(min_b or 0) if min_b is not None else None
            result["min_human"] = human_bytes(result["min_bytes"]) if result["min_bytes"] is not None else "N/A"
            result["max_bytes"] = int(max_b or 0) if max_b is not None else None
            result["max_human"] = human_bytes(result["max_bytes"]) if result["max_bytes"] is not None else "N/A"

        # Oldest / newest access time
        if time_col:
            cur.execute(f"SELECT MIN({time_col}), MAX({time_col}) FROM {probe} WHERE {time_col} IS NOT NULL")
            row = cur.fetchone()
            if row and row[0]:
                result["oldest_access"] = fmt_epoch(row[0])
            if row and row[1]:
                result["newest_access"] = fmt_epoch(row[1])

        # Expired count
        if expire_col:
            cur.execute(f"SELECT COUNT(*) FROM {probe} WHERE {expire_col} IS NOT NULL AND {expire_col} < ?", (now_epoch,))
            result["expired_count"] = cur.fetchone()[0]

        # 10 oldest / 10 newest entries by access_time
        if time_col:
            def _fetch_entries(order: str) -> List[Dict[str, Any]]:
                # Use a dedicated cursor so previous query state doesn't interfere
                c = conn.cursor()
                sel_cols = [time_col]
                if key_col:
                    sel_cols.append(key_col)
                if size_col:
                    sel_cols.append(size_col)
                col_list = ", ".join(sel_cols)
                c.execute(f"""
                    SELECT {col_list} FROM {probe}
                    WHERE {time_col} IS NOT NULL
                    ORDER BY {time_col} {order}
                    LIMIT 10
                """)
                entries = []
                for r in c.fetchall():
                    idx = 0
                    t_s = fmt_epoch(r[idx]); idx += 1
                    k_s = key_preview(r[idx]) if key_col else "–"
                    if key_col:
                        idx += 1
                    sz_s = human_bytes(int(r[idx])) if (size_col and r[idx] is not None) else "–"
                    entries.append({"time": t_s, "key": k_s, "size_human": sz_s})
                return entries

            try:
                result["oldest_entries"] = _fetch_entries("ASC")
                result["newest_entries"] = _fetch_entries("DESC")
            except Exception as exc:
                result["oldest_entries"] = []
                result["newest_entries"] = []
                result["entries_error"] = str(exc)

    except Exception as exc:
        result["error"] = str(exc)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return result


def collect_all_cache_stats(cache_configs: List[Tuple[str, str, int]]) -> List[Dict[str, Any]]:
    """Collect stats for all caches. cache_configs: list of (label, directory, size_limit_bytes)."""
    return [collect_cache_stats(label, directory, limit) for label, directory, limit in cache_configs]
