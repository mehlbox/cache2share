from flask import session
import re
import os
from datetime import datetime, timedelta
import time
from typing import Optional
from sqlalchemy import select, func
import db
from models import FileAccessLog
from flask_app import auth

app_config = auth.return_app_config()
BASE_DIR = os.path.realpath(app_config['BASE_DIR'])
CATEGORY_KEYWORDS = app_config['CATEGORY_KEYWORDS']

_TOPLIST_CACHE_TTL = 600
_TOPLIST_CACHE = {}



# Precompiled regex to find date-like patterns: either dotted X.Y.Z or ISO dashed YYYY-MM-DD
_DATE_REGEX = re.compile(
    r"("  # start group
    r"(?<!\d)\d{4}-\d{1,2}-\d{1,2}(?!\d)"  # ISO: YYYY-M-D or YYYY-MM-DD (not part of longer number)
    r"|"                                    # or
    r"(?<!\d)\d{1,4}\.\d{1,2}\.\d{1,4}(?!\d)"  # dotted: X.Y.Z, not part of longer number
    r")"
)


def _try_parse(date_str: str, fmt: str) -> Optional[datetime]:
    """Try to parse date_str with fmt, return datetime or None."""
    try:
        return datetime.strptime(date_str, fmt)
    except ValueError:
        return None


def extract_date_from_string(text: str) -> Optional[str]:
    """
    Extract the first date-like substring from text and return it in ISO format (YYYY-MM-DD).
    Supports:
    - ISO-style dates with dashes (YYYY-M-D or YYYY-MM-DD)
    - Dotted dates (DD.MM.YYYY, YYYY.MM.DD, DD.MM.YY, YY.MM.DD)
    """
    match = _DATE_REGEX.search(text)
    if not match:
        return None

    date_str = match.group(1)

    # 1) ISO dashed format takes priority
    if '-' in date_str:
        dt = _try_parse(date_str, '%Y-%m-%d')
        return f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}" if dt else None

    # 2) Dotted formats
    parts = date_str.split('.')
    candidates = []

    # Unambiguous: last part 4 digits → DD.MM.YYYY
    if len(parts) == 3 and len(parts[2]) == 4:
        candidates.append('%d.%m.%Y')
    # Unambiguous: first part 4 digits → YYYY.MM.DD
    if len(parts) == 3 and len(parts[0]) == 4:
        candidates.append('%Y.%m.%d')
    # Ambiguous two-digit groups: try DD.MM.YY, then YY.MM.DD
    if len(parts) == 3 and all(len(p) == 2 for p in parts):
        candidates.extend(['%d.%m.%y', '%y.%m.%d'])

    # Try each candidate
    for fmt in candidates:
        dt = _try_parse(date_str, fmt)
        if dt:
            return f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"

    # no valid parse
    return None


def extract_structure_from_string(input_string):
    # extract category and titel from filename
    filepathname_ext = os.path.splitext(input_string)[0] # remove file extension
    filename_ext = os.path.basename(filepathname_ext) # get only the filename
    left_side, right_side = filename_ext.split('-', 1) if '-' in filename_ext else (filename_ext, None)

    try:
        int(left_side.strip())
        # first part is only a number
        previous_right_side = right_side
        left_side, right_side = previous_right_side.split('-', 1) if '-' in previous_right_side else (previous_right_side, None)
    except:
        # first part not a number
        pass

    # walk the dict in your desired priority order
    category = None
    text = left_side.lower()
    for cat, keywords in CATEGORY_KEYWORDS.items():
        if any(kw in text for kw in keywords):
            category = cat
            break

    if right_side:
        titel, name = right_side.split('-', 1) if '-' in right_side else (right_side, None)
        if category == 'Predigt' or category == 'Vorwort' or category == 'Gedicht':
            if not name: # kein Titel, nur Name
                name = titel
                titel = None
    else:
        titel = None
        name = None

    return category, titel, name

def generate_top_list(category):
    now_ts = time.time()
    cache_key = (category, tuple(sorted(session.get('folders', {}).keys())))
    cached = _TOPLIST_CACHE.get(cache_key)
    if cached and now_ts - cached["ts"] < _TOPLIST_CACHE_TTL:
        return list(cached["data"])

    # Prune expired cache entries opportunistically.
    for key, value in list(_TOPLIST_CACHE.items()):
        if now_ts - value["ts"] >= _TOPLIST_CACHE_TTL:
            _TOPLIST_CACHE.pop(key, None)
    
    from datetime import timezone
    now = datetime.now(timezone.utc).astimezone()
    start_dt = now - timedelta(days=14)

    db_session = db.SessionFactory()
    FAL = FileAccessLog
    conditions = [FAL.timestamp >= start_dt, FAL.mime.like('audio/%')]
    if category == "uncategorized":
        conditions.append(FAL.category.is_(None))
    else:
        conditions.append(FAL.category == category)

    db_rows = db_session.execute(
        select(FAL.rel_path, func.count().label('access_count'))
        .where(*conditions)
        .group_by(FAL.rel_path)
        .order_by(func.count().desc())
        .limit(1000)
    ).all()
    rows = [(r.rel_path, r.access_count) for r in db_rows]

    # Filter by allowed base folders
    allowed_basefolders = list(session['folders'].keys())
    rows = [
        (rel_path, access_count) for rel_path, access_count in rows
        if any(rel_path.startswith(folder) for folder in allowed_basefolders)
    ]

    # Convert rows to a list of dicts
    records = [
        {
            'rel_path': rel_path,
            'access_count': access_count,
        }
        for rel_path, access_count in rows
    ]
    records = records[:20]

    # Pre-check which root folders are reachable. An unmounted CIFS/NFS share still
    # exists as an empty directory — treat "appears empty" as offline, same as app.py.
    folder_reachable = {}
    for root_name, root_path in session.get('folders', {}).items():
        try:
            folder_reachable[root_name] = any(True for _ in os.scandir(root_path))
        except OSError:
            folder_reachable[root_name] = False

    # Build file list and check existence
    filelist = []
    for record in records:
        rel_path = record['rel_path']

        # Locate the real file on disk
        root, *relative_parts = rel_path.split('/')
        base_path = session['folders'].get(root)
        full_path = os.path.join(base_path or '', *relative_parts)

        reachable = folder_reachable.get(root, False)
        if reachable:
            if not os.path.exists(os.path.join(BASE_DIR, full_path)):
                continue
            filelist.append({
                'name': os.path.basename(rel_path),
                'path': rel_path,
                'file_type': 'music'
            })
        else:
            # Mount is offline — include the entry from DB history and mark as offline.
            filelist.append({
                'name': os.path.basename(rel_path),
                'path': rel_path,
                'file_type': 'music',
                'offline': True,
            })

    _TOPLIST_CACHE[cache_key] = {"ts": now_ts, "data": list(filelist)}
    return filelist
