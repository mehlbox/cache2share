import os
import json
from datetime import date
from urllib.parse import quote

from flask import render_template, request, jsonify, session
from sqlalchemy import select, and_, or_, not_, func, literal

import db
from models import FileIndexEntry

with open("app_config.json", "r") as _f:
    app_config = json.load(_f)

FILETYPE_GROUPS = {
    "audio":    (".mp3", ".wav", ".ogg", ".m4a", ".flac"),
    "video":    (".mp4", ".mov", ".mkv", ".avi", ".webm"),
    "image":    (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff"),
    "liedtext": (".sng",),
}
ALL_GROUP_EXTS = tuple(sorted({ext for group in FILETYPE_GROUPS.values() for ext in group}))
ALL_GROUP_KEYS = set(FILETYPE_GROUPS.keys())

MAX_QUERY_LENGTH = 200
MAX_CATEGORY_LENGTH = 80
MAX_WORDS = 8
MAX_DISPLAY_RESULTS = 20


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_valid_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _entry_to_dict(entry: FileIndexEntry) -> dict:
    return {
        "id":               entry.id,
        "relative_path":    entry.relative_path,
        "basefolder":       entry.basefolder,
        "filename":         entry.filename,
        "filetype":         entry.filetype,
        "category":         entry.category,
        "titel":            entry.titel,
        "name":             entry.name,
        "performance_date": entry.performance_date,
        "site":             entry.site,
        "transcript":       entry.transcript,
        "hitcount":         entry.hitcount,
    }


def _transcript_hit_expr(words):
    transcript = func.lower(func.coalesce(FileIndexEntry.transcript, ""))
    hit_expr = literal(0)
    for word in words:
        lower_word = word.lower()
        if not lower_word:
            continue
        hit_expr += (
            func.length(transcript)
            - func.length(func.replace(transcript, lower_word, ""))
        ) / len(lower_word)
    return hit_expr


def searchcommand():
    query_text   = request.form.get("query", "").strip()
    category     = request.form.get("category", "").strip()
    searchfolder = request.form.get("folder", "").strip()
    datefrom     = request.form.get("datefrom", "").strip()
    dateto       = request.form.get("dateto", "").strip()

    if len(query_text) > MAX_QUERY_LENGTH:
        return jsonify(error=f"Query too long (max {MAX_QUERY_LENGTH} characters)"), 400
    if len(category) > MAX_CATEGORY_LENGTH:
        return jsonify(error=f"Category too long (max {MAX_CATEGORY_LENGTH} characters)"), 400
    if datefrom and not _is_valid_iso_date(datefrom):
        return jsonify(error="Invalid datefrom format (expected YYYY-MM-DD)"), 400
    if dateto and not _is_valid_iso_date(dateto):
        return jsonify(error="Invalid dateto format (expected YYYY-MM-DD)"), 400
    if datefrom and dateto and datefrom > dateto:
        return jsonify(error="datefrom must be <= dateto"), 400

    filetypes = [ft.strip().lower() for ft in request.form.getlist("filetype") if ft.strip()]
    if not filetypes:
        filetypes = ["audio"]

    include_transcript = request.form.get("includeTranscript") in ["true", "on"]
    words = [w for w in query_text.split() if w]
    if len(words) > MAX_WORDS:
        return jsonify(error=f"Too many search words (max {MAX_WORDS})"), 400

    db_session = db.SessionFactory()
    FIE = FileIndexEntry

    allowed_basefolders = list(session["folders"].keys())
    if searchfolder and searchfolder in allowed_basefolders:
        allowed_basefolders = [searchfolder]

    conditions = []

    for word in words:
        escaped = _escape_like(word)
        pattern = f"%{escaped}%"
        if include_transcript:
            field_clauses = [
                FIE.filename.ilike(pattern, escape="\\"),
                FIE.transcript.ilike(pattern, escape="\\"),
            ]
        else:
            field_clauses = [
                FIE.relative_path.ilike(pattern, escape="\\"),
                FIE.filename.ilike(pattern, escape="\\"),
            ]
        conditions.append(or_(*field_clauses))

    if category:
        escaped_cat = _escape_like(category)
        conditions.append(FIE.filename.like(f"%{escaped_cat}%", escape="\\"))

    if allowed_basefolders:
        conditions.append(FIE.basefolder.in_(allowed_basefolders))

    if datefrom:
        conditions.append(FIE.performance_date >= date.fromisoformat(datefrom))
    if dateto:
        conditions.append(FIE.performance_date <= date.fromisoformat(dateto))
    if datefrom or dateto:
        conditions.append(FIE.performance_date.isnot(None))

    selected_groups = [ft for ft in filetypes if ft in FILETYPE_GROUPS]
    include_other   = "other" in filetypes

    if set(filetypes) != (ALL_GROUP_KEYS | {"other"}):
        clauses = []
        if selected_groups:
            ext_list = list({ext for g in selected_groups for ext in FILETYPE_GROUPS[g]})
            clauses.append(FIE.filetype.in_(ext_list))
        if include_other:
            all_ext_list = list(ALL_GROUP_EXTS)
            clauses.append(
                or_(
                    FIE.filetype.is_(None),
                    FIE.filetype == "",
                    not_(FIE.filetype.in_(all_ext_list)),
                )
            )
        if clauses:
            conditions.append(or_(*clauses))

    where_clause = and_(*conditions) if conditions else None

    count_stmt = select(func.count()).select_from(FIE)
    if where_clause is not None:
        count_stmt = count_stmt.where(where_clause)
    total_results = db_session.execute(count_stmt).scalar_one()

    if include_transcript:
        transcript_hit_expr = _transcript_hit_expr(words).label("transcript_hits")
        main_stmt = select(FIE, transcript_hit_expr).order_by(
            transcript_hit_expr.desc(),
            FIE.hitcount.desc(),
            FIE.id.asc(),
        )
    else:
        main_stmt = select(FIE).order_by(FIE.hitcount.desc(), FIE.id.asc())

    if where_clause is not None:
        main_stmt = main_stmt.where(where_clause)
    main_stmt = main_stmt.limit(MAX_DISPLAY_RESULTS)
    raw_results = db_session.execute(main_stmt).all()

    results = []
    for row in raw_results:
        entry = row[0]
        record = _entry_to_dict(entry)

        if include_transcript:
            record["transcript_hits"] = int(row.transcript_hits or 0)
            record.pop("transcript", None)

            filetype = (record.get("filetype") or "").lower()
            if filetype == ".sng":
                record["fulltext_type"] = "sng"
                record["fulltext_url"] = (
                    f"/media/{quote(record.get('relative_path', ''), safe='/')}"
                )
            else:
                record["fulltext_type"] = "transcript"
                relative_path = record.get("relative_path", "")
                filename      = record.get("filename", "")
                name_root = (
                    os.path.splitext(filename)[0]
                    if filename
                    else os.path.splitext(os.path.basename(relative_path))[0]
                )
                parent = os.path.dirname(relative_path)
                if parent:
                    transcript_rel_path = f"{parent}/Transkription/{name_root}.md"
                else:
                    transcript_rel_path = f"Transkription/{name_root}.md"
                record["fulltext_url"] = (
                    f"/transcript/{quote(transcript_rel_path, safe='/')}"
                )

        # German date format dd.mm.yyyy
        if record.get("performance_date") is not None:
            record["performance_date"] = record["performance_date"].strftime("%d.%m.%Y")

        record["query"] = query_text
        results.append(record)

    return jsonify(results=results, total=total_results)
