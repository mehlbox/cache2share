import gzip
import ipaddress
import os
import queue
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from collections import OrderedDict
from pathlib import Path
from typing import Optional, List, Tuple
from urllib.request import Request, urlopen

import diskcache
import pandas as pd
from flask import jsonify, render_template, request, session
from sqlalchemy import select, func, and_, or_, not_, distinct, update as sa_update, cast, Float, case

import db
import helperfunctions as hf
from models import FileAccessLog, FileIndexEntry, FilePathFingerprint

from . import auth



app_config = auth.return_app_config()

try:
    ACCESS_BURST_DEDUP_SECONDS = int(app_config.get("access_burst_dedup_seconds", 30))
except (TypeError, ValueError):
    ACCESS_BURST_DEDUP_SECONDS = 30
_ACCESS_BURST_CACHE_MAX = 8192
_access_burst_lock = threading.Lock()
_access_burst_cache = OrderedDict()

# ---------------------------------------------------------------------------
# Tier-2 cross-worker dedup
#
# Tier 1 (above) is an in-memory OrderedDict, so it only dedups within a single
# Gunicorn worker. With multiple workers a client's burst spreads across
# processes and the same (device, file) gets logged once per worker. Tier 2
# closes that gap with a *shared* store: a FanoutCache (sharded SQLite on local
# disk) that all workers' drainers consult before the Postgres insert. It lives
# off the hot path (drainer only) so the request thread stays untouched.
#
# Write-heavy by nature (one add() per logged access), hence FanoutCache to
# spread the SQLite writer lock across shards rather than a single Cache.
# Best-effort: any cache error fails OPEN (log the access rather than drop it).
# ---------------------------------------------------------------------------
_CROSS_WORKER_DEDUP_SECONDS = ACCESS_BURST_DEDUP_SECONDS
_dedup_cache = diskcache.FanoutCache(
    str(Path(__file__).resolve().parent.parent / "filecache_dedup"),
    shards=8,
    timeout=0.05,
    size_limit=64 * 1024 ** 2,
)
_cross_worker_deduped = 0

# Geo databases (both MaxMind-DB format, read unchanged by the geoip2 reader):
#
#   Primary  — DB-IP City Lite (free, monthly, finer IPv6 coverage than the
#              free GeoLite2-City). Served gzip-compressed; the URL carries the
#              release month.
#   Fallback — GeoLite2-City from a public mirror (a *different vendor*, no
#              account or token needed). Queried only for the IPs DB-IP leaves
#              as "Unknown", giving those gaps a second chance before the
#              location is discarded.
GEO_DB_PATH = Path(
    os.environ.get("GEO_CITY_DB_PATH")
    or os.environ.get("GEOLITE2_CITY_DB_PATH")
    or "dbip-city-lite.mmdb"
)
# Explicit override; when empty the current-month DB-IP URL is built at
# download time (with a fallback to the previous month before it is published).
GEO_DB_URL = (
    os.environ.get("GEO_CITY_DB_URL")
    or os.environ.get("GEOLITE2_CITY_MMDB_URL")
    or ""
).strip()
DBIP_URL_TEMPLATE = "https://download.db-ip.com/free/dbip-city-lite-{ym}.mmdb.gz"

# Fallback vendor: GeoLite2-City via a public mirror that needs no MaxMind
# account or license token. Path/URL overridable via env.
GEO_FALLBACK_DB_PATH = Path(
    os.environ.get("GEO_FALLBACK_CITY_DB_PATH") or "GeoLite2-City.mmdb"
)
GEO_FALLBACK_DB_URL = (
    os.environ.get("GEO_FALLBACK_CITY_DB_URL")
    or "https://raw.githubusercontent.com/P3TERX/GeoLite.mmdb/download/GeoLite2-City.mmdb"
).strip()

# Optional name corrections for the geo database. DB-IP returns anglicized place
# names for some locations (e.g. "Spires" for Speyer); this JSON map rewrites
# them to the preferred local name. Edit geo_translations.json to add entries.
GEO_TRANSLATIONS_PATH = Path(
    os.environ.get("GEO_TRANSLATIONS_PATH")
    or Path(__file__).resolve().parent.parent / "geo_translations.json"
)


def _load_geo_translations() -> dict:
    try:
        import json
        with open(GEO_TRANSLATIONS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"Failed to load geo translations from {GEO_TRANSLATIONS_PATH}: {exc}")
        return {}


_geo_translations = _load_geo_translations()


def translate_geo_name(name):
    if not name:
        return name
    return _geo_translations.get(name, name)


def _dbip_candidate_urls():
    if GEO_DB_URL:
        return [GEO_DB_URL]
    now = datetime.now(timezone.utc)
    urls = []
    for back in (0, 1):
        year, month = now.year, now.month - back
        if month <= 0:
            month += 12
            year -= 1
        urls.append(DBIP_URL_TEMPLATE.format(ym=f"{year:04d}-{month:02d}"))
    return urls


