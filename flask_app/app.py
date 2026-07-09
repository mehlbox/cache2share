import concurrent.futures
import hashlib
import hmac
import os
import pickle
import secrets
import stat
import time
import traceback
import zlib

FLASK_ENV = os.environ.get('FLASK_ENV', 'production')

from flask import Flask, render_template, send_file, url_for, jsonify, request, session, send_from_directory, make_response, abort, redirect
from PIL import Image, ImageOps, ExifTags, ImageFilter
import io
from functools import wraps
import mimetypes
from datetime import datetime, date, timedelta
import diskcache
import threading
import geoip2.database
from functools import lru_cache
from urllib.parse import urlparse, unquote
from werkzeug.middleware.proxy_fix import ProxyFix
from pathlib import Path
import re
import qrcode
import base64
import json
import io
import urllib.request
import cache_analyzer as ca
import config
import helperfunctions as hf
import imageproc
import db
import fnmatch
import textwrap
from collections import OrderedDict, defaultdict, deque
from sqlalchemy import select, func, or_, not_, case, bindparam, update as sa_update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from models import FileIndexEntry, FilePathFingerprint

from . import analytics as a
from . import auth
from . import fileaccesslog_browser as falb
from . import fileindex_analyzer as fia
from . import fileindex_browser as fib
from . import folder_secret_config_editor as fsce
from . import search
from . import searchlog_browser as slb

app_config = auth.return_app_config()
PROJECT_ROOT = Path(__file__).resolve().parent.parent
BASE_DIR = os.path.realpath(app_config['BASE_DIR'])
CUSTOM_STYLE_DIR = PROJECT_ROOT / 'custom_style'
LOCAL_THEME_PATH = CUSTOM_STYLE_DIR / 'custom.css'
LOCAL_BRAND_LOGO_PATH = PROJECT_ROOT / 'custom_logo' / 'logoLocal.png'
CUSTOM_LOGO_DIR = PROJECT_ROOT / 'custom_logo'


def _logo_url(basename):
    """URL for a custom logo, preferring a vector .svg over the raster .png."""
    for ext in ('svg', 'png'):
        if (CUSTOM_LOGO_DIR / f'{basename}.{ext}').is_file():
            return f'/custom_logo/{basename}.{ext}'
    return f'/custom_logo/{basename}.png'

# Keep eviction aligned with the explicit cache.touch() calls in serve_file().
# We want frequently accessed media to remain in cache, so recency must be based
# on the last read access, not on when the file was first cached.
_CACHE_EVICTION_POLICY = 'least-recently-used'


def _create_media_cache(path, size_limit):
    return diskcache.Cache(str(path), size_limit=size_limit, eviction_policy=_CACHE_EVICTION_POLICY)


CACHE_DIRS = {
    'audio': PROJECT_ROOT / 'filecache_audio',
    'image': PROJECT_ROOT / 'filecache_image',
    'image_full': PROJECT_ROOT / 'filecache_image_full',
    'video': PROJECT_ROOT / 'filecache_video',
    'other': PROJECT_ROOT / 'filecache_other',
}

cache_audio      = _create_media_cache(CACHE_DIRS['audio'],      app_config['filecache_size_limit_audio']  * 1024**3)
cache_image      = _create_media_cache(CACHE_DIRS['image'],      app_config['filecache_size_limit_image']  * 1024**3)
cache_image_full = _create_media_cache(CACHE_DIRS['image_full'], app_config.get('filecache_size_limit_image_full', app_config['filecache_size_limit_image']) * 1024**3)
cache_video      = _create_media_cache(CACHE_DIRS['video'],      app_config['filecache_size_limit_video']  * 1024**3)
cache_other      = _create_media_cache(CACHE_DIRS['other'],      app_config['filecache_size_limit_other']  * 1024**3)

# Directory listing cache — persists folder structure for offline fallback.
cache_dirlist    = diskcache.Cache(str(PROJECT_ROOT / 'filecache'), size_limit=50 * 1024**2)
_PATH_FINGERPRINT_MAX_AGE = timedelta(hours=1)


def _lookup_fingerprint_by_rel_path(rel_path: str, *, max_age: timedelta | None = None) -> str | None:
    if not rel_path:
        return None
    db_session = db.SessionFactory()
    stmt = (
        select(FilePathFingerprint.fingerprint)
        .where(FilePathFingerprint.relative_path == rel_path)
        .limit(1)
    )
    if max_age is not None:
        cutoff = datetime.now().astimezone() - max_age
        stmt = stmt.where(FilePathFingerprint.updated_at >= cutoff)
    return db_session.execute(stmt).scalar_one_or_none()


def _lookup_fingerprint_in_index(rel_path: str) -> tuple[str | None, float | None]:
    """Return (fingerprint, mtime) recorded for rel_path by the file indexer.

    Unlike the path->fingerprint cache, the index has no freshness cutoff and
    covers every indexed file, so media requests can reuse a known fingerprint
    instead of reading the original over NFS just to build a cache key. This is
    what keeps thumbnail cache-misses from stalling a freshly opened folder.

    The mtime comes back too, because "no freshness cutoff" means the caller has
    to decide for itself whether the fingerprint still describes the file on
    disk. Thumbnail requests accept it unchecked — there are too many of them to
    verify. A single-file request compares it against the stat it has already
    paid for; see _index_fingerprint_if_unchanged.
    """
    if not rel_path:
        return None, None
    db_session = db.SessionFactory()
    stmt = (
        select(FileIndexEntry.fingerprint, FileIndexEntry.mtime)
        .where(FileIndexEntry.relative_path == rel_path)
        .where(FileIndexEntry.fingerprint.isnot(None))
        .limit(1)
    )
    row = db_session.execute(stmt).first()
    return (row.fingerprint, row.mtime) if row else (None, None)


def _index_fingerprint_if_unchanged(rel_path: str, file_stat) -> str | None:
    """The indexed fingerprint, but only if the file has not changed since.

    Mirrors the indexer's own reuse gate: a stored fingerprint describes the file
    as it was when its mtime was recorded, so it may be trusted exactly when that
    mtime still matches. The stat is already in hand, making this check free.

    Blind to a rewrite that preserves mtime — the indexer has the same blind
    spot, so this never trusts a fingerprint the indexer would not have reused.
    """
    fingerprint, indexed_mtime = _lookup_fingerprint_in_index(rel_path)
    if not fingerprint or indexed_mtime is None:
        return None
    if not fingerprint.startswith(config.FINGERPRINT_VERSION + ':'):
        return None  # produced by an older algorithm; recompute
    if indexed_mtime != file_stat.st_mtime:
        return None  # file changed on disk since it was indexed
    return fingerprint


def _refresh_index_fingerprint(rel_path: str, fingerprint: str | None) -> None:
    """Write a freshly computed fingerprint back into the file index.

    The fingerprint ONLY. `fingerprint`, `mtime` and `capture_time` are recorded
    together by the indexer as "the values as of the last full read", and a serve
    request cannot refresh capture_time. Writing mtime here would make the
    indexer's reuse gate fire on its next run and permanently keep the *previous*
    file's capture time. Leaving mtime stale keeps that gate missing, so the
    indexer re-reads the file and restores all three consistently.

    This is what lets a changed file repair its own thumbnail without an index
    run: the display path caches image_small under the new fingerprint, and the
    thumbnail fast path resolves that same fingerprint from here.
    """
    if not rel_path or not fingerprint:
        return
    db_session = db.SessionFactory()
    try:
        files_table = FileIndexEntry.__table__
        db_session.execute(
            sa_update(files_table)
            .where(files_table.c.relative_path == rel_path)
            # Skip the write (and its WAL / index churn) when nothing changed.
            .where(files_table.c.fingerprint.is_distinct_from(fingerprint))
            .values(fingerprint=fingerprint)
        )
        db_session.commit()
    except Exception:
        db_session.rollback()


def _upsert_fingerprint_for_rel_path(rel_path: str, fingerprint: str | None) -> None:
    if not rel_path or not fingerprint:
        return

    db_session = db.SessionFactory()
    try:
        now = datetime.now().astimezone()
        existing = db_session.get(FilePathFingerprint, rel_path)
        if existing is None:
            db_session.add(
                FilePathFingerprint(
                    relative_path=rel_path,
                    fingerprint=fingerprint,
                    updated_at=now,
                )
            )
        else:
            existing.fingerprint = fingerprint
            existing.updated_at = now
        db_session.commit()
    except Exception:
        db_session.rollback()
        app.logger.exception("Failed to update path fingerprint mapping for %s", rel_path)


def _read_cache_entry(cache_obj, primary_key: str | None):
    if primary_key:
        with cache_obj.read(primary_key) as reader:
            return reader.name, primary_key
    raise KeyError(primary_key)

# ---------------------------------------------------------------------------
# Micro cache cleanup
# ---------------------------------------------------------------------------
# After every delivered response we opportunistically evict the oldest entries
# from whichever media cache was used.  This keeps stale items from living
# forever without ever scheduling a heavy full-scan.
#
# Design goals:
#   • Non-blocking: runs in a background daemon thread.
#   • Low overhead: at most one run per cache per _MICRO_CLEANUP_INTERVAL s.
#   • Conservative: deletes at most _MICRO_CLEANUP_BATCH entries per run.
#   • Based on access_time (last read/touch), not store_time.
#   • Enforces size limits gradually even when the cache contains recent files.

_MICRO_CLEANUP_MAX_AGE    = 90 * 24 * 3600  # 3 months in seconds
_MICRO_CLEANUP_BATCH      = 100             # entries inspected per run
_MICRO_CLEANUP_INTERVAL   = 60             # minimum seconds between runs per cache

_micro_cleanup_last_run: dict[int, float] = {}
_micro_cleanup_lock = threading.Lock()


def _micro_cleanup(cache_obj: diskcache.Cache) -> None:
    """Delete up to _MICRO_CLEANUP_BATCH oldest stale or over-limit entries.

    Called in a background daemon thread; all exceptions are swallowed so a
    bug here can never affect a live request.
    """
    try:
        cutoff = time.time() - _MICRO_CLEANUP_MAX_AGE
        over_limit = cache_obj.volume() > cache_obj.size_limit
        # diskcache stores entries in a SQLite table called 'Cache'.
        # Columns relevant here:
        #   key         BLOB  – UTF-8 bytes for str keys (raw=1), pickle for others
        #   raw         INT   – 1 when key is stored as-is, 0 when pickled
        #   access_time REAL  – UNIX timestamp of the last read/touch
        rows = cache_obj._sql(
            'SELECT key, raw, access_time FROM Cache'
            ' ORDER BY access_time ASC LIMIT ?',
            (_MICRO_CLEANUP_BATCH,),
        ).fetchall()

        deleted = 0
        for db_key, is_raw, access_time in rows:
            if access_time >= cutoff and not over_limit:
                # Results are ordered oldest-first; once we hit a young entry
                # nothing older can follow.
                break
            if is_raw:
                key = db_key.decode('utf-8', errors='replace') if isinstance(db_key, (bytes, bytearray)) else db_key
            else:
                key = pickle.loads(db_key)
            try:
                cache_obj.delete(key)
                deleted += 1
            except Exception:
                pass  # already evicted by LRU or another thread

        if deleted:
            import flask
            flask.current_app.logger.info(
                'micro_cleanup: evicted %d entr%s (%s) from %s',
                deleted,
                'y' if deleted == 1 else 'ies',
                'over size limit' if over_limit else 'older than 3 months',
                cache_obj.directory,
            )
    except Exception as exc:
        try:
            import flask
            flask.current_app.logger.debug('micro_cleanup error: %s', exc)
        except Exception:
            pass


def _trigger_micro_cleanup(cache_obj: diskcache.Cache) -> None:
    """Rate-limited fire-and-forget wrapper around _micro_cleanup.

    At most one cleanup per *cache_obj* per _MICRO_CLEANUP_INTERVAL seconds
    is started; additional calls within that window are silently dropped.
    """
    cache_id = id(cache_obj)
    now = time.time()
    with _micro_cleanup_lock:
        if now - _micro_cleanup_last_run.get(cache_id, 0) < _MICRO_CLEANUP_INTERVAL:
            return
        _micro_cleanup_last_run[cache_id] = now
    threading.Thread(
        target=_micro_cleanup, args=(cache_obj,), daemon=True, name='micro_cleanup'
    ).start()


_logged_request_ids = OrderedDict()
_logged_request_ids_lock = threading.Lock()
_LOGGED_REQUEST_IDS_MAX = 2048

# ---------------------------------------------------------------------------
# NFS-safe filesystem calls
# ---------------------------------------------------------------------------
# NFS over TCP ignores soft/timeo/retrans when the TCP connection is
# "established" but dead (tunnel died without a proper FIN/RST). Any
# syscall on such a path blocks the calling thread in uninterruptible
# kernel D-state, freezing the Gunicorn worker permanently.
#
# The fix has two layers:
#   1. SSH keepalives in mount_folder.sh detect dead tunnels in ~30 s
#      and terminate SSH, which sends RST to the NFS client so NFS
#      returns EIO and unblocks quickly.
#   2. _nfs_call() below runs every NFS filesystem call in a thread
#      with a hard timeout. During the ~30 s window before SSH notices,
#      workers still return promptly (503 / cached fallback) instead of
#      hanging forever.
_FS_EXECUTOR_MAX_WORKERS = 8
_FS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=_FS_EXECUTOR_MAX_WORKERS, thread_name_prefix='nfs_io'
)
_FS_EXECUTOR_SLOTS = threading.BoundedSemaphore(_FS_EXECUTOR_MAX_WORKERS)
_FS_TIMEOUT = 8  # seconds
_FS_CACHE_FILL_TIMEOUT = 30  # seconds


class NfsTimeoutError(OSError):
    """Raised by _nfs_call when an operation times out or the executor is
    saturated. Subclasses OSError so existing `except OSError` fallbacks still
    fire, but lets callers tell a *slow/busy* link apart from a genuinely broken
    mount and skip marking it offline (which would block the very cache-fills
    that make slow files fast)."""


def _run_nfs_task(fn, args):
    """Run one executor task and release its bounded-capacity slot."""
    try:
        return fn(*args)
    finally:
        _FS_EXECUTOR_SLOTS.release()


def _nfs_call(fn, *args, timeout=_FS_TIMEOUT):
    """Run fn(*args) in a thread with a hard timeout.

    Raises OSError on timeout so callers can fall back to cache.
    The background thread may remain blocked in D-state until the kernel
    TCP stack gives up on the dead connection, but the calling Gunicorn
    thread returns promptly, keeping the server responsive.
    """
    if not _FS_EXECUTOR_SLOTS.acquire(blocking=False):
        # Busy, not broken — slow/overloaded link.
        raise NfsTimeoutError("NFS executor is saturated")
    try:
        future = _FS_EXECUTOR.submit(_run_nfs_task, fn, args)
    except RuntimeError as exc:
        _FS_EXECUTOR_SLOTS.release()
        raise NfsTimeoutError("NFS executor is shutting down") from exc
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        # Release the slot ourselves only when cancellation succeeds before
        # execution starts. Running tasks release their own slot in finally.
        if future.cancel():
            _FS_EXECUTOR_SLOTS.release()
        # Slow link, NOT a broken mount — callers must not trip offline on this.
        raise NfsTimeoutError(f"NFS operation timed out after {timeout}s: {fn.__name__}({args[0] if args else ''})")


