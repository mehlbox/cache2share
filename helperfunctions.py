from flask import session
import hashlib
import re
import os
import json
from datetime import datetime, timedelta
import time
from typing import Optional
from pathlib import PurePosixPath
from sqlalchemy import select, func
import db
from models import FileAccessLog
from flask_app import auth

app_config = auth.return_app_config()
BASE_DIR = os.path.realpath(app_config['BASE_DIR'])
CATEGORY_KEYWORDS = dict(app_config.get('CATEGORY_KEYWORDS', {}))
FINGERPRINT_VERSION = "fp2"
FINGERPRINT_CHUNK_SIZE = 16 * 1024
MEDIA_CACHE_KEY_PREFIX = "fp:"
LEGACY_MEDIA_CACHE_KEY_PREFIXES = ("fid:",)

_TOPLIST_CACHE_TTL = 600
_TOPLIST_CACHE = {}


def _fingerprint_offsets(file_size: int) -> list[int]:
    if file_size <= 0:
        return [0]

    last_offset = max(file_size - FINGERPRINT_CHUNK_SIZE, 0)
    middle_offset = max((file_size - FINGERPRINT_CHUNK_SIZE) // 2, 0)

    offsets = []
    for offset in (0, middle_offset, last_offset):
        if offset not in offsets:
            offsets.append(offset)
    return offsets


def build_file_fingerprint(path, *, follow_symlinks: bool = False, stat_result=None) -> Optional[str]:
    try:
        if stat_result is None:
            stat_result = os.stat(path, follow_symlinks=follow_symlinks)
        file_size = max(int(stat_result.st_size), 0)
        digest = hashlib.sha256()
        digest.update(str(file_size).encode("ascii"))
        digest.update(b"\0")
        with open(path, "rb") as handle:
            for offset in _fingerprint_offsets(file_size):
                handle.seek(offset)
                digest.update(handle.read(FINGERPRINT_CHUNK_SIZE))
        return f"{FINGERPRINT_VERSION}:{digest.hexdigest()}"
    except OSError:
        return None


def build_media_cache_key(fingerprint: str | None, variant: str = "orig") -> Optional[str]:
    if not fingerprint:
        return None
    return f"{MEDIA_CACHE_KEY_PREFIX}{fingerprint}#{variant}"


def parse_media_cache_key(key: object) -> Optional[tuple[str, str]]:
    if not isinstance(key, str):
        return None

    prefix = None
    if key.startswith(MEDIA_CACHE_KEY_PREFIX):
        prefix = MEDIA_CACHE_KEY_PREFIX
    else:
        for legacy_prefix in LEGACY_MEDIA_CACHE_KEY_PREFIXES:
            if key.startswith(legacy_prefix):
                prefix = legacy_prefix
                break
    if prefix is None:
        return None

    payload = key[len(prefix):]
    if "#" not in payload:
        return None

    fingerprint, variant = payload.rsplit("#", 1)
    if not fingerprint or not variant:
        return None

    return fingerprint, variant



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


def load_category_keywords(config_path: str | None = None) -> dict:
    if not config_path:
        return dict(auth.return_app_config().get('CATEGORY_KEYWORDS', {}))

    with open(config_path, 'r', encoding='utf-8') as file:
        config = json.load(file)
    return dict(config.get('CATEGORY_KEYWORDS', {}))


def reload_category_keywords(config_path: str | None = None) -> dict:
    global CATEGORY_KEYWORDS
    CATEGORY_KEYWORDS = load_category_keywords(config_path)
    app_config['CATEGORY_KEYWORDS'] = CATEGORY_KEYWORDS
    return CATEGORY_KEYWORDS


def find_non_lowercase_category_keywords(category_keywords: dict | None = None) -> list[tuple[str, str]]:
    rows = []
    keywords_map = category_keywords if category_keywords is not None else CATEGORY_KEYWORDS
    for category, keywords in keywords_map.items():
        for keyword in keywords:
            if keyword != keyword.lower():
                rows.append((category, keyword))
    return rows


def find_category_keyword_contradictions(category_keywords: dict | None = None) -> list[dict]:
    keywords_map = category_keywords if category_keywords is not None else CATEGORY_KEYWORDS
    category_order = {category: index for index, category in enumerate(keywords_map.keys())}
    rows = []
    seen = set()

    normalized_keywords = []
    for category, keywords in keywords_map.items():
        for keyword in keywords:
            normalized_keywords.append((category, keyword, keyword.lower()))

    for index, (category_a, keyword_a, norm_a) in enumerate(normalized_keywords):
        for category_b, keyword_b, norm_b in normalized_keywords[index + 1 :]:
            if not norm_a or not norm_b:
                continue

            relation = None
            if norm_a == norm_b:
                relation = "duplicate"
            elif norm_a in norm_b or norm_b in norm_a:
                relation = "overlap"

            if relation is None:
                continue

            winner = (
                category_a
                if category_order[category_a] <= category_order[category_b]
                else category_b
            )
            key = tuple(sorted(((category_a, norm_a), (category_b, norm_b))))
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "type": relation,
                    "category_a": category_a,
                    "keyword_a": keyword_a,
                    "category_b": category_b,
                    "keyword_b": keyword_b,
                    "winner": winner,
                }
            )

    return rows


