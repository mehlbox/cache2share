from typing import List, Dict, Any

from flask import render_template, request, jsonify
from sqlalchemy import select, func, or_

import db
from models import FileIndexEntry

from . import auth

APP_CONFIG = auth.return_app_config()

FILETYPE_BUCKETS = [
    ("Liedtexte", {".sng"}),
    ("Image",     {".png", ".gif", ".bmp", ".webp", ".tiff", ".tif", ".svg", ".ico"}),
    ("Video",     {".mp4", ".m4v", ".mov", ".avi", ".mkv", ".webm", ".mpg", ".mpeg", ".3gp", ".3g2", ".wmv"}),
    ("Photo",     {".jpg", ".jpeg", ".heic", ".heif", ".dng", ".cr2", ".cr3", ".arw", ".nef", ".orf", ".rw2", ".raf"}),
    ("Document",  {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".txt", ".rtf", ".md", ".odt", ".pages", ".key", ".note"}),
    ("Table",     {".xls", ".xlsx", ".csv", ".ods", ".tsv"}),
    ("Audio",     {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac", ".wma", ".aiff", ".alac"}),
]
FILETYPE_ORDER = [label for label, _ in FILETYPE_BUCKETS] + ["Misc"]


def _normalize_folder_path(folder_path: str) -> str:
    return folder_path.replace("\\", "/").strip().strip("/")


def _bucket_for_filetype(filetype: str) -> str:
    if not filetype:
        return "Misc"
    ft = str(filetype).strip().lower()
    if not ft:
        return "Misc"
    if "/" in ft and not ft.startswith("."):
        if ft.startswith("image/"):  return "Image"
        if ft.startswith("video/"):  return "Video"
        if ft.startswith("audio/"):  return "Audio"
        if ft.startswith("text/") or ft in ("application/pdf",):
            return "Document"
    if not ft.startswith("."):
        ft = f".{ft}"
    for label, exts in FILETYPE_BUCKETS:
        if ft in exts:
            return label
    return "Misc"


def _list_children(parent: str = "") -> List[str]:
    db_session = db.SessionFactory()
    FIE = FileIndexEntry
    normalized = _normalize_folder_path(parent)

    if not normalized:
        rows = db_session.execute(
            select(FIE.basefolder).distinct().order_by(FIE.basefolder)
        ).all()
        return [row.basefolder for row in rows if row.basefolder]

    prefix = normalized + "/"
    rows = db_session.execute(
        select(FIE.relative_path).where(FIE.relative_path.like(prefix + "%"))
    ).all()

    children = set()
    plen = len(prefix)
    for row in rows:
        rel = row.relative_path
        remainder = rel[plen:]
        if "/" in remainder:
            next_seg = remainder.split("/", 1)[0]
        else:
            continue
        if next_seg:
            children.add(next_seg)
    return sorted(children)


def _query_counts(folder_path: str) -> Dict[str, Any]:
    db_session = db.SessionFactory()
    FIE = FileIndexEntry
    normalized = _normalize_folder_path(folder_path)

    if not normalized:
        raise ValueError("Bitte einen Ordnerpfad angeben.")

    folder_filter = or_(
        FIE.relative_path.like(f"{normalized}/%"),
        FIE.basefolder == normalized,
    )

    category_label = func.coalesce(FIE.category, "Keine Kategorie").label("category_label")
    cat_rows = db_session.execute(
        select(category_label, func.count().label("file_count"))
        .where(folder_filter)
        .group_by(category_label)
        .order_by(func.count().desc())
    ).all()

    type_rows = db_session.execute(
        select(
            func.coalesce(FIE.filetype, "").label("filetype_label"),
            func.count().label("file_count"),
        )
        .where(folder_filter)
        .group_by(func.coalesce(FIE.filetype, ""))
    ).all()

    total = sum(row.file_count for row in cat_rows)
    categories = [
        {"category": row.category_label, "count": row.file_count}
        for row in cat_rows
    ]

    type_totals: Dict[str, int] = {}
    for row in type_rows:
        bucket = _bucket_for_filetype(row.filetype_label)
        type_totals[bucket] = type_totals.get(bucket, 0) + row.file_count

    filetypes = [
        {"type": label, "count": type_totals[label]}
        for label in FILETYPE_ORDER
        if type_totals.get(label)
    ]

    return {"total": total, "categories": categories, "filetypes": filetypes}


def fileindex_analyzer():
    return render_template(
        "fileindex_analyzer.html",
        admin_enabled=auth.is_admin(),
        title_short=APP_CONFIG.get("TITLE_SHORT", "Default Title"),
        title_long=APP_CONFIG.get("TITLE_LONG", "Default Title"),
    )


def fileindex_analyzer_query():
    payload = request.get_json(silent=True) or {}
    folder_path = (payload.get("folder_path") or "").strip()
    try:
        result = _query_counts(folder_path)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Abfrage fehlgeschlagen: {exc}"}), 500
    return jsonify(result)


def fileindex_analyzer_folders():
    parent = request.args.get("parent", "").strip()
    try:
        children = _list_children(parent)
    except Exception as exc:
        return jsonify({"error": f"Ordner konnten nicht geladen werden: {exc}"}), 500
    return jsonify({"children": children})