def _has_any_entries(path):
    """Return True if the directory at path contains at least one entry."""
    return any(True for _ in os.scandir(path))


# ---------------------------------------------------------------------------
# Background mount-health cache
# ---------------------------------------------------------------------------
# Instead of probing NFS on every request (blocking up to _FS_TIMEOUT per
# call when mounts are offline), a background thread checks all mount points
# every _MOUNT_CHECK_INTERVAL seconds.  Request handlers always get an
# instant answer from the cached status — they never block on NFS probes.
#
# Before the first probe completes, mounts are treated as offline so requests
# avoid potentially blocking calls. Subsequent requests use the cached status
# and skip NFS calls entirely for offline mounts.
_MOUNT_CHECK_INTERVAL = 30   # seconds between background health-check rounds

# {mount_path: bool}  — True = online, False = offline
_mount_health: dict = {}
_mount_health_lock = threading.Lock()
_mount_check_running = False   # prevents overlapping checks
_mount_health_last_check = 0.0  # monotonic timestamp of last completed check


def _probe_mount(path: str) -> bool:
    """Return True if *path* is reachable via NFS within the timeout."""
    try:
        _nfs_call(_has_any_entries, path)
        return True
    except OSError:
        return False


def _do_mount_health_check():
    """Probe all mount points (runs in background thread)."""
    global _mount_check_running, _mount_health_last_check
    import logging
    log = logging.getLogger(__name__)
    try:
        paths = set()
        for config_item in auth.return_folder_config():
            for folder_info in config_item.get('folders', []):
                fp = folder_info.get('folderpath')
                if fp:
                    paths.add(fp)

        results = {}
        for p in paths:
            results[p] = _probe_mount(p)

        with _mount_health_lock:
            for p, online in results.items():
                prev = _mount_health.get(p)
                _mount_health[p] = online
                if prev is None:
                    log.info("Mount %s initial status: %s", p,
                             'ONLINE' if online else 'OFFLINE')
                elif prev != online:
                    log.info("Mount %s is now %s", p,
                             'ONLINE' if online else 'OFFLINE')
            _mount_health_last_check = time.monotonic()
    except Exception:
        log.exception("Error in mount health check")
    finally:
        with _mount_health_lock:
            _mount_check_running = False


def _maybe_start_health_check():
    """Kick off a background health check if the cached status is stale.

    Called on incoming requests.  Never blocks — returns immediately.
    If a check is already running, does nothing (no duplicate probes).
    """
    global _mount_check_running
    now = time.monotonic()

    # Fast path — cache is fresh or check already in progress.
    if now - _mount_health_last_check < _MOUNT_CHECK_INTERVAL:
        return
    with _mount_health_lock:
        if _mount_check_running:
            return
        if now - _mount_health_last_check < _MOUNT_CHECK_INTERVAL:
            return
        _mount_check_running = True

    t = threading.Thread(target=_do_mount_health_check,
                         daemon=True, name='mount-health-check')
    t.start()


# Run the first check immediately at startup so results are ready
# before the first user request arrives.
_maybe_start_health_check()


def _is_mount_online(path: str) -> bool:
    """Check cached health status for the mount containing *path*.

    Triggers a background refresh when the cache is stale (non-blocking).
    Returns False (pessimistic) when the mount has never been probed yet,
    so requests before the initial check completes serve from cache
    instead of blocking on dead NFS.
    """
    _maybe_start_health_check()
    with _mount_health_lock:
        # Exact match first.
        if path in _mount_health:
            return _mount_health[path]
        # Prefix match (path is a subdirectory of a mount point).
        for mount, online in _mount_health.items():
            if path.startswith(mount + '/') or path == mount:
                return online
    return False  # unknown → pessimistic, serve from cache until proven online


def _mark_mount_offline(path: str) -> None:
    """Open the offline circuit for the configured mount containing path."""
    if not path:
        return
    with _mount_health_lock:
        matches = [
            mount for mount in _mount_health
            if path == mount or path.startswith(mount + '/')
        ]
        mount = max(matches, key=len) if matches else path
        was_online = _mount_health.get(mount)
        _mount_health[mount] = False
    if was_online is not False:
        app.logger.warning("Mount %s marked OFFLINE after filesystem error", mount)


def _mark_offline_if_broken(path: str, exc: BaseException) -> None:
    """Open the offline circuit only for a *confirmed* broken mount.

    Two layers of conservatism, so a healthy-but-slow mount is never flipped:

    1. A NfsTimeoutError means the link is slow or busy, not broken — never trip
       (doing so would block the cache-fills that make slow files fast).
    2. Any other OSError might be a genuine fault OR a transient EIO the `soft`
       NFS mount throws under congestion and recovers from instantly. Before
       tripping, confirm with one fast probe of the mount root; only open the
       circuit if that probe ALSO fails with a real error. A reachable root means
       the original error was transient → stay online.

    Non-OSError exceptions never affect mount health.
    """
    if isinstance(exc, NfsTimeoutError):
        return
    if not isinstance(exc, OSError) or not path:
        return

    # Confirm before tripping: a transient per-file EIO leaves the mount root
    # itself readable, so a quick scandir there still succeeds.
    try:
        _nfs_call(_has_any_entries, path)
    except NfsTimeoutError:
        # Probe was slow/busy, not a confirmed outage → stay online (conservative).
        return
    except OSError as probe_exc:
        app.logger.warning(
            "Mount %s confirmed unreachable (errno=%s): %s",
            path, getattr(probe_exc, 'errno', None), probe_exc,
        )
        _mark_mount_offline(path)
        return

    # Mount root still reachable → original error was transient; do not trip.
    app.logger.info(
        "Transient FS error on %s (errno=%s); mount still reachable, staying online: %s",
        path, getattr(exc, 'errno', None), exc,
    )


_csrf_exempt_paths = (
    '/socket.io/',
    '/api/previews/',  # machine-to-machine preview worker API (auth via X-Preview-Api-Key)
    '/api/index/',     # machine-to-machine index worker API   (auth via X-Preview-Api-Key)
)
_rate_limit_lock = threading.Lock()
_rate_limit_buckets = defaultdict(deque)
_rate_limit_rules = {
    'searchcommand': (60, 20),
    'folder_secret_config_action': (60, 20),
    'fileindex_analyzer_query': (60, 20),
    'remove_secret': (60, 20),
    'remove_token': (60, 20),
}
_default_mutating_rate_limit = (60, 60)


def _ensure_csrf_token() -> str:
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


def _is_csrf_exempt() -> bool:
    return any(request.path.startswith(prefix) for prefix in _csrf_exempt_paths)


def _client_identifier() -> str:
    return request.remote_addr or 'unknown'


def _check_rate_limit():
    # Rate-limit only mutating requests.
    if request.method in {'GET', 'HEAD', 'OPTIONS'}:
        return None
    if _is_csrf_exempt():
        return None

    endpoint = request.endpoint or request.path
    window_seconds, max_requests = _rate_limit_rules.get(endpoint, _default_mutating_rate_limit)
    if max_requests <= 0:
        return None

    now = time.time()
    bucket_key = (_client_identifier(), endpoint)

    with _rate_limit_lock:
        bucket = _rate_limit_buckets[bucket_key]
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= max_requests:
            retry_after = max(1, int(bucket[0] + window_seconds - now))
            response = jsonify({'error': 'Rate limit exceeded. Please retry later.'})
            response.status_code = 429
            response.headers['Retry-After'] = str(retry_after)
            return response

        bucket.append(now)

    return None


def _is_duplicate_request(req_id: str) -> bool:
    if not req_id:
        return False
    with _logged_request_ids_lock:
        return req_id in _logged_request_ids


def _mark_request_logged(req_id: str):
    if not req_id:
        return
    with _logged_request_ids_lock:
        _logged_request_ids[req_id] = None
        _logged_request_ids.move_to_end(req_id)
        if len(_logged_request_ids) > _LOGGED_REQUEST_IDS_MAX:
            _logged_request_ids.popitem(last=False)

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

app.config['SECRET_KEY'] = app_config['SECRET_KEY']
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=90)
if FLASK_ENV == 'production':
    app.config['SESSION_COOKIE_SAMESITE'] = 'None'
    app.config['SESSION_COOKIE_SECURE'] = True


@app.teardown_appcontext
def remove_db_session(exception=None):
    db.SessionFactory.remove()


@app.before_request
def security_guard():
    # Keep a CSRF token in every session so templates/JS can use it.
    _ensure_csrf_token()

    # Simple in-memory rate-limiter for mutating endpoints.
    rate_limited = _check_rate_limit()
    if rate_limited:
        return rate_limited

    # Enforce CSRF on mutating requests except explicitly exempted paths.
    if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'} and not _is_csrf_exempt():
        sent_token = request.headers.get('X-CSRF-Token') or request.form.get('_csrf_token')
        expected_token = session.get('_csrf_token')
        if not sent_token or not expected_token or not secrets.compare_digest(sent_token, expected_token):
            return jsonify({'error': 'CSRF validation failed'}), 403


@app.context_processor
def inject_csrf_token():
    expired = auth.get_expired_folders() if auth.is_admin() else []
    return {
        'csrf_token': _ensure_csrf_token(),
        'expired_folders': expired,
        'local_theme_available': LOCAL_THEME_PATH.is_file(),
        'local_brand_logo_available': LOCAL_BRAND_LOGO_PATH.is_file(),
        # Brand (light-on-dark) and watermark (dark) logo URLs, .svg preferred.
        'brand_logo_url': '/custom_logo/logoLocal.png' if LOCAL_BRAND_LOGO_PATH.is_file() else _logo_url('logoW'),
        'watermark_logo_url': '/custom_logo/logoLocal.png' if LOCAL_BRAND_LOGO_PATH.is_file() else _logo_url('logoB'),
    }

@app.route('/admin', methods=['GET'])
def admin_login_page():
    """Dedicated admin login/logout page."""
    next_url = request.args.get('next') or url_for('index')
    app_cfg = auth.return_app_config()
    return render_template('admin_login.html',
                           title_short=app_cfg.get('TITLE_SHORT', ''),
                           title_long=app_cfg.get('TITLE_LONG', ''),
                           next=next_url,
                           error=None,
                           admin_enabled=auth.is_admin())


@app.route('/admin/login', methods=['POST'])
def admin_login():
    """Authenticate as admin via a form POST (key never appears in URL or logs)."""
    provided_key = request.form.get('admin_key', '')
    config_admin = auth.return_app_config().get('ADMIN_KEY', '')
    redirect_to = request.form.get('next') or url_for('index')
    # Reject empty or mismatched keys
    if not provided_key or not config_admin or not secrets.compare_digest(provided_key, config_admin):
        session.pop('admin', None)
        return redirect(url_for('admin_login_page', next=redirect_to))
    session['admin'] = True
    session['_admin_fp'] = auth._admin_key_fingerprint()
    session.permanent = True
    return redirect(redirect_to)


@app.route('/admin/logout', methods=['POST'])
def admin_logout():
    """Remove admin flag from session."""
    session.pop('admin', None)
    session.pop('_admin_fp', None)
    return redirect(url_for('index'))


app.add_url_rule('/dashboard', view_func=auth.require_admin(a.dashboard))
app.add_url_rule('/file_access', view_func=auth.require_admin(a.file_access))
app.add_url_rule('/connections', view_func=auth.require_admin(a.connections))
app.add_url_rule('/mylinks', view_func=auth.require_secret(auth.mylinks))
app.add_url_rule('/api/file_access_timeline', view_func=auth.require_admin(a.file_access_timeline), methods=['GET'])

@app.route('/api/recent_connections', methods=['GET'])
@auth.require_admin
def api_recent_connections():
    rows = a.return_file_access()
    connections = [
        {
            'timestamp': row[0].strftime('%d.%m.%Y %H:%M:%S'),
            'full_path': row[1],
            'filesize': row[2],
            'filesize_human': human_readable_size(row[2]),
            'mime_typ': row[3],
            'location': row[4],
            'user_agent': row[5],
            'device_id': row[6],
            'cached': row[7],
            'city': row[8],
            'country': row[9],
            'lat': row[10],
            'lon': row[11],
        }
        for row in rows
    ]
    return jsonify(connections)

app.add_url_rule('/remove_secret', view_func=auth.remove_secret, methods=['POST'])
app.add_url_rule('/remove_token', view_func=auth.remove_token, methods=['POST'])
app.add_url_rule('/searchcommand', view_func=search.searchcommand, methods=['POST'])

app.add_url_rule('/admin/folder_secret_config_editor', view_func=auth.require_admin(fsce.folder_secret_config_editor), methods=['GET', 'POST'])
app.add_url_rule('/admin/folder_secret_config_editor/data', view_func=auth.require_admin(auth.load_folder_config))
app.add_url_rule('/admin/folder_secret_config_editor/action', view_func=auth.require_admin(fsce.folder_secret_config_action), methods=['POST'])

app.add_url_rule('/admin/fileindex_analyzer', view_func=auth.require_admin(fia.fileindex_analyzer))
app.add_url_rule('/admin/fileindex_analyzer/query', view_func=auth.require_admin(fia.fileindex_analyzer_query), methods=['POST'])
app.add_url_rule('/admin/fileindex_analyzer/folders', view_func=auth.require_admin(fia.fileindex_analyzer_folders))

app.add_url_rule('/admin/fileindex_browser', view_func=auth.require_admin(fib.fileindex_browser))
app.add_url_rule('/admin/fileindex_browser/data', view_func=auth.require_admin(fib.fileindex_browser_data))

app.add_url_rule('/admin/fileaccesslog_browser', view_func=auth.require_admin(falb.fileaccesslog_browser))
app.add_url_rule('/admin/fileaccesslog_browser/data', view_func=auth.require_admin(falb.fileaccesslog_browser_data))

app.add_url_rule('/admin/searchlog_browser', view_func=auth.require_admin(slb.searchlog_browser))
app.add_url_rule('/admin/searchlog_browser/data', view_func=auth.require_admin(slb.searchlog_browser_data))

@app.route('/admin/cache_stats')
@auth.require_admin
def cache_stats():
    """Admin page: filecache statistics (read-only)."""
    cfg = auth.return_app_config()
    cache_configs = [
        ('Audio',      str(CACHE_DIRS['audio']),      int(cfg['filecache_size_limit_audio']  * 1024**3)),
        ('Image',      str(CACHE_DIRS['image']),      int(cfg['filecache_size_limit_image']  * 1024**3)),
        ('Image Full', str(CACHE_DIRS['image_full']), int(cfg.get('filecache_size_limit_image_full', cfg['filecache_size_limit_image']) * 1024**3)),
        ('Video',      str(CACHE_DIRS['video']),      int(cfg['filecache_size_limit_video']  * 1024**3)),
        ('Other',      str(CACHE_DIRS['other']),      int(cfg['filecache_size_limit_other']  * 1024**3)),
    ]
    stats = ca.collect_all_cache_stats(cache_configs)
    total_disk = sum(s['disk_usage_bytes'] or 0 for s in stats)
    total_limit = sum(s['size_limit_bytes'] for s in stats)
    return render_template(
        'cache_stats.html',
        stats=stats,
        total_disk_human=ca.human_bytes(total_disk),
        total_limit_human=ca.human_bytes(total_limit),
        total_pct=round(min(total_disk / total_limit * 100, 100), 1) if total_limit else 0,
        title_short=cfg.get('TITLE_SHORT', ''),
        title_long=cfg.get('TITLE_LONG', ''),
        admin_enabled=auth.is_admin(),
    )