def _match_category_in_text(text: str | None) -> str | None:
    if not text:
        return None

    lowered = text.lower()
    for category, keywords in CATEGORY_KEYWORDS.items():
        if any(keyword in lowered for keyword in keywords):
            return category
    return None


def _split_candidate_parts(candidate: str) -> tuple[str | None, str | None, str | None]:
    left_side, right_side = candidate.split('-', 1) if '-' in candidate else (candidate, None)

    try:
        int(left_side.strip())
        previous_right_side = right_side
        left_side, right_side = (
            previous_right_side.split('-', 1)
            if previous_right_side and '-' in previous_right_side
            else (previous_right_side, None)
        )
    except Exception:
        pass

    combined = " - ".join(part.strip() for part in (left_side, right_side) if part and part.strip()) or None
    return left_side.strip() if left_side else None, right_side.strip() if right_side else None, combined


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


def extract_category_from_rel_path(rel_path: str | None) -> str | None:
    """Multi-step category match from nearest file/folder name outward through the path."""
    if not rel_path:
        return None

    path = PurePosixPath(rel_path)
    candidates = [path.stem]
    candidates.extend(parent for parent in reversed(path.parts[:-1]) if parent not in ("", "/"))

    # Step 1: preserve the original rule exactly: only the left side before '-',
    # with the leading numeric prefix removed when present.
    for candidate in candidates:
        left_side, _right_side, _combined = _split_candidate_parts(candidate)
        category = _match_category_in_text(left_side)
        if category:
            return category

    # Step 2: if step 1 failed, inspect the full nearest segment including text
    # after the first '-' so names like "Sonntag - Thema Jerusalem" can match.
    for candidate in candidates:
        _left_side, _right_side, combined = _split_candidate_parts(candidate)
        category = _match_category_in_text(combined)
        if category:
            return category

    # Step 3: inspect growing path windows from the closest segment outward.
    for size in range(2, len(candidates) + 1):
        window_text = " / ".join(candidates[:size])
        category = _match_category_in_text(window_text)
        if category:
            return category

    # Step 4: final fallback over the full relative path.
    return _match_category_in_text(rel_path)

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

    # Pre-check which root folders are reachable using the cached mount
    # health status from app.py (background-probed, never blocks).
    from flask_app.app import _is_mount_online, _mark_mount_offline, _nfs_call
    folder_reachable = {}
    for root_name, root_path in session.get('folders', {}).items():
        folder_reachable[root_name] = _is_mount_online(root_path)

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
            try:
                source_exists = _nfs_call(os.path.exists, os.path.join(BASE_DIR, full_path))
            except OSError:
                _mark_mount_offline(base_path)
                source_exists = False
                reachable = False
            if reachable and not source_exists:
                continue
        if reachable:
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