def _download_geo_db(url, tmp_path) -> None:
    req = Request(url, headers={"User-Agent": "webshare-app/1.0"})
    with urlopen(req, timeout=120) as response:
        source = gzip.GzipFile(fileobj=response) if url.endswith(".gz") else response
        with open(tmp_path, "wb") as out:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
    if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        raise RuntimeError("Downloaded empty geo database")


class _GeoSource:
    """One MaxMind-DB geo database: lazy download + thread-safe geoip2 reader.

    Both the primary (DB-IP) and the fallback (GeoLite2) database share this
    logic; they differ only in file path and download URL(s).
    """

    def __init__(self, name, db_path, candidate_urls):
        self.name = name
        self.db_path = db_path
        self._candidate_urls = candidate_urls  # callable -> list[str]
        self._reader = None
        self._lock = threading.Lock()
        self._unavailable = False

    def _ensure_db(self) -> bool:
        if self.db_path.is_file() and self.db_path.stat().st_size > 0:
            return True
        if self.db_path.exists() and self.db_path.is_dir():
            print(f"{self.name} geo database path is a directory, skipping download: {self.db_path}")
            return False

        tmp_path = self.db_path.with_name(f"{self.db_path.name}.{os.getpid()}.tmp")
        last_exc = None
        for url in self._candidate_urls():
            try:
                _download_geo_db(url, tmp_path)
                if self.db_path.is_file() and self.db_path.stat().st_size > 0:
                    tmp_path.unlink(missing_ok=True)
                    return True
                tmp_path.replace(self.db_path)
                print(f"Downloaded {self.name} geo database from {url} to {self.db_path}")
                return True
            except Exception as exc:
                last_exc = exc
                if tmp_path.exists():
                    if tmp_path.is_dir():
                        shutil.rmtree(tmp_path, ignore_errors=True)
                    else:
                        tmp_path.unlink(missing_ok=True)
                continue

        if self.db_path.is_file() and self.db_path.stat().st_size > 0:
            return True
        print(f"{self.name} geo database download failed: {last_exc}")
        return False

    def reader(self):
        if self._reader is not None:
            return self._reader
        if self._unavailable:
            return None
        with self._lock:
            if self._reader is not None:
                return self._reader
            if self._unavailable:
                return None
            if not self._ensure_db():
                self._unavailable = True
                return None
            try:
                import geoip2.database
                self._reader = geoip2.database.Reader(str(self.db_path))
                return self._reader
            except Exception as exc:
                print(f"{self.name} geo reader initialization failed: {exc}")
                self._unavailable = True
                self._reader = None
                return None


_geo_primary = _GeoSource("DB-IP City Lite", GEO_DB_PATH, _dbip_candidate_urls)
_geo_fallback = _GeoSource(
    "GeoLite2-City",
    GEO_FALLBACK_DB_PATH,
    lambda: [GEO_FALLBACK_DB_URL] if GEO_FALLBACK_DB_URL else [],
)


def _get_geo_reader():
    """Primary geo reader (kept as a module function for callers/tests)."""
    return _geo_primary.reader()


# Warm both readers at import so the databases are downloaded at startup
# (i.e. on `docker compose up`) rather than on the first request that needs
# them. Downloads are guarded and atomic, so concurrent gunicorn workers are
# safe. A failed/missing fallback download never blocks startup — its reader
# just stays unavailable and lookups behave exactly as before the fallback.
_get_geo_reader()
_geo_fallback.reader()


def _read_city(reader, ip):
    """Resolve an IP via one reader → (city, country, lat, lon)."""
    response = reader.city(ip)
    country = translate_geo_name(response.country.name) if response.country.name else "Unknown"
    city = translate_geo_name(response.city.name) if response.city.name else "Unknown"
    lat = response.location.latitude if response.location.latitude else None
    lon = response.location.longitude if response.location.longitude else None
    return city, country, lat, lon


def lookup_location(ip):
    city, country, lat, lon = "Unknown", "Unknown", None, None

    primary = _geo_primary.reader()
    if primary is not None:
        try:
            city, country, lat, lon = _read_city(primary, ip)
        except Exception:
            city, country, lat, lon = "Unknown", "Unknown", None, None

    # Primary database couldn't place the IP — consult the second vendor's
    # database before the location is discarded as "Unknown".
    if country == "Unknown":
        fallback = _geo_fallback.reader()
        if fallback is not None:
            try:
                f_city, f_country, f_lat, f_lon = _read_city(fallback, ip)
                if f_country != "Unknown":
                    return f_city, f_country, f_lat, f_lon
            except Exception:
                pass

    return city, country, lat, lon


def _ip_version(ip):
    """Return 4 or 6 for a client IP, or None when absent/malformed."""
    try:
        return ipaddress.ip_address(ip).version
    except (ValueError, TypeError):
        return None