@app.route('/api/livestream/status', methods=['GET'])
@auth.require_secret
def livestream_status():
    status_url = auth.return_app_config().get('LIVESTREAM_STATUS_URL')
    result = {"audio_live": False, "live": False}
    if not status_url:
        reply = jsonify(result)
        reply.headers['Cache-Control'] = 'no-store'
        return reply
    try:
        with urllib.request.urlopen(status_url, timeout=5) as response:
            if response.status != 200:
                raise ValueError(f"Status endpoint returned {response.status}")
            payload = response.read()
        parsed = json.loads(payload.decode('utf-8'))
        result["audio_live"] = bool(parsed.get("audio_live", False))
        result["live"] = bool(parsed.get("live", False))
    except Exception as err:
        app.logger.warning("Livestream status proxy failed: %s", err)

    reply = jsonify(result)
    reply.headers['Cache-Control'] = 'no-store'
    return reply

# Grab the HOST_RULE environment variable
host_rule = os.getenv("HOST_RULE", "")
# Use a regex to extract domain names between backticks in patterns like Host(`something`)
pattern = r"Host\(`([^`]+)`\)"
allowed_domains = re.findall(pattern, host_rule)


@lru_cache(maxsize=10)
def get_cached_image(size):
    dimensions = tuple(map(int, size.split('-')[1].split('x')))
    original_logo_path = CUSTOM_LOGO_DIR / 'logoB.png'

    with Image.open(original_logo_path) as img:
        img = img.convert("RGBA")

        orig_width, orig_height = img.size

        if dimensions[0] >= orig_width and dimensions[1] >= orig_height:
            resized_img = img
        else:
            resized_img = img.copy()
            resized_img.thumbnail(dimensions, Image.LANCZOS)

        img_byte_arr = io.BytesIO()
        resized_img.save(img_byte_arr, format='PNG')
        return img_byte_arr.getvalue()

def check_path(access_path: str) -> Path:
    """
    Take an absolute access_path, then ensure it lives inside BASE_DIR.
    Raises ValueError or PermissionError on failure.
    """
    p = Path(access_path)
    if not p.is_absolute():
        raise ValueError(f"Path {access_path} is not a valid absolute path")

    # Resolve symlinks & eliminate “..” components
    candidate = p.resolve()
    base = Path(BASE_DIR).resolve()

    try:
        # Will raise ValueError if candidate is not under base
        candidate.relative_to(base)
    except ValueError:
        raise PermissionError(f"Access to {access_path} is forbidden")

    return candidate

def list_directory_contents(directory, subpath):
    """
    List only the immediate contents of the given directory.
    Also, if a "Transkription" subfolder exists, check for matching .md files for music files.
    Skip folders that start with a dot.
    """
    directories = []
    files = []
    folder_config = auth.return_folder_config()
    transcription_dir = os.path.join(directory, "Transkription")
    transcription_exists = os.path.isdir(transcription_dir)

    direct_directories = []
    for item in folder_config:
        for folder in item['folders']:
            direct_directories.append(folder['foldername'])

    # Load file type config from app_config.
    _cfg = auth.return_app_config()
    _ft = _cfg.get('file_types', {})
    music_exts = tuple(_ft.get('music', ['.mp3']))
    image_exts = tuple(_ft.get('image', ['.jpg', '.jpeg', '.png', '.gif', '.bmp']))
    blocked_filenames = _cfg.get('blocked_filenames', [
        'Thumbs.db', '*.mrk', '*.md', '*.arw', '*.cr2', '*.lrf',
        '*.mov', '*.mp4', '*.avi', '*.mkv'
    ])


    try:
        with os.scandir(directory) as it:
            # Sorting by name if required.
            for entry in sorted(it, key=lambda e: e.name):
                # Skip hidden files and directories.
                if entry.name.startswith('.'):
                    continue
                
                # Skip blocked_filenames using fnmatch for wildcards
                if any(fnmatch.fnmatch(entry.name.lower(), pattern.lower()) for pattern in blocked_filenames):
                    continue

                if entry.is_dir(follow_symlinks=False):
                    # skip system/hidden helper folders
                    if entry.name in ["Transkription", "@eaDir", ".app", "#recycle"]:
                        continue
                    rel_path = os.path.join(subpath, entry.name) if subpath else entry.name
                    
                    # check if path is inside a direct directory --> shareable
                    if subpath.split('/')[0] in direct_directories:
                        allow_share = True
                    else:
                        allow_share = False
                    
                    # build directory entry
                    directories.append({'name': entry.name, 'path': rel_path.replace(os.sep, '/'), 'share': allow_share})

                elif entry.is_file(follow_symlinks=False):
                    lower_name = entry.name.lower()

                    # implement file type filtering here !!!
                    #if lower_name.endswith(music_exts) or lower_name.endswith(image_exts):
                    rel_path = os.path.join(subpath, entry.name) if subpath else entry.name
                    if lower_name.endswith(music_exts):
                        file_type = 'music'
                    elif lower_name.endswith(image_exts):
                        file_type = 'image'
                    else:
                        file_type = 'other'
                    
                    # build file entry
                    file_entry = {'name': entry.name, 'path': rel_path.replace(os.sep, '/'), 'file_type': file_type}
                    
                    # Only check for transcription if it's a audio file.
                    if file_type == 'music' and transcription_exists:
                        base_name = os.path.splitext(entry.name)[0]
                        transcript_filename = base_name + '.md'
                        transcript_path = os.path.join(transcription_dir, transcript_filename)
                        if os.path.isfile(transcript_path):
                            file_entry['has_transcript'] = True
                            transcript_rel_path = os.path.join(subpath, "Transkription", transcript_filename) if subpath else os.path.join("Transkription", transcript_filename)
                            file_entry['transcript_url'] = '/transcript/' + transcript_rel_path.replace(os.sep, '/')
                        else:
                            file_entry['has_transcript'] = False
                    else:
                        file_entry['has_transcript'] = False
                    files.append(file_entry)
    except PermissionError:
        pass

    return directories, files


def _order_gallery_files(files):
    """Order a directory's files for display, best-effort.

    Images are ordered by EXIF capture time (read from the file index), falling
    back to filename when no capture time is known — either the folder hasn't
    been reindexed yet or the image carries no EXIF. Audio and other files keep
    filename order. Images and non-images render in separate sections on the
    client, so the order between the two groups is irrelevant; only the order
    within each group matters. Timed images sort chronologically and untimed
    ones follow by filename.
    """
    images = [f for f in files if f.get('file_type') == 'image']
    others = [f for f in files if f.get('file_type') != 'image']

    capture_times = {}
    if images:
        try:
            db_session = db.SessionFactory()
            rows = db_session.execute(
                select(FileIndexEntry.relative_path, FileIndexEntry.capture_time)
                .where(FileIndexEntry.relative_path.in_([f['path'] for f in images]))
            ).all()
            capture_times = {
                row.relative_path: row.capture_time
                for row in rows
                if row.capture_time is not None
            }
        except Exception:
            # Index unavailable / column missing → fall back to filename order.
            capture_times = {}

    def image_sort_key(f):
        ct = capture_times.get(f['path'])
        # Timed images first (chronological); untimed images after, by filename.
        return (ct is None, ct or datetime.min, f['name'].lower())

    images.sort(key=image_sort_key)
    others.sort(key=lambda f: f['name'].lower())
    return images + others


def generate_breadcrumbs(subpath=None):
    breadcrumbs = [{'name': 'Home', 'path': ''}]
    if subpath:
        parts = subpath.split('/')
        path_accum = ""
        for part in parts:
            path_accum = f"{path_accum}/{part}" if path_accum else part
            if 'toplist' in part:
                part = part.replace('toplist', 'häufig angehört')
            breadcrumbs.append({'name': part, 'path': path_accum})
    return breadcrumbs


# ---------------------------------------------------------------------------
# Directory listing cache helpers (offline fallback)
# ---------------------------------------------------------------------------

def _dir_cache_key(base_path: str, subpath: str) -> str:
    """Stable SHA-256 key for a directory listing entry."""
    return hashlib.sha256(f"{base_path}::{subpath}".encode()).hexdigest()


def _save_dir_listing(base_path: str, subpath: str, data: dict):
    """Persist a successful directory listing to the dirlist cache."""
    try:
        cache_dirlist.set(_dir_cache_key(base_path, subpath), data)
    except Exception as e:
        app.logger.warning("Failed to cache dir listing for %s: %s", subpath, e)


def _load_dir_listing(base_path: str, subpath: str):
    """Return a previously cached directory listing, or None if not cached."""
    try:
        return cache_dirlist.get(_dir_cache_key(base_path, subpath))
    except Exception:
        return None


def _build_dir_listing_from_cache(directory: str, subpath: str):
    """
    Reconstruct a virtual directory listing by scanning the keys stored
    in all media caches whose absolute path starts with `directory`.
    Returns (directories, files) or None when nothing matches.
    Only subdirectories that have at least one cached file beneath them
    (at any depth) are included, so dead folders are not shown.
    """
    _ft = auth.return_app_config().get('file_types', {})
    music_exts = tuple(_ft.get('music', ['.mp3']))
    image_exts = tuple(_ft.get('image', ['.jpg', '.jpeg', '.png', '.gif', '.bmp']))

    prefix = directory.rstrip('/') + '/'
    dirs_found: dict[str, bool] = {}
    files_found = []
    seen_files = set()
    cached_fingerprints = set()

    for cache_obj in (cache_audio, cache_image, cache_image_full, cache_video, cache_other):
        try:
            for key in cache_obj:
                parsed_key = imageproc.parse_media_cache_key(key)
                if parsed_key is not None:
                    fingerprint, variant = parsed_key
                    if variant != 'image_small':
                        cached_fingerprints.add(fingerprint)
                    continue
                if not isinstance(key, str) or not key.startswith(prefix):
                    continue
                # Path relative to this directory
                rel = key[len(prefix):].replace('\\', '/')
                parts = [p for p in rel.split('/') if p]
                if not parts:
                    continue
                if len(parts) == 1:
                    fname = parts[0]
                    base_name, _ = os.path.splitext(fname)
                    if base_name.endswith('_small'):
                        continue  # skip thumbnail variants stored in cache_image
                    if fname in seen_files:
                        continue
                    seen_files.add(fname)
                    lower = fname.lower()
                    if lower.endswith(music_exts):
                        file_type = 'music'
                    elif lower.endswith(image_exts):
                        file_type = 'image'
                    else:
                        file_type = 'other'
                    rel_path = ((subpath + '/' + fname) if subpath else fname).replace(os.sep, '/')
                    files_found.append({
                        'name': fname,
                        'path': rel_path,
                        'file_type': file_type,
                        'has_transcript': False,
                    })
                else:
                    # parts[0] is a subdir; mark it as having cached content
                    dirs_found[parts[0]] = True
        except Exception:
            pass

    if cached_fingerprints:
        db_session = db.SessionFactory()
        fingerprint_list = list(cached_fingerprints)
        path_rows = []
        batch_size = 1000
        for offset in range(0, len(fingerprint_list), batch_size):
            batch = fingerprint_list[offset : offset + batch_size]
            path_rows.extend(
                db_session.execute(
                    select(
                        FileIndexEntry.basefolder,
                        FileIndexEntry.relative_path,
                        FileIndexEntry.filename,
                        FileIndexEntry.filetype,
                    )
                    .join(
                        FilePathFingerprint,
                        FilePathFingerprint.relative_path == FileIndexEntry.relative_path,
                    )
                    .where(FilePathFingerprint.fingerprint.in_(batch))
                ).all()
            )

        for row in path_rows:
            rel_path = (row.relative_path or '').replace('\\', '/')
            if not rel_path:
                continue

            if not subpath:
                top_level = row.basefolder or rel_path.split('/', 1)[0]
                if top_level:
                    dirs_found[top_level] = True
                continue

            rel_prefix = subpath.rstrip('/') + '/'
            if not rel_path.startswith(rel_prefix):
                continue

            remainder = rel_path[len(rel_prefix):]
            if not remainder:
                continue

            parts = [p for p in remainder.split('/') if p]
            if not parts:
                continue

            if len(parts) == 1:
                fname = parts[0]
                if fname in seen_files:
                    continue
                seen_files.add(fname)
                lower_filetype = (row.filetype or '').lower()
                if lower_filetype.endswith(music_exts):
                    file_type = 'music'
                elif lower_filetype.endswith(image_exts):
                    file_type = 'image'
                else:
                    file_type = 'other'
                files_found.append({
                    'name': fname,
                    'path': rel_path,
                    'file_type': file_type,
                    'has_transcript': False,
                })
            else:
                dirs_found[parts[0]] = True

    if not dirs_found and not files_found:
        return None

    directories = sorted(
        [
            {
                'name': dname,
                'path': ((subpath + '/' + dname) if subpath else dname).replace(os.sep, '/'),
                'share': False,
            }
            for dname, has_content in dirs_found.items()
            if has_content
        ],
        key=lambda d: d['name'],
    )
    files_found.sort(key=lambda f: f['name'])
    return directories, files_found


def _file_in_media_cache(_base_path: str, rel_path: str) -> bool:
    """Return True if rel_path is present in any media cache."""
    fingerprint = _lookup_fingerprint_by_rel_path(rel_path)
    identity_keys = []
    if fingerprint:
        identity_keys = [
            imageproc.build_media_cache_key(fingerprint, 'orig'),
            imageproc.build_media_cache_key(fingerprint, 'image_display'),
            imageproc.build_media_cache_key(fingerprint, 'image_full'),
            imageproc.build_media_cache_key(fingerprint, 'image_small'),
        ]

    for cache_obj in (cache_audio, cache_image, cache_image_full, cache_video, cache_other):
        try:
            if any(key and key in cache_obj for key in identity_keys):
                return True
        except Exception:
            pass
    return False


