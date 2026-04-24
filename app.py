import os
import sqlite3
import secrets
import time
import traceback

# Use eventlet only in production; keep dev on threading to avoid monkey_patch issues with reloader
FLASK_ENV = os.environ.get('FLASK_ENV', 'production')
if FLASK_ENV == 'production':
    import eventlet
    eventlet.monkey_patch()

from flask import Flask, render_template, send_file, url_for, jsonify, request, session, send_from_directory, make_response, abort, redirect
from PIL import Image, ImageOps, ExifTags, ImageFilter
import io
from functools import wraps
import mimetypes
from datetime import datetime, date, timedelta
import diskcache
import threading
from flask_socketio import SocketIO, emit, disconnect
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
import search
import urllib.request
import auth
import analytics as a
import folder_secret_config_editor as fsce
import cache_analyzer as ca
import helperfunctions as hf
import search_db_analyzer as sdb
import fnmatch
import openpyxl
import textwrap
from collections import OrderedDict, defaultdict, deque

app_config = auth.return_app_config()
BASE_DIR = os.path.realpath(app_config['BASE_DIR'])

# Keep eviction aligned with the explicit cache.touch() calls in serve_file().
# We want frequently accessed media to remain in cache, so recency must be based
# on the last read access, not on when the file was first cached.
_CACHE_EVICTION_POLICY = 'least-recently-used'


def _create_media_cache(path, size_limit):
    return diskcache.Cache(path, size_limit=size_limit, eviction_policy=_CACHE_EVICTION_POLICY)


cache_audio      = _create_media_cache('./filecache_audio',      app_config['filecache_size_limit_audio']  * 1024**3)
cache_image      = _create_media_cache('./filecache_image',      app_config['filecache_size_limit_image']  * 1024**3)
cache_image_full = _create_media_cache('./filecache_image_full', app_config.get('filecache_size_limit_image_full', app_config['filecache_size_limit_image']) * 1024**3)
cache_video      = _create_media_cache('./filecache_video',      app_config['filecache_size_limit_video']  * 1024**3)
cache_other      = _create_media_cache('./filecache_other',      app_config['filecache_size_limit_other']  * 1024**3)

_logged_request_ids = OrderedDict()
_logged_request_ids_lock = threading.Lock()
_LOGGED_REQUEST_IDS_MAX = 2048