def get_device_type(user_agent):
    if "Android" in user_agent:
        return "Android"
    elif "iPhone" in user_agent or "iPad" in user_agent:
        return "iOS"
    elif "Windows" in user_agent:
        return "Windows"
    elif "Macintosh" in user_agent or "Mac OS" in user_agent:
        return "MacOS"
    elif "Linux" in user_agent:
        return "Linux"
    return "Other"


# ---------------------------------------------------------------------------
# File-access logging
# ---------------------------------------------------------------------------

def _file_access_identity_expr():
    return func.coalesce(FileAccessLog.fingerprint, FileAccessLog.rel_path)


def _is_burst_duplicate(rel_path, fingerprint, device_id, now):
    """Return True when this visitor accessed the same file in the burst window.

    In-memory only: runs in the request thread so it stays microsecond-cheap.
    The old DB-SELECT fallback was dropped — the in-process OrderedDict already
    covers the burst window, and the access write now happens off the hot path
    (see enqueue_file_access / the drainer below), so a second hot-path query is
    pure overhead under load.
    """
    if ACCESS_BURST_DEDUP_SECONDS <= 0 or not device_id:
        return False

    identity_value = fingerprint or rel_path or ""
    cache_key = (device_id, identity_value)
    now_ts = now.timestamp()
    cutoff_ts = now_ts - ACCESS_BURST_DEDUP_SECONDS

    with _access_burst_lock:
        for key, ts in list(_access_burst_cache.items()):
            if ts < cutoff_ts:
                _access_burst_cache.pop(key, None)
            else:
                break

        last_seen = _access_burst_cache.get(cache_key)
        if last_seen is not None and last_seen >= cutoff_ts:
            _access_burst_cache.move_to_end(cache_key)
            _access_burst_cache[cache_key] = now_ts
            return True

        _access_burst_cache[cache_key] = now_ts
        _access_burst_cache.move_to_end(cache_key)
        if len(_access_burst_cache) > _ACCESS_BURST_CACHE_MAX:
            _access_burst_cache.popitem(last=False)

    return False


def _is_cross_worker_duplicate(rec):
    """Tier-2 dedup: True when another worker already logged this (device, file).

    Runs in the drainer (off the hot path) against the shared FanoutCache so the
    decision is consistent across all Gunicorn workers in this container. The
    identity mirrors tier 1 / _file_access_identity_expr(): fingerprint, falling
    back to rel_path. add() atomically claims the key for the first caller within
    the window and returns False for everyone after — so `not add` == duplicate.

    Best-effort: on any cache error we fail OPEN (return False) so a real access
    is logged rather than lost.
    """
    device_id = rec.get("device_id")
    if _CROSS_WORKER_DEDUP_SECONDS <= 0 or not device_id:
        return False

    identity = rec.get("fingerprint") or rec.get("rel_path") or ""
    if not identity:
        return False

    key = f"{device_id}\x00{identity}"
    try:
        won = _dedup_cache.add(
            key,
            rec["timestamp"].isoformat(),
            expire=_CROSS_WORKER_DEDUP_SECONDS,
            retry=True,
        )
    except Exception as exc:
        print(f"cross-worker dedup error (logging anyway): {exc}")
        return False
    return not won


# ---------------------------------------------------------------------------
# Async access-log pipeline
#
# The request thread does only the in-memory burst-dedup check above plus a
# non-blocking enqueue (microseconds). A single background daemon thread per
# Gunicorn worker drains the queue, performs the geo lookup, and batch-inserts
# rows. Analytics output (rows, geo, dashboards) is unchanged — only the timing
# of the write moves off the response path. Access logging is best-effort: when
# the queue is full we drop the record rather than block a visitor.
# ---------------------------------------------------------------------------

_ACCESS_LOG_QUEUE_MAX = 5000
_ACCESS_LOG_BATCH = 200
_ACCESS_LOG_FLUSH_SECONDS = 1.0
_access_log_queue = queue.Queue(maxsize=_ACCESS_LOG_QUEUE_MAX)
_access_log_worker_started = False
_access_log_worker_lock = threading.Lock()
_access_log_dropped = 0


def _build_access_entry(rec):
    """Turn a queued record into a FileAccessLog row (runs in the drainer)."""
    city, country, lat, lon = lookup_location(rec["ip_address"])
    return FileAccessLog(
        timestamp=rec["timestamp"],
        fingerprint=rec["fingerprint"],
        rel_path=rec["rel_path"],
        category=hf.extract_category_from_rel_path(rec["rel_path"]),
        filesize=rec["filesize"],
        mime=rec["mime"],
        city=city,
        country=country,
        user_agent=rec["user_agent"],
        device_id=rec["device_id"],
        cached=rec["cached"],
        latitude=lat,
        longitude=lon,
        ip_version=_ip_version(rec["ip_address"]),
    )