def _cached_dir_fallback(base_path: str, subpath: str, playfile, directory: str = ''):
    """Return a JSONified cached directory listing marked as offline, or None.

    Tries in order:
    1. Previously persisted directory listing (fast, exact).
    2. Listing reconstructed from media cache keys (works even for
       directories that were never browsed while online).
    """
    def _make_response(dirs, files):
        data = {
            'breadcrumbs': generate_breadcrumbs(subpath),
            'directories': dirs,
            'files': files,
            'folder_today': a.return_folder_today(),
            'folder_yesterday': a.return_folder_yesterday(),
            'source_offline': True,
        }
        if playfile:
            data['playfile'] = os.path.join(subpath, playfile).replace(os.sep, '/')
        return jsonify(data)

    def _mark_uncached_files(files):
        """Set broken=True on file entries whose content is not in any media cache."""
        for f in files:
            rel_path = f.get('path', '')
            if rel_path and not _file_in_media_cache(base_path, rel_path):
                f['broken'] = True

    # 1. Persisted listing
    cached = _load_dir_listing(base_path, subpath)
    if cached is not None:
        cached = dict(cached)
        cached['source_offline'] = True
        cached['folder_today'] = a.return_folder_today()
        cached['folder_yesterday'] = a.return_folder_yesterday()
        if playfile:
            cached['playfile'] = os.path.join(subpath, playfile).replace(os.sep, '/')
        # Mark subdirs that have no cached content as broken (gray, unclickable).
        if directory:
            result = _build_dir_listing_from_cache(directory, subpath)
            cached_dir_names = {d['name'] for d in result[0]} if result else set()
            for d in cached.get('directories', []):
                if d.get('name') not in cached_dir_names:
                    d['broken'] = True
        _mark_uncached_files(cached.get('files', []))
        return jsonify(cached)

    # 2. Reconstruct from media cache keys
    if directory:
        result = _build_dir_listing_from_cache(directory, subpath)
        if result is not None:
            dirs, files = result
            # Files from _build_dir_listing_from_cache are already guaranteed to
            # be in cache (they were found by iterating cache keys), so no extra
            # marking needed here.
            return _make_response(dirs, files)

    return None


def human_readable_size(num_bytes):
    """
    Convert a byte count into a human-readable string (e.g., 1.2 MB).
    """
    if num_bytes is None:
        return "-"
    try:
        num = float(num_bytes)
    except (TypeError, ValueError):
        return "-"
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    for unit in units:
        if num < 1024 or unit == units[-1]:
            return f"{num:.1f} {unit}" if num % 1 else f"{int(num)} {unit}"
        num /= 1024

@app.route('/icon/<string:size>.png')
@app.route('/icons/<string:size>.png')  # legacy path
def serve_resized_icon(size):
    cached_image_bytes = get_cached_image(size)
    response = send_file(
        io.BytesIO(cached_image_bytes),
        mimetype='image/png'
    )
    response.headers['Cache-Control'] = 'public, max-age=86400, immutable'
    return response

_CUSTOM_LOGO_MIMETYPES = {'png': 'image/png', 'svg': 'image/svg+xml'}


@app.route('/custom_logo/<string:filename>.<string:ext>')
def custom_logo(filename, ext):
    ext = ext.lower()
    if ext not in _CUSTOM_LOGO_MIMETYPES:
        abort(404)
    file_path = CUSTOM_LOGO_DIR / f"{filename}.{ext}"
    if not os.path.exists(file_path):
        abort(404)
    with open(file_path, 'rb') as file:
        image_data = file.read()

    # Create a BytesIO object using the binary image data
    image_io = io.BytesIO(image_data)
    image_io.seek(0)  # Important: reset the stream position

    response = send_file(image_io, mimetype=_CUSTOM_LOGO_MIMETYPES[ext])
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response


@app.route('/custom_style/custom.css')
def custom_style():
    if not LOCAL_THEME_PATH.is_file():
        abort(404)
    response = send_file(LOCAL_THEME_PATH, mimetype='text/css')
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response


@app.route('/sw.js')
def serve_sw():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'sw.js', mimetype='application/javascript')

@app.errorhandler(404)
@app.errorhandler(500)
def api_json_error(e):
    """Return JSON instead of HTML for errors on /api/ routes."""
    if request.path.startswith('/api/'):
        code = e.code if hasattr(e, 'code') else 500
        return jsonify({'error': str(e)}), code
    return e


# API endpoint for AJAX: returns JSON for a given directory.
@app.route('/api/path/', defaults={'subpath': ''})
@app.route('/api/path/<path:subpath>')
@auth.require_secret
def api_browse(subpath):
    try:
        return _api_browse_inner(subpath)
    except Exception as e:
        app.logger.exception("Unexpected error in api_browse for subpath=%r", subpath)
        return jsonify({'error': 'Internal server error'}), 500


def _api_browse_inner(subpath):
    toplist_categories = app_config.get('toplist_categories', None)

    if subpath == '': # root directory
        foldernames = []
        for foldername, folderpath in session['folders'].items():
            entry = {'name': foldername, 'path': foldername}
            is_broken = not _is_mount_online(folderpath)
            if is_broken:
                has_cache = _build_dir_listing_from_cache(folderpath, foldername) is not None
                if has_cache:
                    entry['offline'] = True  # navigable, served from cache
                else:
                    entry['broken'] = True   # unreachable, no cache — show grayed out
            foldernames.append(entry)

        return jsonify({
            'breadcrumbs': generate_breadcrumbs(),
            'directories': foldernames,
            'files': [],
            'folder_today': a.return_folder_today(),
            'folder_yesterday': a.return_folder_yesterday(),
            'toplist_enabled': bool(toplist_categories)
        })

    if subpath == 'heute' or subpath == 'gestern':
        foldernames = []
        folders = a.return_folder_today() if subpath == 'heute' else a.return_folder_yesterday()
        for item in folders:
            foldernames.append({'name': item['rel_path'], 'path': item['rel_path']})

        return jsonify({
            'breadcrumbs': generate_breadcrumbs(subpath),
            'directories': foldernames,
            'files': [],
            'folder_today': [],
            'folder_yesterday': []
        })
        
    if subpath.startswith('toplist'):
        foldernames = []
        files = []
        split_path = subpath.split('/')

        if len(split_path) == 1 and split_path[0] == 'toplist':
            foldernames = [
                {
                    'name': categorie,  'path': 'toplist/' + categorie
                } for categorie in toplist_categories
            ]
        elif len(split_path) > 1 and split_path[0] == 'toplist':
            files = hf.generate_top_list(split_path[1])

        return jsonify({
            'breadcrumbs': generate_breadcrumbs(subpath),
            'directories': foldernames,
            'files': files,
        })
        

    root, *relative_parts = subpath.split('/')
    base_path = session.get('folders', {}).get(root)
    if not base_path:
        app.logger.warning(f"Requested root '{root}' not found in session folders")
        return jsonify({'error': 'Directory not found'}), 404
    directory = os.path.join(base_path, *relative_parts)

    playfile = None

    # Fast path: mount is known-offline — skip all NFS calls.
    if not _is_mount_online(base_path):
        directory_norm = os.path.normpath(directory)
        fb = _cached_dir_fallback(base_path, subpath, None, directory=directory_norm)
        if fb:
            return fb
        return jsonify({'error': 'Directory not found'}), 404

    try:
        directory = _nfs_call(check_path, directory)
    except (ValueError, PermissionError) as e:
        return jsonify({'error': str(e)}), 403
    except OSError as e:
        # Genuine error → mark offline; timeout (slow link) → stay online and
        # just serve this one listing from cache.
        _mark_offline_if_broken(base_path, e)
        directory_norm = os.path.normpath(os.path.join(base_path, *relative_parts))
        fb = _cached_dir_fallback(base_path, subpath, None, directory=directory_norm)
        if fb:
            return fb
        return jsonify({'error': 'Directory not found'}), 404

    try:
        # Check if the constructed directory exists.
        if not _nfs_call(os.path.isdir, directory):
            if not _nfs_call(os.path.isfile, directory):
                # Neither dir nor file — source may have gone offline.
                fb = _cached_dir_fallback(base_path, subpath, None, directory=str(directory))
                if fb:
                    return fb
            # Assume the last segment is a filename; remove it.
            if relative_parts:
                playfile = relative_parts.pop()  # Get the filename.
                directory = os.path.join(base_path, *relative_parts)
                # Rebuild subpath to reflect the directory (without the file).
                subpath = '/'.join([root] + relative_parts)
            # If the parent directory still doesn't exist, try cache then error.
            if not _nfs_call(os.path.isdir, directory):
                fb = _cached_dir_fallback(base_path, subpath, playfile, directory=str(directory))
                if fb:
                    return fb
                return jsonify({'error': 'Directory not found'}), 404
    except OSError as e:
        _mark_offline_if_broken(base_path, e)
        directory_norm = os.path.normpath(os.path.join(base_path, *relative_parts))
        fb = _cached_dir_fallback(base_path, subpath, playfile, directory=directory_norm)
        if fb:
            return fb
        return jsonify({'error': 'Directory not available'}), 503

    try:
        directories, files = _nfs_call(list_directory_contents, directory, subpath)
    except OSError as e:
        # Genuine error → offline; timeout (slow scandir) → stay online, cache-serve.
        _mark_offline_if_broken(base_path, e)
        fb = _cached_dir_fallback(base_path, subpath, playfile, directory=str(directory))
        if fb:
            return fb
        return jsonify({'error': 'Directory not available'}), 503

    # If the scan returned nothing, check whether the mount point itself is
    # accessible. An empty-but-reachable directory is just empty — don't fall
    # back to cache. Only fall back if the parent mount root is inaccessible
    # (scandir raises OSError or the root itself is unreadable).
    if not directories and not files:
        try:
            _nfs_call(os.stat, directory)
            mount_root = os.path.join(base_path)
            _nfs_call(os.stat, mount_root)
            root_accessible = _nfs_call(_has_any_entries, mount_root)
        except OSError:
            root_accessible = False
        if not root_accessible:
            fb = _cached_dir_fallback(base_path, subpath, playfile, directory=str(directory))
            if fb:
                return fb

    files = _order_gallery_files(files)

    breadcrumbs = generate_breadcrumbs(subpath)

    response = {
        'breadcrumbs': breadcrumbs,
        'directories': directories,
        'files': files,
        'folder_today': a.return_folder_today(),
        'folder_yesterday': a.return_folder_yesterday()
    }
    
    # If a filename was selected include it.
    if playfile:
        response['playfile'] = os.path.join(subpath, playfile).replace(os.sep, '/')

    # Persist successful listing for offline fallback (only when non-empty).
    if directories or files:
        _save_dir_listing(base_path, subpath, response)

    return jsonify(response)


def _populate_cache_from_file(cache_obj, cache_key, source_path):
    """Copy one NFS-backed source file into a local diskcache."""
    with open(source_path, 'rb') as source:
        cache_obj.set(cache_key, source, read=True)


def _populate_image_caches(source_path, display_key, small_key):
    """Create the local display + small image variants.

    The full-size original is deliberately NOT cached here: it is only stored
    in cache_image_full when a client actually downloads it (see the download
    branch in serve_file). This keeps preview generation from pulling whole
    originals into cache just to produce a thumbnail.
    """
    variants = imageproc.generate_image_variants(source_path)
    cache_image.set(display_key, io.BytesIO(variants['image_display']), read=True)
    cache_image.set(small_key, io.BytesIO(variants['image_small']), read=True)


def _build_file_fingerprint(source_path, file_stat):
    """Build a fingerprint inside the bounded NFS executor."""
    return imageproc.build_file_fingerprint(source_path, stat_result=file_stat)


def _serve_from_media_cache(fp_str, subpath, as_attachment, thumbnail=False, full_image=False):
    """Try to serve a file from the media cache. Returns a Response or None."""
    _mime_fb, _ = mimetypes.guess_type(fp_str)
    _mime_fb = _mime_fb or 'application/octet-stream'
    fingerprint = _lookup_fingerprint_by_rel_path(subpath)
    download_response = as_attachment or full_image
    if _mime_fb.startswith('audio/'):
        _fb_cache = cache_audio
        primary_key = imageproc.build_media_cache_key(fingerprint, 'orig')
    elif _mime_fb.startswith('image/'):
        if download_response:
            _fb_cache = cache_image_full
            primary_key = imageproc.build_media_cache_key(fingerprint, 'image_full')
        else:
            _fb_cache = cache_image
            variant = 'image_small' if thumbnail else 'image_display'
            primary_key = imageproc.build_media_cache_key(fingerprint, variant)
    elif _mime_fb.startswith('video/'):
        _fb_cache = cache_video
        primary_key = imageproc.build_media_cache_key(fingerprint, 'orig')
    else:
        _fb_cache = cache_other
        primary_key = imageproc.build_media_cache_key(fingerprint, 'orig')
    try:
        _fb_path, _cache_key = _read_cache_entry(_fb_cache, primary_key)
        _fb_cache.touch(_cache_key)
        _trigger_micro_cleanup(_fb_cache)
        app.logger.info("Serving %s from cache (source offline)", subpath)
        _fb_resp = send_file(
            _fb_path, mimetype=_mime_fb, conditional=True,
            as_attachment=download_response,
            download_name=os.path.basename(fp_str) if download_response else None,
        )
        _fb_resp.headers['Content-Disposition'] = 'attachment' if download_response else 'inline'
        _fb_resp.headers['Cache-Control'] = 'public, max-age=86400'
        return _fb_resp
    except KeyError:
        return None


# ---------------------------------------------------------------------------
# Preview worker API
# ---------------------------------------------------------------------------
# A standalone worker running at the site where the original files live (fast
# local disk) pulls the list of images lacking previews, generates the display
# + small variants locally, and uploads them back. This avoids transferring
# full-size originals over a slow link just to produce thumbnails.
# Image extension allowlist and the upload size cap live in config.