_csrf_exempt_paths = (
    '/socket.io/',
)
_rate_limit_lock = threading.Lock()
_rate_limit_buckets = defaultdict(deque)
_rate_limit_rules = {
    'searchcommand': (60, 20),
    'create_message': (60, 10),
    'update_message': (60, 20),
    'delete_message': (60, 10),
    'create_calendar_entry': (60, 20),
    'update_calendar_entry': (60, 20),
    'delete_calendar_entry': (60, 20),
    'import_calendar': (300, 3),
    'folder_secret_config_action': (60, 20),
    'search_db_query': (60, 20),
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
    return {'csrf_token': _ensure_csrf_token(), 'expired_folders': expired}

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
app.add_url_rule('/songs_dashboard', view_func=auth.require_admin(a.songs_dashboard))

@app.route('/api/recent_connections', methods=['GET'])
@auth.require_admin
def api_recent_connections():
    """REST endpoint for recent audio connections (last 10 minutes).

    Returns the same payload shape as the socket.io ``recent_connections``
    event so the client can use it as a fallback when the WebSocket/polling
    transport is unavailable.
    """
    rows = a.return_file_access()
    connections = [
        {
            'timestamp': datetime.fromisoformat(row[0]).strftime('%d.%m.%Y %H:%M:%S'),
            'full_path': row[1],
            'filesize': row[2],
            'filesize_human': human_readable_size(row[2]),
            'mime_typ': row[3],
            'location': row[4],
            'user_agent': row[5],
            'cached': row[7],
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

@app.route('/admin/generate_qr/<secret>')
@auth.require_admin
def generate_qr_code(secret):
    scheme = request.scheme
    host = request.host
    url = f"{scheme}://{host}?secret={secret}"
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    img_base64 = base64.b64encode(buffer.getvalue()).decode('ascii')
    return jsonify({'qr_code': img_base64})

app.add_url_rule('/admin/search_db_analyzer', view_func=auth.require_admin(sdb.search_db_analyzer))
app.add_url_rule('/admin/search_db_analyzer/query', view_func=auth.require_admin(sdb.search_db_query), methods=['POST'])
app.add_url_rule('/admin/search_db_analyzer/folders', view_func=auth.require_admin(sdb.search_db_folders))

@app.route('/admin/cache_stats')
@auth.require_admin
def cache_stats():
    """Admin page: filecache statistics (read-only)."""
    cfg = auth.return_app_config()
    cache_configs = [
        ('Audio',      './filecache_audio',      int(cfg['filecache_size_limit_audio']  * 1024**3)),
        ('Image',      './filecache_image',       int(cfg['filecache_size_limit_image']  * 1024**3)),
        ('Image Full', './filecache_image_full',  int(cfg.get('filecache_size_limit_image_full', cfg['filecache_size_limit_image']) * 1024**3)),
        ('Video',      './filecache_video',       int(cfg['filecache_size_limit_video']  * 1024**3)),
        ('Other',      './filecache_other',       int(cfg['filecache_size_limit_other']  * 1024**3)),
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

# Messages/News routes
MESSAGES_FILENAME = 'messages.json'
CALENDAR_DB = 'calendar.db'

def load_messages():
    """Load messages from JSON file."""
    try:
        with open(MESSAGES_FILENAME, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []

def save_messages(messages):
    """Save messages to JSON file."""
    with open(MESSAGES_FILENAME, 'w', encoding='utf-8') as f:
        json.dump(messages, f, ensure_ascii=False, indent=2)


def init_calendar_db():
    """Ensure calendar table exists."""
    conn = sqlite3.connect(CALENDAR_DB)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS calendar_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            time TEXT,
            title TEXT NOT NULL,
            location TEXT,
            details TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    # Ensure details column exists for legacy DBs
    cols = [r[1] for r in conn.execute("PRAGMA table_info(calendar_entries)").fetchall()]
    if 'details' not in cols:
        conn.execute("ALTER TABLE calendar_entries ADD COLUMN details TEXT")
        conn.commit()
    conn.commit()
    conn.close()


def serialize_calendar_row(row):
    return {
        'id': row['id'],
        'date': row['date'],
        'time': row['time'] or '',
        'title': row['title'],
        'location': row['location'] or '',
        'details': row['details'] or ''
    }


init_calendar_db()

@app.route('/api/messages', methods=['GET'])
@auth.require_secret
def get_messages():
    """Get all messages."""
    messages = load_messages()
    # Sort by datetime descending (newest first)
    messages.sort(key=lambda x: x.get('datetime', ''), reverse=True)
    return jsonify(messages)

@app.route('/api/messages', methods=['POST'])
@auth.require_admin
def create_message():
    """Create a new message."""
    data = request.get_json()
    messages = load_messages()
    
    # Generate new ID
    new_id = max([m.get('id', 0) for m in messages], default=0) + 1
    
    new_message = {
        'id': new_id,
        'title': data.get('title', ''),
        'content': data.get('content', ''),
        'datetime': data.get('datetime', datetime.now().isoformat())
    }
    
    messages.append(new_message)
    save_messages(messages)
    
    return jsonify(new_message), 201

@app.route('/api/messages/<int:message_id>', methods=['PUT'])
@auth.require_admin
def update_message(message_id):
    """Update an existing message."""
    data = request.get_json()
    messages = load_messages()
    
    for message in messages:
        if message['id'] == message_id:
            message['title'] = data.get('title', message['title'])
            message['content'] = data.get('content', message['content'])
            message['datetime'] = data.get('datetime', message['datetime'])
            save_messages(messages)
            return jsonify(message)
    
    return jsonify({'error': 'Message not found'}), 404

@app.route('/api/messages/<int:message_id>', methods=['DELETE'])
@auth.require_admin
def delete_message(message_id):
    """Delete a message."""
    messages = load_messages()
    messages = [m for m in messages if m['id'] != message_id]
    save_messages(messages)
    
    return jsonify({'success': True})


@app.route('/api/calendar/<int:entry_id>', methods=['PUT'])
@auth.require_admin
def update_calendar_entry(entry_id):
    """Update a calendar entry."""
    data = request.get_json() or {}
    entry_date = data.get('date')
    title = data.get('title')
    if not entry_date or not title:
        return jsonify({'error': 'date and title are required'}), 400

    time_value = data.get('time') or ''
    location = data.get('location') or ''
    details = data.get('details') or ''

    conn = sqlite3.connect(CALENDAR_DB)
    conn.row_factory = sqlite3.Row
    cur = conn.execute(
        """
        UPDATE calendar_entries
        SET date = ?, time = ?, title = ?, location = ?, details = ?
        WHERE id = ?
        """,
        (entry_date, time_value, title, location, details, entry_id)
    )
    if cur.rowcount == 0:
        conn.close()
        return jsonify({'error': 'not found'}), 404

    row = conn.execute(
        "SELECT id, date, time, title, location, details FROM calendar_entries WHERE id = ?",
        (entry_id,)
    ).fetchone()
    conn.commit()
    conn.close()
    return jsonify(serialize_calendar_row(row))


@app.route('/api/calendar/<int:entry_id>', methods=['DELETE'])
@auth.require_admin
def delete_calendar_entry(entry_id):
    """Delete a calendar entry."""
    conn = sqlite3.connect(CALENDAR_DB)
    cur = conn.execute("DELETE FROM calendar_entries WHERE id = ?", (entry_id,))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return jsonify({'error': 'not found'}), 404
    return jsonify({'success': True})


@app.route('/api/calendar/export', methods=['GET'])
@auth.require_admin
def export_calendar():
    """Export all calendar entries to an Excel file."""
    conn = sqlite3.connect(CALENDAR_DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT date, time, title, location, details
        FROM calendar_entries
        ORDER BY date ASC, time ASC
        """
    ).fetchall()
    conn.close()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Kalender"
    headers = ["date", "time", "title", "location", "details"]
    ws.append(headers)

    def fmt_date(date_str):
        try:
            return datetime.strptime(date_str, '%Y-%m-%d').strftime('%d.%m.%Y')
        except Exception:
            return date_str

    for row in rows:
        ws.append([
            fmt_date(row['date']),
            row['time'] or '',
            row['title'],
            row['location'] or '',
            row['details'] or ''
        ])

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    response = make_response(output.getvalue())
    response.headers['Content-Disposition'] = 'attachment; filename=kalender.xlsx'
    response.headers['Content-Type'] = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    return response


@app.route('/api/calendar/import', methods=['POST'])
@auth.require_admin
def import_calendar():
    """Import calendar entries from an uploaded Excel file, replacing existing entries."""
    if 'file' not in request.files or request.files['file'].filename == '':
        return jsonify({'error': 'No file uploaded'}), 400

    file = request.files['file']
    try:
        wb = openpyxl.load_workbook(file, data_only=True)
    except Exception as e:
        return jsonify({'error': f'Invalid Excel file: {e}'}), 400

    ws = wb.active
    headers = [str(cell.value).strip().lower() if cell.value else '' for cell in next(ws.iter_rows(min_row=1, max_row=1, values_only=False))]
    required = {'date', 'title'}
    optional = {'time', 'location', 'details'}
    all_allowed = required | optional

    header_map = {}
    for idx, h in enumerate(headers):
        if h in all_allowed and h not in header_map:
            header_map[h] = idx

    if not required.issubset(set(header_map.keys())):
        return jsonify({'error': 'Header must include at least date and title columns'}), 400

    entries = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        entry = {}
        for key, col_idx in header_map.items():
            value = row[col_idx] if col_idx < len(row) else ''
            entry[key] = value if value is not None else ''
        # Normalize
        entry_date_raw = entry.get('date', '')
        entry_date = str(entry_date_raw).strip()
        if not entry_date:
            continue
        try:
            # Allow Excel date cells
            if isinstance(entry_date_raw, (datetime, date)):
                entry_date = entry_date_raw.strftime('%Y-%m-%d')
            elif '.' in entry_date:
                entry_date = datetime.strptime(entry_date, '%d.%m.%Y').strftime('%Y-%m-%d')
            else:
                # Expect yyyy-mm-dd
                datetime.strptime(entry_date, '%Y-%m-%d')
        except Exception:
            return jsonify({'error': f'Invalid date format: {entry_date}'}), 400

        entries.append({
            'date': entry_date,
            'time': str(entry.get('time', '') or '').strip(),
            'title': str(entry.get('title', '') or '').strip(),
            'location': str(entry.get('location', '') or '').strip(),
            'details': str(entry.get('details', '') or '').strip()
        })

    conn = sqlite3.connect(CALENDAR_DB)
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM calendar_entries")
        cur.executemany(
            """
            INSERT INTO calendar_entries (date, time, title, location, details, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    e['date'],
                    e['time'],
                    e['title'],
                    e['location'],
                    e['details'],
                    datetime.utcnow().isoformat()
                ) for e in entries
            ]
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({'success': True, 'count': len(entries)})

@app.route('/api/calendar', methods=['GET'])
@auth.require_secret
def get_calendar_entries():
    """Return calendar entries between start and end date (inclusive)."""
    start = request.args.get('start') or date.today().isoformat()
    end = request.args.get('end') or (date.today() + timedelta(weeks=4)).isoformat()

    conn = sqlite3.connect(CALENDAR_DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT id, date, time, title, location, details
        FROM calendar_entries
        WHERE date BETWEEN ? AND ?
        ORDER BY date ASC, time ASC
        """,
        (start, end)
    ).fetchall()
    conn.close()

    return jsonify([serialize_calendar_row(r) for r in rows])


@app.route('/api/calendar', methods=['POST'])
@auth.require_admin
def create_calendar_entry():
    """Store a new calendar entry."""
    data = request.get_json() or {}
    entry_date = data.get('date')
    title = data.get('title')
    if not entry_date or not title:
        return jsonify({'error': 'date and title are required'}), 400

    time_value = data.get('time') or ''
    location = data.get('location') or ''
    details = data.get('details') or ''

    conn = sqlite3.connect(CALENDAR_DB)
    cur = conn.execute(
        """
        INSERT INTO calendar_entries (date, time, title, location, details, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (entry_date, time_value, title, location, details, datetime.utcnow().isoformat())
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()

    return jsonify({
        'id': new_id,
        'date': entry_date,
        'time': time_value,
        'title': title,
        'location': location,
        'details': details
    }), 201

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

# Build full origins: the browser Origin header always includes the scheme, so
# bare domain names like ['example.com'] would never match 'https://example.com'.
# Produce both https and http variants so polling transport works behind Traefik.
if allowed_domains:
    cors_origins = [f"https://{d}" for d in allowed_domains] + [f"http://{d}" for d in allowed_domains]
else:
    cors_origins = '*'

socketio = SocketIO(
    app,
    async_mode='eventlet' if FLASK_ENV == 'production' else 'threading',
    cors_allowed_origins=cors_origins
)
background_thread_running = False

# Global variables to track the number of connected clients and the background thread
clients_connected = 0
background_thread = None
thread_lock = threading.Lock()

@lru_cache(maxsize=10)
def get_cached_image(size):
    dimensions = tuple(map(int, size.split('-')[1].split('x')))
    original_logo_path = os.path.join(app.root_path, 'custom_logo', 'logoB.png')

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

    # Define allowed file extensions.
    music_exts = ('.mp3',)
    image_exts = ('.jpg', '.jpeg', '.png', '.gif', '.bmp')
    
    blocked_filenames = [
        'Thumbs.db',
        '*.mrk', '*.md',
        '*.arw', '*.cr2', '*.lrf',
        '*.mov', '*.mp4', '*.avi', '*.mkv'
    ]


    try:
        with os.scandir(directory) as it:
            # Sorting by name if required.
            for entry in sorted(it, key=lambda e: e.name):
                # Skip hidden files and directories.
                if entry.name.startswith('.'):
                    continue
                
                # Skip blocked_filenames using fnmatch for wildcards
                if any(fnmatch.fnmatch(entry.name, pattern) for pattern in blocked_filenames):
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
                            file_entry['transcript_url'] = url_for('get_transcript', subpath=transcript_rel_path.replace(os.sep, '/'))
                        else:
                            file_entry['has_transcript'] = False
                    else:
                        file_entry['has_transcript'] = False
                    files.append(file_entry)
    except PermissionError:
        pass

    return directories, files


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

@app.route('/custom_logo/<string:filename>.png')
def custom_logo(filename):
    file_path = os.path.join('custom_logo', f"{filename}.png")
    if not os.path.exists(file_path):
        abort(404)
    with open(file_path, 'rb') as file:
        image_data = file.read()

    # Create a BytesIO object using the binary image data
    image_io = io.BytesIO(image_data)
    image_io.seek(0)  # Important: reset the stream position

    response = send_file(image_io, mimetype='image/png')
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response


@app.route('/sw.js')
def serve_sw():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'sw.js', mimetype='application/javascript')

# API endpoint for AJAX: returns JSON for a given directory.
@app.route('/api/path/', defaults={'subpath': ''})
@app.route('/api/path/<path:subpath>')
@auth.require_secret
def api_browse(subpath):
    toplist_categories = app_config.get('toplist_categories', None)
    
    if subpath == '': # root directory
        foldernames = []
        for foldername, _ in session['folders'].items():
            foldernames.append({'name': foldername, 'path': foldername})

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
        if len(a.return_folder_today()) > 0:
            for item in a.return_folder_today():
                foldernames.append({'name': item['rel_path'], 'path': item['rel_path']})
        elif len(a.return_folder_yesterday()) > 0:
            for item in a.return_folder_yesterday():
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
            'files': files
        })
        

    root, *relative_parts = subpath.split('/')
    base_path = session.get('folders', {}).get(root)
    if not base_path:
        app.logger.warning(f"Requested root '{root}' not found in session folders")
        return jsonify({'error': 'Directory not found'}), 404
    directory = os.path.join(base_path, *relative_parts)
    
    playfile = None
    
    try:
        directory = check_path(directory)
    except (ValueError, PermissionError) as e:
        return jsonify({'error': str(e)}), 403

    # Check if the constructed directory exists.
    if not os.path.isdir(directory):
        # Assume the last segment is a filename; remove it.
        if relative_parts:
            playfile = relative_parts.pop()  # Get the filename.
            directory = os.path.join(base_path, *relative_parts)
            # Rebuild subpath to reflect the directory (without the file).
            subpath = '/'.join([root] + relative_parts)
        # If the parent directory still doesn't exist, return error.
        if not os.path.isdir(directory):
            return jsonify({'error': 'Directory not found'}), 404

    directories, files = list_directory_contents(directory, subpath)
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

    return jsonify(response)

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

    try:
        full_path = check_path(full_path)
    except (ValueError, PermissionError) as e:
        return jsonify({'Unauthorized': str(e)}), 403

    if not os.path.isfile(full_path):
        app.logger.error(f"File not found: {full_path}")
        return "File not found", 404
    
    filesize = os.path.getsize(full_path)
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

    # 4) Image and thumbnail handling first
    if mime.startswith('image/'):
        small    = request.args.get('thumbnail') == 'true'
        download = request.args.get('download')  == 'true'
        name, ext = os.path.splitext(subpath)
        orig_key  = subpath
        small_key = f"{name}_small{ext}"

        # --- Download path: always serve original full-size file from cache_image_full ---
        if download:
            try:
                with cache_image_full.read(orig_key) as reader:
                    full_file_path = reader.name
                    cached_hit = True
                # Keep access_time fresh so downloads also count as active use for LRU eviction.
                cache_image_full.touch(orig_key)
            except KeyError:
                cached_hit = False
                try:
                    with open(full_path, 'rb') as source:
                        cache_image_full.set(orig_key, source, read=True)
                    with cache_image_full.read(orig_key) as reader:
                        full_file_path = reader.name
                except Exception as e:
                    app.logger.error(f"Full-size image cache fill failed for {subpath}: {e}")
                    abort(503, description="Service temporarily unavailable - cache population failed")

            response = send_file(
                full_file_path,
                mimetype=mime,
                as_attachment=True,
                download_name=os.path.basename(orig_key)
            )
            response.headers['Cache-Control'] = 'public, max-age=86400'
            if do_log:
                if not _is_duplicate_request(req_id):
                    a.log_file_access(
                        orig_key,
                        os.path.getsize(full_file_path),
                        mime,
                        ip_address,
                        user_agent,
                        device_id,
                        cached_hit,
                        request.method
                    )
                    _mark_request_logged(req_id)
            return response

        # --- Display path (view / thumbnail) ---
        cache_key = small_key if small else orig_key

        try:
            # Try to read the requested display variant
            with cache.read(cache_key) as reader:
                file_path = reader.name
                cached_hit = True
            # Refresh access_time on every hit so frequently viewed files stay near the top.
            cache.touch(cache_key)
        except KeyError:
            if small: # do not create when thumbnail requested
                response = make_response('', 204)
                return response

            cached_hit = False
            # On miss: generate both display variants, then cache
            with Image.open(full_path) as orig:
                img = ImageOps.exif_transpose(orig)
                exif_bytes = None
                try:
                    exif = img.getexif()
                    if exif:
                        exif.pop(0x0112, None)  # Drop orientation tag since we already rotated the image
                        exif_bytes = exif.tobytes()
                except Exception:
                    exif_bytes = None
                variants = {
                    orig_key:  (1920, 1920),
                    small_key: ( 480,  480),
                }
                for key, size in variants.items():
                    thumb = img.copy()
                    thumb.thumbnail(size, Image.LANCZOS)
                    if thumb.mode in ("RGBA", "P"):
                        thumb = thumb.convert("RGB")
                    bio = io.BytesIO()
                    save_kwargs = {'format': 'JPEG', 'quality': 85}
                    if key == orig_key and exif_bytes:
                        save_kwargs['exif'] = exif_bytes
                    thumb.save(bio, **save_kwargs)
                    bio.seek(0)
                    cache.set(key, bio, read=True)

            # Also store the original file in cache_image_full (best-effort, avoids re-reads on later downloads)
            try:
                if orig_key not in cache_image_full:
                    with open(full_path, 'rb') as source:
                        cache_image_full.set(orig_key, source, read=True)
            except Exception as e:
                app.logger.warning(f"Full-size image cache fill failed for {subpath}: {e}")

            # Read back the display variant we need
            with cache.read(cache_key) as reader:
                file_path = reader.name

        # Serve the display image variant
        response = send_file(
            file_path,
            mimetype=mime,
            conditional=True,
            as_attachment=False,
            download_name=os.path.basename(orig_key)
        )
        response.headers['Content-Disposition'] = 'inline'
        response.headers['Cache-Control'] = 'public, max-age=86400'

        if do_log and not small:
            if not _is_duplicate_request(req_id):
                a.log_file_access(
                    cache_key,
                    os.path.getsize(file_path),
                    mime,
                    ip_address,
                    user_agent,
                    device_id,
                    cached_hit,
                    request.method
                )
                _mark_request_logged(req_id)
        return response

    # 5) Non-image branch: check if cached; if not, fill cache synchronously and then serve from cache
    try:
        with cache.read(subpath) as reader:
            file_path = reader.name
            cached_hit = True
        # Audio/video/other hits must refresh recency so active files are not culled.
        cache.touch(subpath)
    except KeyError:
        cached_hit = False
        try:
            # Copy full file into diskcache (blocks the request; avoids serving partial content)
            with open(full_path, 'rb') as source:
                cache.set(subpath, source, read=True)
            with cache.read(subpath) as reader:
                file_path = reader.name
            app.logger.info(f"Cached {subpath}")
        except Exception as e:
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
                request.method
            )
            _mark_request_logged(req_id)
    return response


@app.route("/media_exif/<path:subpath>")
@auth.require_secret
def media_exif(subpath):
    root, *relative_parts = subpath.split('/')
    base_path = session.get('folders', {}).get(root)
    if not base_path:
        return jsonify({'error': 'Directory not found'}), 404

    full_path = os.path.join(base_path, *relative_parts)
    try:
        full_path = check_path(full_path)
    except (ValueError, PermissionError) as e:
        return jsonify({'error': str(e)}), 403

    if not os.path.isfile(full_path):
        return jsonify({'error': 'File not found'}), 404

    mime, _ = mimetypes.guess_type(full_path)
    if not mime or not mime.startswith('image/'):
        return jsonify({'error': 'Not an image'}), 400

    try:
        with Image.open(full_path) as img:
            exif_data = img.getexif()
            if not exif_data:
                return jsonify({'exif': {}})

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
                            sub_ifd = exif_data.get_ifd(ifd)
                            add_items(sub_ifd)
                        except Exception:
                            continue
            except Exception:
                pass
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

    try:
        full_path = check_path(full_path)
    except (ValueError, PermissionError):
        return "Transcription not found", 404

    if not str(full_path).lower().endswith('.md'):
        return "Transcription not found", 404

    if not os.path.isfile(full_path):
        return "Transcription not found", 404

    with open(full_path, 'r', encoding='utf-8') as f:
        content = f.read()
    return content, 200, {'Content-Type': 'text/markdown; charset=utf-8'}


@app.route("/create_token/<path:subpath>")
@auth.require_secret
def create_token(subpath):
    token_context = build_folder_token_context(subpath)

    return render_template('view_token.html',
                            token_qr_code=token_context['img_base64'],
                            token_folder=token_context['token_item'].get('folders'),
                            token_url=token_context['url'],
                            token_pdf_url=url_for('create_token_pdf', subpath=subpath),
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
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    img_base64 = base64.b64encode(buffer.getvalue()).decode('ascii')
    token_item = auth.decode_token(token)

    return {
        'foldername': foldername,
        'url': url,
        'qr_image': img.convert('RGB'),
        'img_base64': img_base64,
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


def _pdf_char_width(char, bold=False):
    if char == ' ':
        return 0.28
    if char in '.,:;|!ijlI':
        return 0.26
    if char in '()[]{}ftkr':
        return 0.34
    if char in '-_/\\':
        return 0.36
    if char in 'Jcsvzxy':
        return 0.46
    if char in 'abdeghnopquäöüß':
        return 0.56
    if char in '0123456789':
        return 0.56
    if char in 'ABCDEFGHKNOPQRSTUVXYZÄÖÜ':
        return 0.68 if bold else 0.66
    if char in 'mwMW@%':
        return 0.88 if bold else 0.84
    return 0.62 if bold else 0.58


def _measure_pdf_text(text, font_size, bold=False):
    return sum(_pdf_char_width(char, bold=bold) for char in str(text or '')) * font_size


def _pdf_centered_text_line(font_name, font_size, page_width, y, text, bold=False):
    text_width = _measure_pdf_text(text, font_size, bold=bold)
    x = max(36.0, (page_width - text_width) / 2)
    return _pdf_text_line(font_name, font_size, x, y, text)


def _build_qr_pdf_image(qr_image):
    qr_rgba = qr_image.convert('RGBA')
    logo_path = Path('custom_logo/logoW.png')
    if not logo_path.is_file():
        return qr_rgba.convert('RGB')

    try:
        logo = Image.open(logo_path).convert('RGBA')
    except OSError:
        return qr_rgba.convert('RGB')

    logo_size = max(80, int(qr_rgba.width * 0.28))
    logo.thumbnail((logo_size, logo_size), Image.LANCZOS)
    pos_x = (qr_rgba.width - logo.width) // 2
    pos_y = (qr_rgba.height - logo.height) // 2
    shadow = Image.new('RGBA', qr_rgba.size, (0, 0, 0, 0))
    shadow_mask = logo.getchannel('A')
    shadow_layer = Image.new('RGBA', logo.size, (0, 0, 0, 255))
    shadow.paste(shadow_layer, (pos_x, pos_y), shadow_mask)
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(10, int(logo_size * 0.14))))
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


def build_token_pdf_bytes(title_long, folder_names, valid_to, token_url, qr_image):
    page_width = 595.0
    page_height = 842.0
    margin_x = 54.0
    top_y = 790.0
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

    folder_text = ', '.join(folder_names or [])
    content_parts.append(_pdf_centered_text_line('F2', 24, page_width, top_y, title_long or 'Freigabelink', bold=True))
    current_y = top_y - 42

    if folder_text:
        for line in _wrap_pdf_text(folder_text, 34):
            content_parts.append(_pdf_centered_text_line('F2', 17, page_width, current_y, line, bold=True))
            current_y -= 24
        current_y -= 10

    content_parts.append(_pdf_centered_text_line('F1', 15, page_width, current_y, f'Gueltig bis: {valid_to}'))
    current_y -= 32

    qr_size = 340.0
    qr_x = (page_width - qr_size) / 2
    qr_y = current_y - qr_size

    content_parts.append(
        (
            b'q\n' +
            f'{qr_size:.2f} 0 0 {qr_size:.2f} {qr_x:.2f} {qr_y:.2f} cm\n'.encode('ascii') +
            b'/Im1 Do\nQ'
        )
    )

    qr_rgb = _build_qr_pdf_image(qr_image)
    jpeg_buffer = io.BytesIO()
    qr_rgb.save(jpeg_buffer, format='JPEG', quality=92)
    jpeg_bytes = jpeg_buffer.getvalue()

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
            b' /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ' +
            str(len(jpeg_bytes)).encode('ascii') + b' >>\nstream\n' + jpeg_bytes + b'\nendstream'
        ),
    ]

    pdf_buffer = io.BytesIO(_build_pdf_document(objects))
    pdf_buffer.seek(0)
    return pdf_buffer


@app.route("/create_token_pdf/<path:subpath>")
@auth.require_secret
def create_token_pdf(subpath):
    token_context = build_folder_token_context(subpath)
    folder_names = [folder.get('foldername', '') for folder in token_context['token_item'].get('folders', []) if folder.get('foldername')]
    pdf_buffer = build_token_pdf_bytes(
        auth.return_app_config().get('TITLE_LONG', ''),
        folder_names,
        token_context['token_item'].get('validity', 'Unbekannt'),
        token_context['url'],
        token_context['qr_image']
    )

    filename_root = token_context['foldername'] or 'freigabelink'
    safe_filename_root = re.sub(r'[^A-Za-z0-9._-]+', '_', filename_root).strip('._') or 'freigabelink'
    return send_file(
        pdf_buffer,
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'{safe_filename_root}.pdf'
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
        full_path = check_path(full_path)
    except (ValueError, PermissionError) as e:
        return jsonify({'Unauthorized': str(e)}), 403

    if not os.path.isfile(full_path):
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


def query_recent_connections():
    global clients_connected, background_thread_running
    last_connections = None
    try:
        while clients_connected > 0:
            try:
                rows = a.return_file_access()
                connections = [
                    {
                        'timestamp': datetime.fromisoformat(row[0]).strftime('%d.%m.%Y %H:%M:%S'),
                        'full_path': row[1],
                        'filesize': row[2],
                        'filesize_human': human_readable_size(row[2]),
                        'mime_typ': row[3],
                        'location': row[4],
                        'user_agent': row[5],
                        'cached': row[7]
                    }
                    for row in rows
                ]

                if connections != last_connections:
                    socketio.emit('recent_connections', connections)
                    last_connections = connections.copy()
            except Exception:
                traceback.print_exc()

            socketio.sleep(1)
    finally:
        background_thread_running = False


@socketio.on('connect')
def handle_connect(auth=None):
    global clients_connected, background_thread_running
    if not session.get('admin', False):
        return False

    clients_connected += 1
    print("Client connected. Total clients:", clients_connected)
    with thread_lock:
        if not background_thread_running:
            background_thread_running = True
            socketio.start_background_task(query_recent_connections)
            print("Started background query task.")

@socketio.on('disconnect')
def handle_disconnect():
    global clients_connected
    if clients_connected > 0:
        clients_connected -= 1
    print("Client disconnected. Total clients:", clients_connected)

@socketio.on('request_initial_data')
def handle_request_initial_data():
    if not session.get('admin', False):
        disconnect()
        return

    rows = a.return_file_access()
    connections = [
        {
            'timestamp': datetime.fromisoformat(row[0]).strftime('%d.%m.%Y %H:%M:%S'),
            'full_path': row[1],
            'filesize' : row[2],
            'filesize_human': human_readable_size(row[2]),
            'mime_typ' : row[3],
            'location': row[4],
            'user_agent': row[5],
            'cached':  row[7]
        }
        for row in rows
    ]
    emit('recent_connections', connections)

@socketio.on('request_map_data')
def handle_request_map_data():
    """Send initial map data from in-memory log to avoid hitting the DB."""
    if not session.get('admin', False):
        disconnect()
        return

    rows = a.return_file_access()
    connections = []
    for row in rows:
        # lat/lon are appended at indexes 10/11 in analytics.log_file_access
        lat = row[10] if len(row) > 10 else None
        lon = row[11] if len(row) > 11 else None
        city = row[8] if len(row) > 8 else None
        country = row[9] if len(row) > 9 else None
        if lat and lon:
            connections.append({
                'timestamp': row[0],
                'city': city,
                'country': country,
                'lat': lat,
                'lon': lon
            })
    emit('map_initial_data', {'connections': connections})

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
                            features=app_config.get('FEATURES', None),
                            og_title=og_title,
                            og_description=og_description,
                            livestream_url=app_config.get('LIVESTREAM_URL') or '',
                            admin_enabled=auth.is_admin()
                           )

if __name__ == '__main__':
    socketio.run(app, debug=True, host='0.0.0.0')