def _flush_access_records(records):
    if not records:
        return
    # The drainer runs outside Flask's app context, so teardown_appcontext does
    # not clean up its session — manage it explicitly and remove() after flush.
    db_session = db.SessionFactory()
    try:
        db_session.add_all([_build_access_entry(rec) for rec in records])
        db_session.commit()
    except Exception as exc:
        db_session.rollback()
        print(f"flush_access_records DB error: {exc}")
    finally:
        db.SessionFactory.remove()


def _access_log_worker():
    """Drain the access-log queue, batching inserts by size or time."""
    global _cross_worker_deduped
    while True:
        batch = [_access_log_queue.get()]
        deadline = batch[0].get("_enqueued_ts", 0) + _ACCESS_LOG_FLUSH_SECONDS
        while len(batch) < _ACCESS_LOG_BATCH:
            try:
                batch.append(_access_log_queue.get(timeout=_ACCESS_LOG_FLUSH_SECONDS))
            except queue.Empty:
                break
        # Tier-2 cross-worker dedup before the geo lookup + insert: drop records
        # another worker already persisted for the same (device, file) burst.
        survivors = []
        for rec in batch:
            if _is_cross_worker_duplicate(rec):
                _cross_worker_deduped += 1
                if _cross_worker_deduped % 100 == 1:
                    print(f"cross-worker dedup dropped {_cross_worker_deduped} duplicate access(es)")
            else:
                survivors.append(rec)
        _flush_access_records(survivors)


def _ensure_access_log_worker():
    global _access_log_worker_started
    if _access_log_worker_started:
        return
    with _access_log_worker_lock:
        if _access_log_worker_started:
            return
        threading.Thread(
            target=_access_log_worker,
            name="access-log-worker",
            daemon=True,
        ).start()
        _access_log_worker_started = True


def enqueue_file_access(rel_path, filesize, mime, ip_address, user_agent, device_id, cached, method="GET", fingerprint=None):
    """Queue one access record for asynchronous, batched persistence.

    Returns False when the burst-dedup window swallows the access, True when the
    record was queued (or dropped due to back-pressure — still off the hot path).
    """
    now = datetime.now(timezone.utc).astimezone()
    if _is_burst_duplicate(rel_path, fingerprint, device_id, now):
        return False

    _ensure_access_log_worker()
    rec = {
        "timestamp": now,
        "_enqueued_ts": now.timestamp(),
        "rel_path": rel_path,
        "filesize": filesize,
        "mime": mime,
        "ip_address": ip_address,
        "user_agent": user_agent,
        "device_id": device_id,
        "cached": cached,
        "fingerprint": fingerprint,
    }
    try:
        _access_log_queue.put_nowait(rec)
    except queue.Full:
        global _access_log_dropped
        _access_log_dropped += 1
        if _access_log_dropped % 100 == 1:
            print(f"access-log queue full, dropped {_access_log_dropped} record(s)")
    return True


# Backwards-compatible alias: existing callers (serve_file) now enqueue.
log_file_access = enqueue_file_access


# ---------------------------------------------------------------------------
# DB accessors (replace former in-memory accessors)
# ---------------------------------------------------------------------------

# Short-lived memo for the deleted-folder existence check below. The generated
# today/yesterday lists are rebuilt on every browse, so without this each request
# would re-stat the same folders over NFS. Folder deletions are rare, so a few
# seconds of staleness is fine; this caps the stat to ~once per TTL per folder
# regardless of traffic. Aligned with the mount health-check cadence.
_FOLDER_EXISTS_TTL = 60
_folder_exists_cache = {}        # physical_path -> (exists: bool, monotonic_ts)
_folder_exists_lock = threading.Lock()


def _folder_exists_cached(physical):
    """NFS-existence check for a folder, memoized for _FOLDER_EXISTS_TTL seconds.

    Returns True when the folder is present (or when we cannot tell — a slow or
    broken link fails open so offline cached-browsing still works).
    """
    from flask_app.app import _is_mount_online, _nfs_call  # lazy: avoid import cycle

    if not physical or not _is_mount_online(physical):
        return True  # offline/unknown mount → keep it (legitimate cached browse)

    now = time.monotonic()
    with _folder_exists_lock:
        cached = _folder_exists_cache.get(physical)
        if cached is not None and now - cached[1] < _FOLDER_EXISTS_TTL:
            return cached[0]

    try:
        exists = bool(_nfs_call(os.path.exists, physical))
    except OSError:
        return True  # slow/broken link — can't tell, don't prune

    with _folder_exists_lock:
        _folder_exists_cache[physical] = (exists, now)
        # Bound the cache; entries are tiny and churn slowly.
        if len(_folder_exists_cache) > 4096:
            _folder_exists_cache.clear()
    return exists


def _resolve_physical_folder(folder_path, folders):
    """Resolve a logged folder rel_path to its real on-disk path.

    Mirrors the resolution used everywhere else (see helperfunctions): the first
    segment is the folder key, the rest is joined onto that key's folderpath.
    Returns None when the key is unknown.
    """
    root, *relative_parts = folder_path.split("/")
    base = folders.get(root)
    if base is None:
        return None
    return os.path.normpath(os.path.join(base, *relative_parts))