def _require_preview_api_key(f):
    """Guard machine endpoints with a constant-time check of PREVIEW_API_KEY."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        expected = auth.PREVIEW_API_KEY
        provided = request.headers.get('X-Preview-Api-Key', '')
        if not expected:
            return jsonify({'error': 'preview API disabled'}), 503
        if not provided or not hmac.compare_digest(provided, expected):
            return jsonify({'error': 'unauthorized'}), 401
        return f(*args, **kwargs)
    return wrapper


@app.route('/api/previews/missing', methods=['GET'])
@_require_preview_api_key
def api_previews_missing():
    """List indexed images that do not yet have a cached display preview.

    Query params:
      basefolder  exact match on files.basefolder; repeatable, so a worker that
                  serves several shares at one location fetches them in one sweep
      since        ISO date; only files with performance_date >= since (optional)
      include      'unmapped' restricts to files with no fingerprint mapping yet
      limit        page size (default 200, capped at 1000)
      cursor       keyset cursor on files.id (default 0)
    """
    try:
        limit = int(request.args.get('limit', 200))
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, 1000))

    try:
        cursor = int(request.args.get('cursor', 0))
    except (TypeError, ValueError):
        cursor = 0

    basefolders = _requested_basefolders()
    include = (request.args.get('include') or '').strip().lower()
    since_raw = (request.args.get('since') or '').strip()

    db_session = db.SessionFactory()
    stmt = (
        select(
            FileIndexEntry.id,
            FileIndexEntry.relative_path,
            FileIndexEntry.basefolder,
            FileIndexEntry.filename,
            FilePathFingerprint.fingerprint,
        )
        .select_from(FileIndexEntry)
        .outerjoin(
            FilePathFingerprint,
            FilePathFingerprint.relative_path == FileIndexEntry.relative_path,
        )
        .where(FileIndexEntry.filetype.in_(config.IMAGE_FILETYPES))
        .where(FileIndexEntry.id > cursor)
        .order_by(FileIndexEntry.id)
        .limit(limit)
    )
    if basefolders:
        stmt = stmt.where(FileIndexEntry.basefolder.in_(basefolders))
    if include == 'unmapped':
        stmt = stmt.where(FilePathFingerprint.fingerprint.is_(None))
    if since_raw:
        try:
            since_date = date.fromisoformat(since_raw)
            stmt = stmt.where(FileIndexEntry.performance_date >= since_date)
        except ValueError:
            return jsonify({'error': 'invalid since date (expected YYYY-MM-DD)'}), 400

    rows = db_session.execute(stmt).all()

    items = []
    next_cursor = cursor
    for row_id, rel_path, row_basefolder, filename, fingerprint in rows:
        next_cursor = row_id
        if fingerprint:
            display_key = imageproc.build_media_cache_key(fingerprint, 'image_display')
            if display_key in cache_image:
                continue  # preview already cached
        items.append({
            'rel_path': rel_path,
            'basefolder': row_basefolder,
            'filename': filename,
            'fingerprint': fingerprint,
        })

    # When fewer rows than the page size came back, the sweep is exhausted.
    exhausted = len(rows) < limit
    return jsonify({
        'items': items,
        'count': len(items),
        'next_cursor': None if exhausted else next_cursor,
    })


@app.route('/api/previews/upload', methods=['POST'])
@_require_preview_api_key
def api_previews_upload():
    """Store worker-generated preview variants in cache_image, keyed by the
    worker-computed fingerprint, and record the path -> fingerprint mapping."""
    rel_path = (request.form.get('rel_path') or '').strip()
    fingerprint = (request.form.get('fingerprint') or '').strip()
    display = request.files.get('image_display')
    small = request.files.get('image_small')

    if not rel_path or not fingerprint:
        return jsonify({'error': 'rel_path and fingerprint are required'}), 400
    if not fingerprint.startswith(config.FINGERPRINT_VERSION + ':'):
        return jsonify({'error': 'unexpected fingerprint format'}), 400
    if display is None or small is None:
        return jsonify({'error': 'both image_display and image_small parts are required'}), 400

    # Read the uploaded bytes with a size guard and a minimal JPEG sniff.
    blobs = {}
    for variant, part in (('image_display', display), ('image_small', small)):
        data = part.read(config.PREVIEW_UPLOAD_MAX_BYTES + 1)
        if len(data) > config.PREVIEW_UPLOAD_MAX_BYTES:
            return jsonify({'error': f'{variant} exceeds size limit'}), 413
        if not data[:2] == b'\xff\xd8':
            return jsonify({'error': f'{variant} is not a JPEG'}), 400
        blobs[variant] = data

    # Defense in depth: only accept previews for paths we actually index.
    db_session = db.SessionFactory()
    known = db_session.execute(
        select(FileIndexEntry.id)
        .where(FileIndexEntry.relative_path == rel_path)
        .limit(1)
    ).scalar_one_or_none()
    if known is None:
        return jsonify({'error': 'unknown rel_path'}), 404

    display_key = imageproc.build_media_cache_key(fingerprint, 'image_display')
    small_key = imageproc.build_media_cache_key(fingerprint, 'image_small')
    cache_image.set(display_key, io.BytesIO(blobs['image_display']), read=True)
    cache_image.set(small_key, io.BytesIO(blobs['image_small']), read=True)
    _upsert_fingerprint_for_rel_path(rel_path, fingerprint)
    _trigger_micro_cleanup(cache_image)

    return jsonify({
        'status': 'ok',
        'display_key': display_key,
        'small_key': small_key,
    })


# --- Index worker API ---------------------------------------------------------
# The three columns the indexer must open a file to fill — fingerprint, mtime and
# capture_time — are the only expensive part of an index run. Over a slow remote
# mount an open costs ~20-70x a stat, so a full pass reads every original just to
# derive metadata that a machine at the storage site can compute locally in a
# fraction of the time. These endpoints let such a worker push those three values
# back, after which the indexer's mtime reuse gate skips the open entirely.
#
# Multi-site safe: every endpoint is scoped by basefolder, and uploads only ever
# UPDATE rows that already exist. A worker that can see one location cannot
# create, delete, or disturb rows belonging to another.

_INDEX_UPLOAD_MAX_ROWS = 1000
_INDEX_PROBE_MAX_PATHS = 50
_FINGERPRINT_HEX_LEN = 64  # sha256


def _requested_basefolders() -> list[str]:
    """Repeatable ?basefolder= filter. Empty list means 'no filter'."""
    return [b.strip() for b in request.args.getlist('basefolder') if b and b.strip()]


def _valid_fingerprint(value: object) -> bool:
    """Accept only a current-version fingerprint of the exact expected shape.

    The server cannot verify a fingerprint without reading the file — which is
    the very cost this API exists to avoid — so shape is all we can enforce.
    """
    if not isinstance(value, str):
        return False
    prefix = config.FINGERPRINT_VERSION + ':'
    if not value.startswith(prefix):
        return False
    digest = value[len(prefix):]
    if len(digest) != _FINGERPRINT_HEX_LEN:
        return False
    return all(c in '0123456789abcdef' for c in digest)


def _resolve_indexed_path(rel_path: str) -> str | None:
    """Map an index rel_path to a real file path via the folder config.

    Mirrors `root, *parts = rel_path.split('/')` used elsewhere. Returns None if
    the basefolder is unknown or the result escapes its configured root.
    """
    if not rel_path:
        return None
    root, *parts = rel_path.split('/')
    if not parts:
        return None
    paths = {}
    for item in auth.return_folder_config():
        for folder in item.get('folders', []):
            paths[folder['foldername']] = folder['folderpath']
    base = paths.get(root)
    if not base:
        return None
    full = os.path.realpath(os.path.join(base, *parts))
    if not full.startswith(os.path.realpath(base) + os.sep):
        return None
    return full


@app.route('/api/index/status', methods=['GET'])
@_require_preview_api_key
def api_index_status():
    """Per-basefolder coverage of the worker-suppliable columns.

    Lets an operator see, across several storage locations, how much of the index
    still needs a fingerprint before the next `update_fileindex.py` run can skip
    reading originals.
    """
    current = config.FINGERPRINT_VERSION + ':'
    db_session = db.SessionFactory()
    stmt = (
        select(
            FileIndexEntry.basefolder,
            func.count().label('total'),
            func.count(FileIndexEntry.mtime).label('have_mtime'),
            func.count(FileIndexEntry.capture_time).label('have_capture_time'),
            func.sum(
                case((FileIndexEntry.fingerprint.like(current + '%'), 1), else_=0)
            ).label('have_fingerprint'),
        )
        .group_by(FileIndexEntry.basefolder)
        .order_by(FileIndexEntry.basefolder)
    )
    basefolders = _requested_basefolders()
    if basefolders:
        stmt = stmt.where(FileIndexEntry.basefolder.in_(basefolders))

    rows = db_session.execute(stmt).all()
    out = []
    for row in rows:
        total = int(row.total or 0)
        have_fp = int(row.have_fingerprint or 0)
        out.append({
            'basefolder': row.basefolder,
            'total': total,
            'have_fingerprint': have_fp,
            'have_mtime': int(row.have_mtime or 0),
            'have_capture_time': int(row.have_capture_time or 0),
            'stale': total - have_fp,
            'pct_complete': round(100.0 * have_fp / total, 1) if total else 0.0,
        })
    return jsonify({'basefolders': out, 'fingerprint_version': config.FINGERPRINT_VERSION})


@app.route('/api/index/stale', methods=['GET'])
@_require_preview_api_key
def api_index_stale():
    """List indexed files whose fingerprint/mtime the worker should compute.

    A row is stale when it has no fingerprint, carries one from an older
    algorithm version, or is missing the mtime the reuse gate compares against.

    Query params:
      basefolder  exact match on files.basefolder; repeatable (optional)
      limit       page size (default 500, capped at 1000)
      cursor      keyset cursor on files.id (default 0)
    """
    try:
        limit = int(request.args.get('limit', 500))
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, _INDEX_UPLOAD_MAX_ROWS))

    try:
        cursor = int(request.args.get('cursor', 0))
    except (TypeError, ValueError):
        cursor = 0

    current = config.FINGERPRINT_VERSION + ':'
    db_session = db.SessionFactory()
    stmt = (
        select(
            FileIndexEntry.id,
            FileIndexEntry.relative_path,
            FileIndexEntry.basefolder,
            FileIndexEntry.filename,
            FileIndexEntry.filetype,
        )
        .where(FileIndexEntry.id > cursor)
        .where(
            or_(
                FileIndexEntry.fingerprint.is_(None),
                not_(FileIndexEntry.fingerprint.like(current + '%')),
                FileIndexEntry.mtime.is_(None),
            )
        )
        .order_by(FileIndexEntry.id)
        .limit(limit)
    )
    basefolders = _requested_basefolders()
    if basefolders:
        stmt = stmt.where(FileIndexEntry.basefolder.in_(basefolders))

    rows = db_session.execute(stmt).all()
    items = [
        {
            'rel_path': row.relative_path,
            'basefolder': row.basefolder,
            'filename': row.filename,
            'filetype': row.filetype,
        }
        for row in rows
    ]
    next_cursor = rows[-1].id if rows else cursor
    return jsonify({
        'items': items,
        'count': len(items),
        'next_cursor': None if len(rows) < limit else next_cursor,
    })


@app.route('/api/index/upload', methods=['POST'])
@_require_preview_api_key
def api_index_upload():
    """Accept worker-computed fingerprint / mtime / capture_time for known files.

    Body: {"rows": [{"rel_path", "filename", "fingerprint", "mtime",
                     "capture_time"|null}, ...]}

    UPDATE-only by design: a row that is not already indexed is reported back as
    unknown rather than inserted, because the path-derived columns (basefolder,
    category, titel, performance_date) are the indexer's job and a half-populated
    row would pollute search and browse.

    capture_time must be supplied for every row — including explicit null. The
    indexer's reuse gate reads it straight back out of the row it skips, so a
    missing value would be silently persisted as "this image has no EXIF".
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'JSON object body required'}), 400
    rows = payload.get('rows')
    if not isinstance(rows, list) or not rows:
        return jsonify({'error': 'rows must be a non-empty list'}), 400
    if len(rows) > _INDEX_UPLOAD_MAX_ROWS:
        return jsonify({'error': f'at most {_INDEX_UPLOAD_MAX_ROWS} rows per request'}), 413

    parsed = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            return jsonify({'error': f'row {i} is not an object'}), 400
        rel_path = (row.get('rel_path') or '').strip()
        filename = (row.get('filename') or '').strip()
        fingerprint = row.get('fingerprint')
        if not rel_path or not filename:
            return jsonify({'error': f'row {i}: rel_path and filename are required'}), 400
        if not _valid_fingerprint(fingerprint):
            return jsonify({'error': f'row {i}: unexpected fingerprint format'}), 400

        mtime = row.get('mtime')
        if not isinstance(mtime, (int, float)) or isinstance(mtime, bool):
            return jsonify({'error': f'row {i}: mtime must be a number'}), 400
        mtime = float(mtime)
        if not (mtime > 0) or mtime != mtime or mtime in (float('inf'), float('-inf')):
            return jsonify({'error': f'row {i}: mtime out of range'}), 400

        if 'capture_time' not in row:
            return jsonify({'error': f'row {i}: capture_time required (use null if none)'}), 400
        raw_ct = row.get('capture_time')
        capture_time = None
        if raw_ct is not None:
            try:
                capture_time = datetime.fromisoformat(str(raw_ct))
            except ValueError:
                return jsonify({'error': f'row {i}: capture_time must be ISO-8601 or null'}), 400
            if capture_time.tzinfo is not None:
                capture_time = capture_time.replace(tzinfo=None)

        parsed.append({
            'b_rel': rel_path,
            'b_fn': filename,
            'b_fp': fingerprint,
            'b_mtime': mtime,
            'b_capture': capture_time,
        })

    db_session = db.SessionFactory()
    try:
        # Which of these does the index actually know? Anything else is reported
        # back rather than created.
        rel_paths = [p['b_rel'] for p in parsed]
        known = {
            (r.relative_path, r.filename)
            for r in db_session.execute(
                select(FileIndexEntry.relative_path, FileIndexEntry.filename)
                .where(FileIndexEntry.relative_path.in_(rel_paths))
            ).all()
        }
        applicable = [p for p in parsed if (p['b_rel'], p['b_fn']) in known]
        unknown = [p['b_rel'] for p in parsed if (p['b_rel'], p['b_fn']) not in known]

        if applicable:
            # Update through the Core table, not the mapped class: passing a list
            # of parameter dicts to a mapped UPDATE routes into ORM bulk-update-
            # by-primary-key, which demands an `id` per row. We key on
            # (relative_path, filename) instead, so keep this a plain executemany.
            files_table = FileIndexEntry.__table__
            db_session.execute(
                sa_update(files_table)
                .where(files_table.c.relative_path == bindparam('b_rel'))
                .where(files_table.c.filename == bindparam('b_fn'))
                .values(
                    fingerprint=bindparam('b_fp'),
                    mtime=bindparam('b_mtime'),
                    capture_time=bindparam('b_capture'),
                ),
                applicable,
            )

            # Keep the path -> fingerprint fallback coherent with the index, so a
            # thumbnail resolves even before the next indexer pass commits.
            now = datetime.now().astimezone()
            fp_stmt = pg_insert(FilePathFingerprint).values([
                {'relative_path': p['b_rel'], 'fingerprint': p['b_fp'], 'updated_at': now}
                for p in applicable
            ])
            db_session.execute(
                fp_stmt.on_conflict_do_update(
                    index_elements=[FilePathFingerprint.relative_path],
                    set_={
                        'fingerprint': fp_stmt.excluded.fingerprint,
                        'updated_at': fp_stmt.excluded.updated_at,
                    },
                )
            )
        db_session.commit()
    except Exception as exc:
        db_session.rollback()
        app.logger.error(f"index upload failed: {exc}")
        return jsonify({'error': 'index upload failed'}), 500

    return jsonify({
        'status': 'ok',
        'updated': len(applicable),
        'unknown': len(unknown),
        'unknown_paths': unknown[:20],
    })