def _folders_accessed_on(date_str, start, end):
    """Folders whose path contains date_str, accessed in [start, end).

    Configured folder roots can overlap (e.g. one root mounts a parent of
    another), so the same physical event folder is reachable — and access-logged
    — under several different keys. Dedup by the resolved on-disk path so each
    event appears once; keep the shortest rel_path as the most direct route.
    """
    folders = session.get("folders", {})
    valid_keys = set(folders.keys())
    db_session = db.SessionFactory()
    query = select(FileAccessLog.rel_path).where(FileAccessLog.timestamp >= start)
    if end is not None:
        query = query.where(FileAccessLog.timestamp < end)
    rows = db_session.execute(query.distinct()).scalars().all()

    by_physical = {}
    for rel_path in rows:
        if not rel_path:
            continue
        if hf.extract_date_from_string(rel_path) != date_str:
            continue
        folder_path = rel_path.rsplit("/", 1)[0] if "/" in rel_path else rel_path
        if folder_path.split("/", 1)[0] not in valid_keys:
            continue
        physical = _resolve_physical_folder(folder_path, folders)
        key = physical or folder_path
        existing = by_physical.get(key)
        if existing is None or (len(folder_path), folder_path) < (len(existing), existing):
            by_physical[key] = folder_path

    # A folder accessed earlier may since have been deleted on the source. It
    # still lingers in the access log, so without this it would show in the
    # generated list and — because the live dir is gone — browsing it would fall
    # back to the offline cache and serve the deleted entries. Drop folders that
    # are confirmed missing on an online mount (memoized; see helper). Folders on
    # offline/unreachable mounts are kept: that's the legitimate cached browse.
    result = [
        folder_path
        for physical, folder_path in by_physical.items()
        if _folder_exists_cached(physical)
    ]
    return [{"rel_path": fp} for fp in sorted(result)]


def return_folder_today():
    """Folders whose path contains today's date, accessed since midnight."""
    now = datetime.now(timezone.utc).astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return _folders_accessed_on(now.strftime("%Y-%m-%d"), midnight, None)


def return_folder_yesterday():
    """Folders whose path contains yesterday's date, accessed since yesterday midnight."""
    now = datetime.now(timezone.utc).astimezone()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_midnight = midnight - timedelta(days=1)
    yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    return _folders_accessed_on(yesterday_str, yesterday_midnight, midnight)