@app.route('/api/index/mtime_probe', methods=['POST'])
@_require_preview_api_key
def api_index_mtime_probe():
    """Compare worker-observed mtimes against what the app sees on its own mount.

    The indexer's reuse gate compares stored mtime to `entry.stat().st_mtime` with
    exact float equality. If the worker's filesystem reports even a slightly
    different value, the gate never fires and the whole upload silently buys
    nothing. This endpoint makes that failure visible before it is relied upon.

    Body: {"paths": [{"rel_path": "...", "mtime": 1234.5}, ...]}  (max 50)
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'JSON object body required'}), 400
    paths = payload.get('paths')
    if not isinstance(paths, list) or not paths:
        return jsonify({'error': 'paths must be a non-empty list'}), 400
    if len(paths) > _INDEX_PROBE_MAX_PATHS:
        return jsonify({'error': f'at most {_INDEX_PROBE_MAX_PATHS} paths per probe'}), 413

    results = []
    matches = 0
    for entry in paths:
        if not isinstance(entry, dict):
            return jsonify({'error': 'each path entry must be an object'}), 400
        rel_path = (entry.get('rel_path') or '').strip()
        worker_mtime = entry.get('mtime')
        if not rel_path or not isinstance(worker_mtime, (int, float)) or isinstance(worker_mtime, bool):
            return jsonify({'error': 'each entry needs rel_path and numeric mtime'}), 400

        full = _resolve_indexed_path(rel_path)
        record = {'rel_path': rel_path, 'worker_mtime': float(worker_mtime)}
        if not full:
            record.update({'status': 'unresolved'})
        else:
            try:
                server_mtime = os.stat(full).st_mtime
            except OSError as exc:
                record.update({'status': 'stat_failed', 'detail': str(exc)})
            else:
                equal = server_mtime == float(worker_mtime)
                matches += 1 if equal else 0
                record.update({
                    'status': 'match' if equal else 'mismatch',
                    'server_mtime': server_mtime,
                    'delta': server_mtime - float(worker_mtime),
                })
        results.append(record)

    checked = sum(1 for r in results if r['status'] in ('match', 'mismatch'))
    return jsonify({
        'checked': checked,
        'matches': matches,
        'mismatches': checked - matches,
        'gate_would_fire': checked > 0 and matches == checked,
        'results': results,
    })


@app.route("/media/<path:subpath>")
@auth.require_secret
def serve_file(subpath):
    # 1) Locate the real file on disk
    root, *relative_parts = subpath.split('/')

    dltoken = request.args.get('dltoken')
    token_payload = None
    if dltoken:
        as_attachment = True
        try:
            token_payload = auth.decode_token(dltoken)
            full_path = token_payload['filename']
        except Exception as e:
            app.logger.warning(f"Invalid dltoken: {e}")
            return jsonify({'Unauthorized': 'Invalid token'}), 403
    else:
        as_attachment = False
        base_path = session['folders'].get(root)
        full_path = os.path.join(base_path or '', *relative_parts)

    # Fast path: mount is known-offline — skip filesystem calls, serve from cache.
    _serve_base = base_path if not dltoken else os.path.dirname(full_path)
    thumbnail = request.args.get('thumbnail') == 'true'
    full_image = request.args.get('download') == 'true'

    # Thumbnail fast path: thumbnails are served ONLY from the content-addressed
    # cache — a miss returns 204 and the client shows its placeholder. When the
    # file index already knows the fingerprint, answer straight from cache with no
    # filesystem access at all: no path check, no stat, and crucially no on-demand
    # fingerprint read of the original. Without this, opening a folder of not-yet-
    # cached images stalls while every request reads the original over NFS just to
    # build a cache key it then misses on.
    if thumbnail and not dltoken and root in session.get('folders', {}):
        # Deliberately unverified: a grid pulls hundreds of these at once, and
        # checking each against the filesystem is exactly the stall this path
        # exists to avoid. A stale thumbnail is repaired the moment someone opens
        # the file itself — see _refresh_index_fingerprint.
        indexed_fingerprint, _ = _lookup_fingerprint_in_index(subpath)
        thumb_fingerprint = (
            indexed_fingerprint
            or _lookup_fingerprint_by_rel_path(subpath)
        )
        if thumb_fingerprint:
            small_key = imageproc.build_media_cache_key(thumb_fingerprint, 'image_small')
            try:
                file_path, used_key = _read_cache_entry(cache_image, small_key)
                if used_key:
                    cache_image.touch(used_key)
                response = send_file(file_path, mimetype='image/jpeg', conditional=True)
                response.headers['Content-Disposition'] = 'inline'
                response.headers['Cache-Control'] = 'public, max-age=86400'
                return response
            except KeyError:
                pass  # not cached — fall through to the 204 below
        # No cached thumbnail and no cheaply-known fingerprint: don't read the
        # original over NFS just to build a cache key we'd miss anyway. Return 204
        # so the client shows its placeholder instantly; the full image view will
        # generate the previews on demand.
        return make_response('', 204)

    if not _is_mount_online(_serve_base or ''):
        fp_str = os.path.normpath(full_path)
        return _serve_from_media_cache(
            fp_str,
            subpath,
            as_attachment,
            thumbnail=thumbnail,
            full_image=full_image,
        ) or ("File not found", 404)

    try:
        full_path = _nfs_call(check_path, full_path)
    except (ValueError, PermissionError) as e:
        return jsonify({'Unauthorized': str(e)}), 403
    except OSError as e:
        # A *timeout* (slow link) must NOT disable the mount — that would block
        # the cache-fills that are the only way slow files get faster. A genuine
        # OSError (ESTALE/EIO/connection refused) does mean the mount is broken.
        _mark_offline_if_broken(_serve_base, e)
        fp_str = os.path.normpath(full_path)
        return _serve_from_media_cache(
            fp_str, subpath, as_attachment, thumbnail=thumbnail, full_image=full_image
        ) or ("Service temporarily unavailable", 503)

    # Canonical cache key: absolute filesystem path, share-name-independent.
    fp_str = str(full_path)

    try:
        file_stat = _nfs_call(os.stat, full_path)
    except OSError as e:
        _mark_offline_if_broken(_serve_base, e)
        return _serve_from_media_cache(
            fp_str, subpath, as_attachment, thumbnail=thumbnail, full_image=full_image
        ) or ("Service temporarily unavailable", 503)

    if not stat.S_ISREG(file_stat.st_mode):
        resp = _serve_from_media_cache(
            fp_str,
            subpath,
            as_attachment,
            thumbnail=thumbnail,
            full_image=full_image,
        )
        if resp:
            return resp
        app.logger.error(f"File not found: {full_path}")
        return "File not found", 404

    filesize = file_stat.st_size
    filename = os.path.basename(full_path)

    # 2) Prep request info
    mime, _ = mimetypes.guess_type(full_path)
    mime = mime or 'application/octet-stream'
    is_cache_request = request.headers.get('X-Cache-Request') == 'true'
    is_audio_get     = mime.startswith('audio/') and request.method == 'GET'
    ip_address = request.remote_addr
    user_agent = request.headers.get('User-Agent')
    range_header = request.headers.get('Range', '')
    req_id = request.args.get('req') or request.headers.get('X-Request-Id')
    token_device_id = token_payload.get('device_id') if token_payload else None
    device_id = token_device_id or session.get('device_id')
    if not device_id:
        app.logger.warning(f"Blocked media access without device_id: {subpath}")
        return jsonify({'Unauthorized': 'Missing device id'}), 403

    def is_range_prefetch(header, ua):
        """
        Detect tiny range requests (common Apple prefetch) so we can skip logging duplicates.
        """
        if not header:
            return False
        try:
            if not header.lower().startswith('bytes='):
                return False
            range_spec = header.split('=', 1)[1]
            start_str, end_str = range_spec.split('-', 1)
            if not start_str.isdigit() or not end_str.isdigit():
                return False
            start = int(start_str)
            end = int(end_str)
            length = end - start + 1
            if length <= 1024 and start == 0:
                return True
        except Exception:
            return False
        return False

    # Logging: log every client GET (cached or not), but skip CDN prefetches (X-Cache-Request)
    # and HEAD probes to avoid double-counting. Also skip tiny range-prefetches (e.g., Apple).
    do_log = (
        not is_cache_request    # skip if upstream CDN asked us to cache
        and request.method != 'HEAD'
        and not is_range_prefetch(range_header, user_agent)
    )

    # 3) Pick cache
    if mime.startswith('audio/'):
        cache = cache_audio
    elif mime.startswith('image/'):
        cache = cache_image
    elif mime.startswith('video/'):
        cache = cache_video
    else:
        cache = cache_other

    # Plain HEAD requests (without X-Cache-Request) should not populate the cache.
    # They are just probes and would otherwise turn the first real GET into a “cached hit”.
    if request.method == 'HEAD' and not is_cache_request:
        response = make_response('', 200)
        response.headers['Content-Type'] = mime
        response.headers['Content-Length'] = str(filesize)
        response.headers['Accept-Ranges'] = 'bytes'
        response.headers['Cache-Control'] = 'public, max-age=86400'
        return response

    # One file, not a grid: there is time to be sure the fingerprint still
    # describes what is on disk. The indexed value is reused only while the file
    # is demonstrably unchanged; otherwise the original is re-read.
    fingerprint = _lookup_fingerprint_by_rel_path(
        subpath,
        max_age=_PATH_FINGERPRINT_MAX_AGE,
    )
    if not fingerprint:
        fingerprint = _index_fingerprint_if_unchanged(subpath, file_stat)
    if not fingerprint:
        try:
            fingerprint = _nfs_call(_build_file_fingerprint, full_path, file_stat)
        except OSError as e:
            _mark_offline_if_broken(_serve_base, e)
            return _serve_from_media_cache(
                fp_str, subpath, as_attachment, thumbnail=thumbnail, full_image=full_image
            ) or ("Service temporarily unavailable", 503)
        if not fingerprint:
            return _serve_from_media_cache(
                fp_str, subpath, as_attachment, thumbnail=thumbnail, full_image=full_image
            ) or ("Service temporarily unavailable", 503)
        _upsert_fingerprint_for_rel_path(subpath, fingerprint)
        # Correct the index too, so the unverified thumbnail path stops handing
        # out the old cache key for a file we just proved has changed.
        _refresh_index_fingerprint(subpath, fingerprint)

    # 4) Image and thumbnail handling first
    if mime.startswith('image/'):
        small = thumbnail
        download = full_image
        display_key = imageproc.build_media_cache_key(fingerprint, 'image_display')
        small_key = imageproc.build_media_cache_key(fingerprint, 'image_small')
        full_key = imageproc.build_media_cache_key(fingerprint, 'image_full')
        # --- Download path: always serve original full-size file from cache_image_full ---
        if download:
            try:
                full_file_path, cache_key_used = _read_cache_entry(cache_image_full, full_key)
                cached_hit = True
                touch_key = cache_key_used
                # Keep access_time fresh so downloads also count as active use for LRU eviction.
                if touch_key:
                    cache_image_full.touch(touch_key)
            except KeyError:
                cached_hit = False
                try:
                    _nfs_call(
                        _populate_cache_from_file,
                        cache_image_full,
                        full_key,
                        full_path,
                        timeout=_FS_CACHE_FILL_TIMEOUT,
                    )
                    with cache_image_full.read(full_key) as reader:
                        full_file_path = reader.name
                except Exception as e:
                    # Slow-link timeout → leave mount online (a slow download is
                    # not a broken mount); genuine OSError → mark offline.
                    _mark_offline_if_broken(_serve_base, e)
                    app.logger.error(f"Full-size image cache fill failed for {subpath}: {e}")
                    abort(503, description="Service temporarily unavailable - cache population failed")

            response = send_file(
                full_file_path,
                mimetype=mime,
                as_attachment=True,
                download_name=os.path.basename(fp_str)
            )
            response.headers['Cache-Control'] = 'public, max-age=86400'
            if do_log:
                if not _is_duplicate_request(req_id):
                    a.log_file_access(
                        subpath,
                        os.path.getsize(full_file_path),
                        mime,
                        ip_address,
                        user_agent,
                        device_id,
                        cached_hit,
                        request.method,
                        fingerprint=fingerprint,
                    )
                    _mark_request_logged(req_id)
            _trigger_micro_cleanup(cache_image_full)
            return response

        # --- Display path (view / thumbnail) ---
        cache_key = small_key if small else display_key

        try:
            # Try to read the requested display variant
            file_path, cache_key_used = _read_cache_entry(cache, cache_key)
            cached_hit = True
            touch_key = cache_key_used
            # Refresh access_time on every hit so frequently viewed files stay near the top.
            if touch_key:
                cache.touch(touch_key)
        except KeyError:
            if small: # do not create when thumbnail requested
                response = make_response('', 204)
                return response

            cached_hit = False
            # On miss: generate both display variants, then cache
            try:
                _nfs_call(
                    _populate_image_caches,
                    full_path,
                    display_key,
                    small_key,
                    timeout=_FS_CACHE_FILL_TIMEOUT,
                )
            except Exception as e:
                # Slow-link timeout → leave mount online; genuine OSError → offline.
                _mark_offline_if_broken(_serve_base, e)
                app.logger.error(f"Image cache fill failed for {subpath}: {e}")
                abort(503, description="Service temporarily unavailable - cache population failed")

            # Read back the display variant we need
            with cache.read(cache_key) as reader:
                file_path = reader.name

        # Serve the display image variant
        response = send_file(
            file_path,
            mimetype=mime,
            conditional=True,
            as_attachment=False,
            download_name=os.path.basename(fp_str)
        )
        response.headers['Content-Disposition'] = 'inline'
        response.headers['Cache-Control'] = 'public, max-age=86400'

        if do_log and not small:
            if not _is_duplicate_request(req_id):
                a.log_file_access(
                    subpath,
                    os.path.getsize(file_path),
                    mime,
                    ip_address,
                    user_agent,
                    device_id,
                    cached_hit,
                    request.method,
                    fingerprint=fingerprint,
                )
                _mark_request_logged(req_id)
        _trigger_micro_cleanup(cache)
        return response

    # 5) Non-image branch: check if cached; if not, fill cache synchronously and then serve from cache
    cache_key = imageproc.build_media_cache_key(fingerprint, 'orig')
    try:
        file_path, cache_key_used = _read_cache_entry(cache, cache_key)
        cached_hit = True
        touch_key = cache_key_used
        # Audio/video/other hits must refresh recency so active files are not culled.
        if touch_key:
            cache.touch(touch_key)
    except KeyError:
        cached_hit = False
        try:
            # Copy full file into diskcache (blocks the request; avoids serving partial content)
            _nfs_call(
                _populate_cache_from_file,
                cache,
                cache_key,
                full_path,
                timeout=_FS_CACHE_FILL_TIMEOUT,
            )
            with cache.read(cache_key) as reader:
                file_path = reader.name
            app.logger.info(f"Cached {subpath}")
        except Exception as e:
            # Slow-link timeout → leave mount online; genuine OSError → offline.
            _mark_offline_if_broken(_serve_base, e)
            app.logger.error(f"Cache fill failed for {subpath}: {e}")
            abort(503, description="Service temporarily unavailable - cache population failed")

    # 6) Build response for non-image
    if as_attachment:
        download_name = filename
        mimetype = 'application/octet-stream'
    else:
        download_name = None
        mimetype = mime
        

    # Single send_file call with proper attachment handling
    response = send_file(
        file_path,
        mimetype=mimetype,
        conditional=True,
        as_attachment=as_attachment,
        download_name=filename if as_attachment else None
    )
    
    if as_attachment:
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Content-Disposition'] = 'attachment'
    else:
        response.headers['Content-Disposition'] = 'inline'

    response.headers['Cache-Control'] = 'public, max-age=86400'
    
    if request.method == 'HEAD':
        response.set_data(b'')

    # 7) Logging
    if do_log:
        if not _is_duplicate_request(req_id):
            a.log_file_access(
                subpath,
                filesize,
                mime,
                ip_address,
                user_agent,
                device_id,
                cached_hit,
                request.method,
                fingerprint=fingerprint,
            )
            _mark_request_logged(req_id)
    _trigger_micro_cleanup(cache)
    return response


def _read_image_exif(source_path):
    """Read EXIF from one NFS-backed image inside the bounded executor."""
    with Image.open(source_path) as img:
        exif_data = img.getexif()
        if not exif_data:
            return {}

        readable = {}
        ignore_tags = {'Orientation', 'ExifOffset', 'MakerNote', 'PrintImageMatching'}

        def add_items(exif_dict):
            for tag_id, value in exif_dict.items():
                tag = ExifTags.TAGS.get(tag_id, str(tag_id))
                if tag in ignore_tags:
                    continue
                try:
                    if isinstance(value, bytes):
                        value = value.decode('utf-8', errors='ignore').strip()
                except Exception:
                    pass
                readable[tag] = str(value)

        add_items(exif_data)

        # Include Exif and GPS sub-IFDs when available to surface exposure/ISO/lens details.
        try:
            if hasattr(ExifTags, 'IFD'):
                for ifd in (ExifTags.IFD.Exif, ExifTags.IFD.GPSInfo):
                    try:
                        add_items(exif_data.get_ifd(ifd))
                    except Exception:
                        continue
        except Exception:
            pass

        return readable


def _read_utf8_file(source_path):
    """Read a small UTF-8 NFS-backed text file inside the bounded executor."""
    with open(source_path, 'r', encoding='utf-8') as source:
        return source.read()


@app.route("/media_exif/<path:subpath>")
@auth.require_secret
def media_exif(subpath):
    root, *relative_parts = subpath.split('/')
    base_path = session.get('folders', {}).get(root)
    if not base_path:
        return jsonify({'error': 'Directory not found'}), 404

    full_path = os.path.join(base_path, *relative_parts)
    if not _is_mount_online(base_path):
        return jsonify({'error': 'Source filesystem unavailable'}), 503

    try:
        full_path = _nfs_call(check_path, full_path)
    except (ValueError, PermissionError) as e:
        return jsonify({'error': str(e)}), 403
    except OSError as e:
        # Timeout → slow, not broken; genuine OSError → broken mount.
        _mark_offline_if_broken(base_path, e)
        return jsonify({'error': 'Source filesystem unavailable'}), 503

    try:
        source_is_file = _nfs_call(os.path.isfile, full_path)
    except OSError as e:
        _mark_offline_if_broken(base_path, e)
        return jsonify({'error': 'Source filesystem unavailable'}), 503

    if not source_is_file:
        return jsonify({'error': 'File not found'}), 404

    mime, _ = mimetypes.guess_type(full_path)
    if not mime or not mime.startswith('image/'):
        return jsonify({'error': 'Not an image'}), 400

    try:
        readable = _nfs_call(_read_image_exif, full_path)
    except OSError as e:
        _mark_offline_if_broken(base_path, e)
        return jsonify({'error': 'Source filesystem unavailable'}), 503
    except Exception as e:
        app.logger.warning(f"EXIF read failed for {subpath}: {e}")
        return jsonify({'exif': {}})

    return jsonify({'exif': readable})



@app.route("/transcript/<path:subpath>")
@auth.require_secret
def get_transcript(subpath):
    root, *relative_parts = subpath.split('/')
    base_path = session.get('folders', {}).get(root)
    if not base_path:
        return "Transcription not found", 404

    full_path = os.path.join(base_path, *relative_parts)
    if not _is_mount_online(base_path):
        return "Source filesystem unavailable", 503

    try:
        full_path = _nfs_call(check_path, full_path)
    except (ValueError, PermissionError):
        return "Transcription not found", 404
    except OSError as e:
        # Timeout → slow, not broken; genuine OSError → broken mount.
        _mark_offline_if_broken(base_path, e)
        return "Source filesystem unavailable", 503

    if not str(full_path).lower().endswith('.md'):
        return "Transcription not found", 404

    try:
        source_is_file = _nfs_call(os.path.isfile, full_path)
    except OSError as e:
        _mark_offline_if_broken(base_path, e)
        return "Source filesystem unavailable", 503

    if not source_is_file:
        return "Transcription not found", 404

    try:
        content = _nfs_call(_read_utf8_file, full_path)
    except OSError as e:
        _mark_offline_if_broken(base_path, e)
        return "Source filesystem unavailable", 503
    return content, 200, {'Content-Type': 'text/markdown; charset=utf-8'}


@app.route("/create_token/<path:subpath>")
@auth.require_secret
def create_token(subpath):
    token_context = build_folder_token_context(subpath)

    return render_template('view_token.html',
                            token_folder=token_context['token_item'].get('folders'),
                            token_url=token_context['url'],
                            token_valid_to=token_context['token_item'].get('validity', 'Unbekannt'),
                            title_short=auth.return_app_config().get('TITLE_SHORT', ''),
                            title_long=auth.return_app_config().get('TITLE_LONG', '')
                           )


def build_folder_token_context(subpath):
    scheme = request.scheme  # current scheme (http or https)
    host = request.host
    if not session.get('admin', False):
        abort(403)

    folder_config = auth.return_folder_config()
    paths = {}
    for item in folder_config:
        for folder in item['folders']:
            paths[folder['foldername']] = folder['folderpath']

    # use folder config file and ignore validity to get full path    
    root, *relative_parts = subpath.split('/')
    base_path = paths[root]
    full_path = os.path.join(base_path, *relative_parts)
    foldername = relative_parts[-1]
    validity_date = (datetime.now() + timedelta(days=90)).strftime('%d.%m.%Y')
    data = {
        "validity": validity_date,
        "folders": [
            {
                "foldername": foldername,
                "folderpath": full_path
            }
        ]
    }
    
    token = auth.generate_token(data)

    url = f"{scheme}://{host}?token={token}"
    token_item = auth.decode_token(token)

    return {
        'foldername': foldername,
        'url': url,
        'token_item': token_item
    }


def _pdf_escape_text(value):
    raw = str(value or '').replace('\r', ' ').replace('\n', ' ')
    encoded = raw.encode('cp1252', errors='replace')
    escaped = bytearray()
    for byte in encoded:
        if byte in (0x28, 0x29, 0x5C):
            escaped.append(0x5C)
        if byte < 32:
            escaped.append(0x20)
        else:
            escaped.append(byte)
    return bytes(escaped)


def _pdf_text_line(font_name, font_size, x, y, text):
    return (
        b'BT\n' +
        f'/{font_name} {font_size} Tf\n'.encode('ascii') +
        f'1 0 0 1 {x:.2f} {y:.2f} Tm\n'.encode('ascii') +
        b'(' + _pdf_escape_text(text) + b') Tj\n' +
        b'ET'
    )


def _wrap_pdf_text(text, max_chars):
    return textwrap.wrap(str(text or ''), width=max_chars, break_long_words=True, break_on_hyphens=False) or ['']


# Exact AFM glyph widths (units per 1000 em) for the standard PDF Type1 fonts, so
# centered text lines line up precisely instead of relying on rough estimates.
_HELVETICA_WIDTHS = {
    ' ': 278, '!': 278, '"': 355, '#': 556, '$': 556, '%': 889, '&': 667, "'": 191,
    '(': 333, ')': 333, '*': 389, '+': 584, ',': 278, '-': 333, '.': 278, '/': 278,
    '0': 556, '1': 556, '2': 556, '3': 556, '4': 556, '5': 556, '6': 556, '7': 556,
    '8': 556, '9': 556, ':': 278, ';': 278, '<': 584, '=': 584, '>': 584, '?': 556,
    '@': 1015, 'A': 667, 'B': 667, 'C': 722, 'D': 722, 'E': 667, 'F': 611, 'G': 778,
    'H': 722, 'I': 278, 'J': 500, 'K': 667, 'L': 556, 'M': 833, 'N': 722, 'O': 778,
    'P': 667, 'Q': 778, 'R': 722, 'S': 667, 'T': 611, 'U': 722, 'V': 667, 'W': 944,
    'X': 667, 'Y': 667, 'Z': 611, '[': 278, '\\': 278, ']': 278, '^': 469, '_': 556,
    '`': 333, 'a': 556, 'b': 556, 'c': 500, 'd': 556, 'e': 556, 'f': 278, 'g': 556,
    'h': 556, 'i': 222, 'j': 222, 'k': 500, 'l': 222, 'm': 833, 'n': 556, 'o': 556,
    'p': 556, 'q': 556, 'r': 333, 's': 500, 't': 278, 'u': 556, 'v': 500, 'w': 722,
    'x': 500, 'y': 500, 'z': 500, '{': 334, '|': 260, '}': 334, '~': 584,
    'ä': 556, 'ö': 556, 'ü': 556, 'ß': 556, 'Ä': 667, 'Ö': 778, 'Ü': 722,
    'é': 556, 'è': 556, 'ê': 556, 'à': 556, 'â': 556, 'ç': 500, 'ô': 556, 'î': 278,
    '°': 400, '–': 556, '—': 1000, '„': 556, '“': 556, '”': 556, '‚': 222, '‘': 222, '’': 222,
}
_HELVETICA_BOLD_WIDTHS = {
    ' ': 278, '!': 333, '"': 474, '#': 556, '$': 556, '%': 889, '&': 722, "'": 238,
    '(': 333, ')': 333, '*': 389, '+': 584, ',': 278, '-': 333, '.': 278, '/': 278,
    '0': 556, '1': 556, '2': 556, '3': 556, '4': 556, '5': 556, '6': 556, '7': 556,
    '8': 556, '9': 556, ':': 333, ';': 333, '<': 584, '=': 584, '>': 584, '?': 611,
    '@': 975, 'A': 722, 'B': 722, 'C': 722, 'D': 722, 'E': 667, 'F': 611, 'G': 778,
    'H': 722, 'I': 278, 'J': 556, 'K': 722, 'L': 611, 'M': 833, 'N': 722, 'O': 778,
    'P': 667, 'Q': 778, 'R': 722, 'S': 667, 'T': 611, 'U': 722, 'V': 667, 'W': 944,
    'X': 667, 'Y': 667, 'Z': 611, '[': 333, '\\': 278, ']': 333, '^': 584, '_': 556,
    '`': 333, 'a': 556, 'b': 611, 'c': 556, 'd': 611, 'e': 556, 'f': 333, 'g': 611,
    'h': 611, 'i': 278, 'j': 278, 'k': 556, 'l': 278, 'm': 889, 'n': 611, 'o': 611,
    'p': 611, 'q': 611, 'r': 389, 's': 556, 't': 333, 'u': 611, 'v': 556, 'w': 778,
    'x': 556, 'y': 556, 'z': 500, '{': 389, '|': 280, '}': 389, '~': 584,
    'ä': 556, 'ö': 611, 'ü': 611, 'ß': 611, 'Ä': 722, 'Ö': 778, 'Ü': 722,
    'é': 556, 'è': 556, 'ê': 556, 'à': 556, 'â': 556, 'ç': 556, 'ô': 611, 'î': 278,
    '°': 400, '–': 556, '—': 1000, '„': 556, '“': 556, '”': 556, '‚': 278, '‘': 278, '’': 278,
}


def _measure_pdf_text(text, font_size, font_name):
    """Width of a text run in points using the font's exact glyph metrics."""
    text = str(text or '')
    if font_name == 'F3':  # Courier is monospaced (600/1000 per glyph)
        return len(text) * 0.600 * font_size
    widths = _HELVETICA_BOLD_WIDTHS if font_name == 'F2' else _HELVETICA_WIDTHS
    total = sum(widths.get(ch, 556) for ch in text)
    return total / 1000.0 * font_size


def _pdf_centered_text_line(font_name, font_size, page_width, y, text, bold=False):
    text_width = _measure_pdf_text(text, font_size, font_name)
    x = max(36.0, (page_width - text_width) / 2)
    return _pdf_text_line(font_name, font_size, x, y, text)


_QR_ERROR_LEVELS = {
    'L': qrcode.constants.ERROR_CORRECT_L,
    'M': qrcode.constants.ERROR_CORRECT_M,
    'Q': qrcode.constants.ERROR_CORRECT_Q,
    'H': qrcode.constants.ERROR_CORRECT_H,
}


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _parse_hex_color(value, fallback):
    """Parse a #rgb / #rrggbb string into an (r, g, b) tuple, else fallback."""
    raw = str(value or '').strip().lstrip('#')
    if len(raw) == 3:
        raw = ''.join(ch * 2 for ch in raw)
    if len(raw) != 6:
        return fallback
    try:
        return tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return fallback


def _load_logo_image(path):
    """Open a logo file as RGBA, or return None when it is missing/unreadable."""
    try:
        if Path(path).is_file():
            return Image.open(path).convert('RGBA')
    except OSError:
        pass
    return None


def generate_qr_image(url, *, fill=(0, 0, 0), back=(255, 255, 255), error='M', box_size=10, border=4):
    qr = qrcode.QRCode(
        version=None,
        error_correction=_QR_ERROR_LEVELS.get(error, qrcode.constants.ERROR_CORRECT_M),
        box_size=box_size,
        border=border,
    )
    qr.add_data(url)
    qr.make(fit=True)
    return qr.make_image(fill_color=fill, back_color=back).convert('RGB')


def compose_qr_with_logo(qr_image, *, logo=None, logo_scale=0.28, shadow_enabled=True,
                         shadow_color=(0, 0, 0), shadow_opacity=1.0, shadow_blur_scale=0.14,
                         shadow_scale=1.12):
    """Center a logo over a QR code, optionally with a soft coloured shadow halo
    behind it to lift the logo off the QR pattern. ``shadow_scale`` is a multiplier
    (>= 1.0): 1.0 keeps the shadow at the logo size, higher values enlarge it."""
    qr_rgba = qr_image.convert('RGBA')
    if logo is None:
        return qr_rgba.convert('RGB')

    logo = logo.convert('RGBA').copy()
    logo_size = max(40, int(qr_rgba.width * logo_scale))
    logo.thumbnail((logo_size, logo_size), Image.LANCZOS)
    lw, lh = logo.size
    pos_x = (qr_rgba.width - lw) // 2
    pos_y = (qr_rgba.height - lh) // 2

    if shadow_enabled and shadow_opacity > 0:
        # Build the backing from the logo silhouette, scaled (centered) by the
        # requested factor so the halo can extend past the logo and lift it off the QR.
        factor = max(1.0, shadow_scale)
        alpha = logo.getchannel('A')
        sw, sh = max(1, int(lw * factor)), max(1, int(lh * factor))
        if (sw, sh) != (lw, lh):
            alpha = alpha.resize((sw, sh), Image.LANCZOS)
        base = max(sw, sh)
        blur = max(1, int(base * shadow_blur_scale))
        # Close the gaps within the logo silhouette into one solid, opaque backing
        # so the chosen colour (e.g. white behind a dark logo) fully covers the QR
        # pattern and is clearly visible — not just the thin logo outline.
        close = max(2, int(base * 0.16))
        pad = close + blur * 2 + 4
        canvas = Image.new('L', (sw + pad * 2, sh + pad * 2), 0)
        canvas.paste(alpha, (pad, pad))
        canvas = canvas.filter(ImageFilter.GaussianBlur(close))
        canvas = canvas.point(lambda v: 255 if v > 16 else 0)
        canvas = canvas.filter(ImageFilter.GaussianBlur(blur))
        opacity = _clamp(shadow_opacity, 0.0, 1.0)
        if opacity < 1.0:
            canvas = canvas.point(lambda v: int(v * opacity))
        shadow = Image.new('RGBA', qr_rgba.size, (0, 0, 0, 0))
        color_block = Image.new('RGBA', canvas.size, tuple(shadow_color) + (255,))
        # Center the scaled backing over the logo center.
        ox = pos_x + lw // 2 - canvas.width // 2
        oy = pos_y + lh // 2 - canvas.height // 2
        shadow.paste(color_block, (ox, oy), canvas)
        qr_rgba.alpha_composite(shadow)

    qr_rgba.alpha_composite(logo, (pos_x, pos_y))
    return qr_rgba.convert('RGB')