def return_file_access():
    """Return recent audio accesses from the DB (last 10 min)."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
    FAL = FileAccessLog
    db_session = db.SessionFactory()
    rows = db_session.execute(
        select(FAL)
        .where(
            FAL.timestamp >= cutoff,
            FAL.filesize > 0,
            or_(
                FAL.mime.like("audio/%"),
                FAL.rel_path.ilike("%.mp3"),
                FAL.rel_path.ilike("%.wav"),
                FAL.rel_path.ilike("%.flac"),
                FAL.rel_path.ilike("%.m4a"),
                FAL.rel_path.ilike("%.aac"),
                FAL.rel_path.ilike("%.ogg"),
                FAL.rel_path.ilike("%.wma"),
                FAL.rel_path.ilike("%.aiff"),
                FAL.rel_path.ilike("%.alac"),
                FAL.rel_path.ilike("%.opus"),
                FAL.rel_path.ilike("%.ton"),
            ),
        )
        .order_by(FAL.timestamp.desc())
    ).scalars().all()
    return [
        [
            r.timestamp,
            r.rel_path,
            r.filesize,
            r.mime,
            f"{r.city}, {r.country}",
            r.user_agent,
            r.device_id,
            r.cached,
            r.city,
            r.country,
            r.latitude,
            r.longitude,
        ]
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Dashboard helpers
# ---------------------------------------------------------------------------

def _build_log_condition(start_dt: datetime, filetype: str):
    """Build SQLAlchemy WHERE condition for access-log queries."""
    FAL = FileAccessLog
    time_cond = FAL.timestamp >= start_dt
    if filetype == "other":
        ft_cond = and_(
            not_(FAL.mime.like("audio/%")),
            not_(FAL.mime.like("image/%")),
            not_(FAL.mime.like("video/%")),
        )
    else:
        ft_cond = FAL.mime.like(filetype + "%")
    return and_(time_cond, ft_cond)


def _bucket_expr(timeframe: str):
    """Return the SQLAlchemy bucket expression for a given timeframe."""
    FAL = FileAccessLog
    if timeframe in {"last6hours", "last24hours"}:
        return func.date_trunc("hour", FAL.timestamp).label("bucket")
    elif timeframe == "365days":
        return func.to_char(FAL.timestamp, "YYYY-MM").label("bucket")
    else:
        return func.date_trunc("day", FAL.timestamp).label("bucket")


def _fmt_bucket(bucket, timeframe: str) -> str:
    """Format a DB bucket value to a string for the frontend."""
    if isinstance(bucket, str):
        return bucket  # to_char already a string
    if timeframe in {"last6hours", "last24hours"}:
        return bucket.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")
    return bucket.strftime("%Y-%m-%d")


def _exec_bucket_query(db_session, base_cond, timeframe: str, agg_expr) -> list:
    bucket_col = _bucket_expr(timeframe)
    stmt = (
        select(bucket_col, agg_expr.label("count"))
        .where(base_cond)
        .group_by(bucket_col)
        .order_by(bucket_col)
    )
    return [
        {"bucket": _fmt_bucket(row.bucket, timeframe), "count": row.count}
        for row in db_session.execute(stmt).all()
    ]


# ---------------------------------------------------------------------------
# View functions
# ---------------------------------------------------------------------------



def connections():
    return render_template(
        "connections.html",
        admin_enabled=auth.is_admin(),
        title_short=app_config.get("TITLE_SHORT", "Default Title"),
        title_long=app_config.get("TITLE_LONG", "Default Title"),
    )


def dashboard():
    if "filetype" not in session:
        session["filetype"] = "audio"
    if "timeframe" not in session:
        session["timeframe"] = "last24hours"
    session["filetype"]  = request.args.get("filetype",  session["filetype"])
    session["timeframe"] = request.args.get("timeframe", session["timeframe"])

    audio_list = ["mp3", "wav", "ton", "audio"]
    image_list = ["jpg", "jpeg", "image", "photo", "bild", "foto"]
    video_list = ["mp4", "mov", "wmv", "avi", "film", "video"]

    filetype = "other"
    if session["filetype"].lower() in audio_list:
        filetype = "audio/"
    elif session["filetype"].lower() in image_list:
        filetype = "image/"
    elif session["filetype"].lower() in video_list:
        filetype = "video/"

    now = datetime.now(timezone.utc).astimezone()
    timeframe = session["timeframe"]
    offsets = {
        "last6hours":  timedelta(hours=6),
        "last24hours": timedelta(hours=24),
        "7days":       timedelta(days=7),
        "14days":      timedelta(days=14),
        "30days":      timedelta(days=30),
        "365days":     timedelta(days=365),
    }
    start_dt = now - offsets.get(timeframe, timedelta(hours=24))

    db_session = db.SessionFactory()
    FAL = FileAccessLog
    base_cond = _build_log_condition(start_dt, filetype)

    # 2. Distinct device trend
    distinct_device_data = _exec_bucket_query(
        db_session, base_cond, timeframe, func.count(distinct(FAL.device_id))
    )

    # 3. Download trend
    timeframe_data = _exec_bucket_query(
        db_session, base_cond, timeframe, func.count()
    )

    # 4. User agent / device distribution
    ua_rows = db_session.execute(
        select(FAL.user_agent, func.count(distinct(FAL.device_id)).label("count"))
        .where(base_cond)
        .group_by(FAL.user_agent)
        .order_by(func.count(distinct(FAL.device_id)).desc())
    ).all()
    device_counts: dict = {}
    for row in ua_rows:
        device = get_device_type(row.user_agent or "")
        device_counts[device] = device_counts.get(device, 0) + row.count
    user_agent_data = [{"device": d, "count": c} for d, c in device_counts.items()]

    # 5. Parent folder distribution
    fp_rows = db_session.execute(
        select(FAL.rel_path, func.count().label("count"))
        .where(base_cond)
        .group_by(FAL.rel_path)
        .order_by(func.count().desc())
    ).all()
    folder_data_dict: dict = {}
    for row in fp_rows:
        parent = row.rel_path.rsplit("/", 1)[0] if row.rel_path and "/" in row.rel_path else "Root"
        folder_data_dict[parent] = folder_data_dict.get(parent, 0) + row.count
    folder_data = sorted(
        [{"folder": f, "count": c} for f, c in folder_data_dict.items()],
        key=lambda x: x["count"], reverse=True,
    )[:10]

    # 5b. Category distribution
    category_rows = db_session.execute(
        select(FAL.category, func.count().label("count"))
        .where(base_cond)
        .group_by(FAL.category)
        .order_by(func.count().desc())
    ).all()
    category_data = [
        {"category": row.category or "Keine Kategorie", "count": row.count}
        for row in category_rows[:10]
    ]

    # 5c. Country distribution
    country_rows = db_session.execute(
        select(FAL.country, func.count().label("count"))
        .where(base_cond)
        .group_by(FAL.country)
        .order_by(func.count().desc())
    ).all()
    country_data = [
        {"country": row.country or "Unbekannt", "count": row.count}
        for row in country_rows[:10]
    ]

    # 6. Locations
    loc_rows = db_session.execute(
        select(FAL.city, FAL.country, func.count().label("count"))
        .where(base_cond)
        .group_by(FAL.city, FAL.country)
        .order_by(func.count().desc())
    ).all()

    # Map data (with coordinates)
    map_rows = db_session.execute(
        select(FAL.city, FAL.country, FAL.latitude, FAL.longitude, func.count().label("count"))
        .where(base_cond, FAL.latitude.isnot(None), FAL.longitude.isnot(None))
        .group_by(FAL.city, FAL.country, FAL.latitude, FAL.longitude)
        .order_by(func.count().desc())
    ).all()

    # 7. Summary stats
    total_accesses = db_session.execute(
        select(func.count()).where(base_cond)
        .select_from(FAL)
    ).scalar()

    unique_files = db_session.execute(
        select(func.count(distinct(func.coalesce(FAL.fingerprint, FAL.rel_path)))).where(base_cond)
        .select_from(FAL)
    ).scalar()

    unique_user = db_session.execute(
        select(func.count(distinct(FAL.device_id))).where(base_cond)
        .select_from(FAL)
    ).scalar()

    cached_raw = db_session.execute(
        select(
            (func.sum(
                case((FAL.cached == True, 1), else_=0).cast(Float)  # noqa: E712
            ) / func.count() * 100).label("pct")
        ).where(base_cond).select_from(FAL)
    ).scalar()
    cached_percentage = f"{cached_raw:.2f}" if cached_raw is not None else None

    # 8. Process location data
    location_data_dict: dict = {}
    for row in loc_rows:
        key = (row.city, row.country)
        location_data_dict[key] = location_data_dict.get(key, 0) + row.count
    location_data = sorted(
        [{"city": k[0], "country": k[1], "count": v} for k, v in location_data_dict.items()],
        key=lambda x: x["count"], reverse=True,
    )[:20]

    map_data = [
        {"city": r.city, "country": r.country, "lat": r.latitude, "lon": r.longitude, "count": r.count}
        for r in map_rows
        if r.latitude is not None and r.longitude is not None
    ][:200]

    return render_template(
        "dashboard.html",
        timeframe=timeframe,
        distinct_device_data=distinct_device_data,
        user_agent_data=user_agent_data,
        folder_data=folder_data,
        category_data=category_data,
        country_data=country_data,
        location_data=location_data,
        total_accesses=total_accesses,
        unique_files=unique_files,
        unique_user=unique_user,
        cached_percentage=cached_percentage,
        timeframe_data=timeframe_data,
        map_data=map_data,
        admin_enabled=auth.is_admin(),
        title_short=app_config.get("TITLE_SHORT", "Default Title"),
        title_long=app_config.get("TITLE_LONG", "Default Title"),
    )


def file_access():
    if "timeframe" not in session:
        session["timeframe"] = "last24hours"
    session["timeframe"] = request.args.get("timeframe", session["timeframe"])
    if "file_access_category" not in session:
        session["file_access_category"] = "all"

    now = datetime.now(timezone.utc).astimezone()
    offsets = {
        "last6hours":  timedelta(hours=6),
        "last24hours": timedelta(hours=24),
        "7days":       timedelta(days=7),
        "14days":      timedelta(days=14),
        "30days":      timedelta(days=30),
        "365days":     timedelta(days=365),
    }
    start_dt = now - offsets.get(session["timeframe"], timedelta(hours=24))

    db_session = db.SessionFactory()
    FAL = FileAccessLog
    base_cond = and_(FAL.timestamp >= start_dt, FAL.mime.like("audio/%"))

    category_rows = db_session.execute(
        select(FAL.category, func.count().label("access_count"))
        .where(base_cond)
        .group_by(FAL.category)
        .order_by(func.count().desc())
    ).all()

    category_options = [{"value": "all", "label": "Alle Kategorien"}]
    for row in category_rows:
        if row.category is None:
            category_options.append({"value": "uncategorized", "label": "Keine Kategorie gefunden !"})
        else:
            category_options.append({"value": row.category, "label": row.category})

    default_cat = category_options[0]["value"]
    requested_cat = request.args.get("category")
    stored_cat = session.get("file_access_category")
    selected_category = requested_cat if requested_cat is not None else (stored_cat or default_cat)

    valid_values = {opt["value"] for opt in category_options}
    if selected_category not in valid_values:
        selected_category = default_cat
    session["file_access_category"] = selected_category

    top20_files = []
    if selected_category:
        top20_query = (
            select(
                func.coalesce(FAL.fingerprint, FAL.rel_path).label("file_ref"),
                func.min(FAL.rel_path).label("sample_rel_path"),
                func.count(distinct(FAL.rel_path)).label("path_count"),
                func.max(FAL.category).label("category"),
                func.count().label("access_count"),
            )
            .where(base_cond)
            .group_by(func.coalesce(FAL.fingerprint, FAL.rel_path))
            .order_by(func.count().desc())
            .limit(20)
        )
        if selected_category == "uncategorized":
            top20_query = top20_query.where(FAL.category.is_(None))
        elif selected_category != "all":
            top20_query = top20_query.where(FAL.category == selected_category)

        db_rows = db_session.execute(top20_query).all()
        top20_files = [
            {
                "rel_path": row.sample_rel_path or row.file_ref,
                "path_count": row.path_count or 0,
                "access_count": row.access_count,
                "category": row.category,
            }
            for row in db_rows
        ]

    selected_label = next(
        (o["label"] for o in category_options if o["value"] == selected_category),
        "Keine Daten verfügbar",
    )

    return render_template(
        "file_access.html",
        timeframe=session["timeframe"],
        categories=category_options,
        selected_category=selected_category,
        selected_category_label=selected_label,
        top20_files=top20_files,
        admin_enabled=auth.is_admin(),
        title_short=app_config.get("TITLE_SHORT", "Default Title"),
        title_long=app_config.get("TITLE_LONG", "Default Title"),
    )


def file_access_timeline():
    rel_path = (request.args.get("path") or "").strip()
    if not rel_path:
        return jsonify({"error": "Missing path"}), 400

    timeframe = request.args.get("timeframe", session.get("timeframe", "last24hours"))
    offsets = {
        "last6hours":  timedelta(hours=6),
        "last24hours": timedelta(hours=24),
        "7days":       timedelta(days=7),
        "14days":      timedelta(days=14),
        "30days":      timedelta(days=30),
        "365days":     timedelta(days=365),
    }
    if timeframe not in offsets:
        timeframe = "last24hours"

    now = datetime.now(timezone.utc).astimezone()
    start_dt = now - offsets[timeframe]

    db_session = db.SessionFactory()
    FAL = FileAccessLog
    fingerprint = db_session.execute(
        select(FilePathFingerprint.fingerprint)
        .where(FilePathFingerprint.relative_path == rel_path)
        .limit(1)
    ).scalar_one_or_none()
    base_cond = and_(
        FAL.timestamp >= start_dt,
        FAL.mime.like("audio/%"),
        (
            _file_access_identity_expr() == (fingerprint or rel_path)
        ),
    )
    timeline = _exec_bucket_query(db_session, base_cond, timeframe, func.count())
    path_count = db_session.execute(
        select(func.count(distinct(FAL.rel_path)))
        .where(base_cond, FAL.rel_path.isnot(None))
        .select_from(FAL)
    ).scalar() or 0

    return jsonify({
        "path": rel_path,
        "path_count": path_count,
        "timeframe": timeframe,
        "timeline": timeline,
    })


def export_to_excel():
    """Export the file index to an Excel file."""
    db_session = db.SessionFactory()
    rows = db_session.execute(select(FileIndexEntry)).scalars().all()
    data = [
        {
            "id":               r.id,
            "relative_path":    r.relative_path,
            "basefolder":       r.basefolder,
            "filename":         r.filename,
            "filetype":         r.filetype,
            "category":         r.category,
            "titel":            r.titel,
            "name":             r.name,
            "performance_date": r.performance_date.strftime("%d.%m.%Y") if r.performance_date else None,
            "site":             r.site,
            "hitcount":         r.hitcount,
        }
        for r in rows
    ]
    pd.DataFrame(data).to_excel("fileindex.xlsx", index=False)


def search_and_replace_rel_path(
    search: str,
    replacement: str,
    dry_run: bool = True,
    limit_preview: int = 10,
) -> Optional[List[Tuple[str, str]]]:
    """Find all rel_path values containing search and optionally replace them."""
    db_session = db.SessionFactory()
    FAL = FileAccessLog
    like_pattern = f"%{search}%"

    rows = db_session.execute(
        select(FAL.id, FAL.rel_path).where(FAL.rel_path.like(like_pattern))
    ).all()
    total = len(rows)

    if total == 0:
        print("No matching rel_path entries found.")
        db.SessionFactory.remove()
        return []

    renames = [(row.rel_path, row.rel_path.replace(search, replacement)) for row in rows]

    if dry_run:
        print(f"\nShowing up to {limit_preview} of {total} pending renames:\n")
        for old, new in renames[:limit_preview]:
            print(f"  {old!r}  \u2192  {new!r}")
        if total > limit_preview:
            print(f"  ...and {total - limit_preview} more\n")
        print(f"Total: {total} renaming action(s) would be applied.\n")

        ans = input("Apply these changes? (yes/no): ").strip().lower()
        if ans in ("y", "yes"):
            return search_and_replace_rel_path(search, replacement, dry_run=False)
        print("Aborted; no changes made.")
        db.SessionFactory.remove()
        return renames

    result = db_session.execute(
        sa_update(FAL)
        .where(FAL.rel_path.like(like_pattern))
        .values(rel_path=func.replace(FAL.rel_path, search, replacement))
    )
    db_session.commit()
    print(f"Done: {result.rowcount} row(s) updated.")
    db.SessionFactory.remove()
    return renames


if __name__ == "__main__":
    search_and_replace_rel_path(
        search="2025-06-13 Freitag 16 Uhr",
        replacement="2025-06-13 Eroeffnungsgottesdienst Freitag 16 Uhr",
        dry_run=True,
    )