def _build_pdf_document(objects):
    header = b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n'
    body = bytearray()
    offsets = [0]

    for index, obj in enumerate(objects, start=1):
        offsets.append(len(header) + len(body))
        body.extend(f'{index} 0 obj\n'.encode('ascii'))
        body.extend(obj)
        body.extend(b'\nendobj\n')

    xref_offset = len(header) + len(body)
    xref = bytearray()
    xref.extend(f'xref\n0 {len(objects) + 1}\n'.encode('ascii'))
    xref.extend(b'0000000000 65535 f \n')
    for offset in offsets[1:]:
        xref.extend(f'{offset:010d} 00000 n \n'.encode('ascii'))

    trailer = (
        f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n'
        f'startxref\n{xref_offset}\n%%EOF\n'
    ).encode('ascii')

    return header + body + xref + trailer


def _assemble_qr_pdf(title, subtitle_lines, qr_rgb, *, below_lines=None):
    """Lay out an A4 portrait PDF: bordered page, centered title, optional bold
    subtitle lines, a centered QR image, and optional lines below the QR.

    below_lines is a list of (text, font_name, font_size) tuples.
    """
    page_width = 595.0
    page_height = 842.0
    top_y = 730.0
    border_margin = 24.0
    content_parts = [
        (
            b'q\n' +
            b'0.15 0.15 0.15 RG\n' +
            b'1.4 w\n' +
            f'{border_margin:.2f} {border_margin:.2f} {page_width - (2 * border_margin):.2f} {page_height - (2 * border_margin):.2f} re\n'.encode('ascii') +
            b'S\nQ'
        )
    ]

    content_parts.append(_pdf_centered_text_line('F2', 40, page_width, top_y, title or 'Freigabelink', bold=True))
    current_y = top_y - 64

    if subtitle_lines:
        for line in subtitle_lines:
            content_parts.append(_pdf_centered_text_line('F2', 28, page_width, current_y, line, bold=True))
            current_y -= 36
        current_y -= 14

    qr_size = 340.0
    qr_x = (page_width - qr_size) / 2
    # Center the QR vertically on the page, but never let it overlap the header text.
    qr_y = min((page_height - qr_size) / 2.0, current_y - qr_size - 8)

    content_parts.append(
        (
            b'q\n' +
            f'{qr_size:.2f} 0 0 {qr_size:.2f} {qr_x:.2f} {qr_y:.2f} cm\n'.encode('ascii') +
            b'/Im1 Do\nQ'
        )
    )

    below_y = qr_y - 32
    for text, font_name, font_size in (below_lines or []):
        content_parts.append(_pdf_centered_text_line(font_name, font_size, page_width, below_y, text, bold=(font_name == 'F2')))
        below_y -= font_size + 14

    # Embed the QR image losslessly (Flate-compressed raw RGB) so the logo edges
    # stay crisp — JPEG would add visible ringing around the sharp logo/QR edges.
    image_bytes = zlib.compress(qr_rgb.convert('RGB').tobytes(), 6)

    content_stream = b'\n'.join(content_parts)
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        (
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] '
            b'/Resources << /Font << /F1 5 0 R /F2 6 0 R /F3 7 0 R >> /XObject << /Im1 8 0 R >> >> '
            b'/Contents 4 0 R >>'
        ),
        b'<< /Length ' + str(len(content_stream)).encode('ascii') + b' >>\nstream\n' + content_stream + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>',
        (
            b'<< /Type /XObject /Subtype /Image /Width ' + str(qr_rgb.width).encode('ascii') +
            b' /Height ' + str(qr_rgb.height).encode('ascii') +
            b' /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length ' +
            str(len(image_bytes)).encode('ascii') + b' >>\nstream\n' + image_bytes + b'\nendstream'
        ),
    ]

    pdf_buffer = io.BytesIO(_build_pdf_document(objects))
    pdf_buffer.seek(0)
    return pdf_buffer


def build_qr_pdf_bytes(*, title, subtitle, valid_to, caption_lines, qr_rgb):
    """Assemble the QR generator PDF from already-composed QR image and texts.

    caption_lines is a list of (text, font_name, font_size) tuples printed below
    the validity line (e.g. the URL, or the WiFi network name and password).
    """
    subtitle_lines = _wrap_pdf_text(subtitle, 34) if (subtitle or '').strip() else []
    below_lines = []
    if (valid_to or '').strip():
        below_lines.append((f'Gueltig bis: {valid_to}', 'F1', 15))
    below_lines.extend(caption_lines or [])
    return _assemble_qr_pdf(title or 'Freigabelink', subtitle_lines, qr_rgb, below_lines=below_lines)


def _qr_missing_input_message(mode):
    return 'Bitte einen Netzwerknamen (SSID) angeben.' if mode == 'wifi' else 'Bitte eine URL angeben.'


def _wifi_qr_payload(ssid, password, encryption, hidden):
    """Build a standard WIFI: QR payload for joining a wireless network."""
    def esc(value):
        return re.sub(r'([\\;,:"])', r'\\\1', value or '')

    enc = encryption if encryption in ('WPA', 'WEP', 'nopass') else 'WPA'
    parts = [f'T:{enc}', f'S:{esc(ssid)}']
    if enc != 'nopass':
        parts.append(f'P:{esc(password)}')
    if hidden:
        parts.append('H:true')
    return 'WIFI:' + ';'.join(parts) + ';;'


def _qr_generator_options_from_request():
    """Resolve all QR generator settings from the posted multipart form."""
    f = request.form

    def num(name, default, lo, hi):
        try:
            return _clamp(float(f.get(name, default)), lo, hi)
        except (TypeError, ValueError):
            return default

    # Mode decides the QR payload: a plain URL/link or a WiFi-login code.
    # caption_lines are the (text, font, size) lines printed below the QR when enabled.
    mode = (f.get('mode') or 'url').lower()
    if mode == 'wifi':
        ssid = (f.get('wifi_ssid') or '').strip()
        password = f.get('wifi_password') or ''
        encryption = (f.get('wifi_encryption') or 'WPA')
        qr_data = _wifi_qr_payload(ssid, password, encryption,
                                   f.get('wifi_hidden', 'false') not in ('false', '0', 'off', '')) if ssid else ''
        caption_lines = []
        if ssid:
            for line in _wrap_pdf_text(f'Netzwerk: {ssid}', 38):
                caption_lines.append((line, 'F2', 20))
            if encryption != 'nopass' and password:
                for line in _wrap_pdf_text(f'Passwort: {password}', 38):
                    caption_lines.append((line, 'F2', 20))
    else:
        mode = 'url'
        qr_data = (f.get('url') or '').strip()
        caption_lines = [(line, 'F3', 10) for line in _wrap_pdf_text(qr_data, 52)] if qr_data else []

    logo_choice = (f.get('logo_choice') or 'black').lower()
    logo = None
    if logo_choice == 'white':
        logo = _load_logo_image(CUSTOM_LOGO_DIR / 'logoW.png')
    elif logo_choice == 'black':
        logo = _load_logo_image(CUSTOM_LOGO_DIR / 'logoB.png')
    elif logo_choice == 'custom':
        upload = request.files.get('logo_file')
        if upload and upload.filename:
            try:
                logo = Image.open(upload.stream).convert('RGBA')
            except OSError:
                logo = None

    error = (f.get('qr_error') or 'H').upper()
    if error not in _QR_ERROR_LEVELS:
        error = 'H'

    return {
        'mode': mode,
        'qr_data': qr_data,
        'caption_lines': caption_lines,
        'fill': _parse_hex_color(f.get('qr_fill'), (0, 0, 0)),
        'back': _parse_hex_color(f.get('qr_back'), (255, 255, 255)),
        'error': error,
        'logo': logo,
        'logo_scale': num('logo_scale', 28, 5, 45) / 100.0,
        'shadow_enabled': f.get('shadow_enabled', 'true') not in ('false', '0', 'off', ''),
        'shadow_color': (0, 0, 0) if (f.get('shadow_color') or 'white').lower() == 'black' else (255, 255, 255),
        'shadow_opacity': num('shadow_opacity', 100, 0, 100) / 100.0,
        'shadow_blur_scale': num('shadow_blur', 10, 0, 60) / 100.0,
        'shadow_scale': num('shadow_grow', 1.3, 1.0, 3.0),
        'title': f.get('title') or '',
        'subtitle': f.get('subtitle') or '',
        'valid_to': f.get('valid_to') or '',
        'show_url': f.get('show_url', 'false') not in ('false', '0', 'off', ''),
    }


def _render_qr_from_options(opts, *, box_size=10):
    qr_img = generate_qr_image(opts['qr_data'], fill=opts['fill'], back=opts['back'], error=opts['error'], box_size=box_size)
    return compose_qr_with_logo(
        qr_img,
        logo=opts['logo'],
        logo_scale=opts['logo_scale'],
        shadow_enabled=opts['shadow_enabled'],
        shadow_color=opts['shadow_color'],
        shadow_opacity=opts['shadow_opacity'],
        shadow_blur_scale=opts['shadow_blur_scale'],
        shadow_scale=opts['shadow_scale'],
    )


@app.route('/admin/qr_generator')
@auth.require_admin
def qr_generator():
    app_cfg = auth.return_app_config()
    return render_template(
        'qr_generator.html',
        admin_enabled=auth.is_admin(),
        title_short=app_cfg.get('TITLE_SHORT', ''),
        title_long=app_cfg.get('TITLE_LONG', ''),
        default_title=app_cfg.get('TITLE_LONG', ''),
        prefill_url=request.args.get('url', ''),
        prefill_subtitle=request.args.get('subtitle', ''),
        prefill_valid_to=request.args.get('valid_to', ''),
        logo_white_available=(CUSTOM_LOGO_DIR / 'logoW.png').is_file(),
        logo_black_available=(CUSTOM_LOGO_DIR / 'logoB.png').is_file(),
    )


@app.route('/admin/qr_generator/preview', methods=['POST'])
@auth.require_admin
def qr_generator_preview():
    opts = _qr_generator_options_from_request()
    if not opts['qr_data']:
        return jsonify({'error': _qr_missing_input_message(opts['mode'])}), 400
    try:
        qr_rgb = _render_qr_from_options(opts)
    except Exception:
        app.logger.exception('QR preview rendering failed')
        return jsonify({'error': 'QR-Code konnte nicht erzeugt werden.'}), 500
    buffer = io.BytesIO()
    qr_rgb.save(buffer, format='PNG')
    buffer.seek(0)
    response = send_file(buffer, mimetype='image/png')
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/admin/qr_generator/pdf', methods=['POST'])
@auth.require_admin
def qr_generator_pdf():
    opts = _qr_generator_options_from_request()
    if not opts['qr_data']:
        return jsonify({'error': _qr_missing_input_message(opts['mode'])}), 400
    try:
        # Render at high resolution so the embedded logo stays crisp in print.
        qr_rgb = _render_qr_from_options(opts, box_size=34)
    except Exception:
        app.logger.exception('QR PDF rendering failed')
        return jsonify({'error': 'PDF konnte nicht erzeugt werden.'}), 500

    pdf_buffer = build_qr_pdf_bytes(
        title=opts['title'],
        subtitle=opts['subtitle'],
        valid_to=opts['valid_to'],
        caption_lines=opts['caption_lines'] if opts['show_url'] else [],
        qr_rgb=qr_rgb,
    )

    filename_root = (opts['subtitle'] or opts['title'] or 'qr-code').strip()
    safe_filename_root = re.sub(r'[^A-Za-z0-9._-]+', '_', filename_root).strip('._') or 'qr-code'
    return send_file(
        pdf_buffer,
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'{safe_filename_root}.pdf',
    )


@app.route("/create_dltoken/<path:subpath>")
@auth.require_secret
def create_dltoken(subpath):
    scheme = request.scheme  # current scheme (http or https)
    host = request.host
    # 1) Locate the real file on disk
    root, *relative_parts = subpath.split('/')
    base_path = session['folders'].get(root)
    full_path = os.path.join(base_path or '', *relative_parts)

    device_id = session.get('device_id')
    if not device_id:
        device_id = os.urandom(32).hex()
        session['device_id'] = device_id
    
    try:
        if not _is_mount_online(base_path or ''):
            return "Source filesystem unavailable", 503
        full_path = _nfs_call(check_path, full_path)
    except (ValueError, PermissionError) as e:
        return jsonify({'Unauthorized': str(e)}), 403
    except OSError as e:
        # Timeout → slow, not broken; genuine OSError → broken mount.
        _mark_offline_if_broken(base_path, e)
        return "Source filesystem unavailable", 503

    try:
        source_is_file = _nfs_call(os.path.isfile, full_path)
    except OSError as e:
        _mark_offline_if_broken(base_path, e)
        return "Source filesystem unavailable", 503

    if not source_is_file:
        app.logger.error(f"File not found: {full_path}")
        return "File not found", 404

    validity_date = datetime.now().strftime('%d.%m.%Y')
    data = {
        "validity": validity_date,
        "filename": str(full_path),
        "device_id": device_id
    }
    
    token = auth.generate_token(data)
    url = f"{scheme}://{host}/media/{subpath}?dltoken={token}"
    return url


# Catch-all route to serve the single-page application template.
@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
@auth.require_secret
def index(path):
    app_config = auth.return_app_config()
    
    # Generate dynamic Open Graph meta tags for Telegram preview
    og_title = app_config.get('TITLE_LONG', 'Default Title')
    og_description = "... uns aber, die wir gerettet werden, ist es eine Gotteskraft."
    
    # If secret or token is provided, show folder names in description
    folder_names = list(session['folders'].keys())
    if folder_names:
        folder_list = ", ".join(folder_names)
        og_description = folder_list

    return render_template("app.html",
                           search_folders = folder_names,
                            title_short=app_config.get('TITLE_SHORT', 'Default Title'),
                            title_long=app_config.get('TITLE_LONG' , 'Default Title'),
                            og_title=og_title,
                            og_description=og_description,
                            livestream_url=app_config.get('LIVESTREAM_URL') or '',
                            admin_enabled=auth.is_admin()
                           )

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0')
