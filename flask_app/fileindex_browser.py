from flask import render_template, request, jsonify
from sqlalchemy import select, func, and_, Text as SAText

import db  # noqa: F401 – kept for SessionFactory
from models import FileIndexEntry

from . import auth

APP_CONFIG = auth.return_app_config()

COLUMNS = [
    ("id",               "ID"),
    ("basefolder",       "Basisordner"),
    ("relative_path",    "Relativer Pfad"),
    ("filename",         "Dateiname"),
    ("filetype",         "Dateityp"),
    ("category",         "Kategorie"),
    ("titel",            "Titel"),
    ("name",             "Name"),
    ("performance_date", "Datum"),
    ("site",             "Ort"),
    ("hitcount",         "Aufrufe"),
]

PAGE_SIZE = 100


def fileindex_browser():
    return render_template(
        "fileindex_browser.html",
        admin_enabled=auth.is_admin(),
        title_short=APP_CONFIG.get("TITLE_SHORT", ""),
        title_long=APP_CONFIG.get("TITLE_LONG", ""),
        columns=COLUMNS,
    )


def fileindex_browser_data():
    FIE = FileIndexEntry
    db_session = db.SessionFactory()

    # --- pagination ---
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (ValueError, TypeError):
        page = 1
    try:
        per_page = min(500, max(10, int(request.args.get("per_page", PAGE_SIZE))))
    except (ValueError, TypeError):
        per_page = PAGE_SIZE

    # --- build filter conditions ---
    conditions = []
    filter_map = {
        "id":               FIE.id,
        "basefolder":       FIE.basefolder,
        "relative_path":    FIE.relative_path,
        "filename":         FIE.filename,
        "filetype":         FIE.filetype,
        "category":         FIE.category,
        "titel":            FIE.titel,
        "name":             FIE.name,
        "performance_date": FIE.performance_date,
        "site":             FIE.site,
        "hitcount":         FIE.hitcount,
    }

    for col_key, col_attr in filter_map.items():
        val = (request.args.get(f"f_{col_key}") or "").strip()
        if not val:
            continue
        if col_key in ("id", "hitcount"):
            # numeric: exact or range like ">5"
            try:
                if val.startswith(">="):
                    conditions.append(col_attr >= int(val[2:]))
                elif val.startswith(">"):
                    conditions.append(col_attr > int(val[1:]))
                elif val.startswith("<="):
                    conditions.append(col_attr <= int(val[2:]))
                elif val.startswith("<"):
                    conditions.append(col_attr < int(val[1:]))
                else:
                    conditions.append(col_attr == int(val))
            except ValueError:
                pass
        elif col_key == "performance_date":
            conditions.append(func.cast(col_attr, SAText).ilike(f"%{val}%"))
        else:
            conditions.append(col_attr.ilike(f"%{val}%"))

    where_clause = and_(*conditions) if conditions else True

    # --- count total ---
    total = db_session.execute(
        select(func.count()).select_from(FIE).where(where_clause)
    ).scalar() or 0

    # --- fetch page ---
    offset = (page - 1) * per_page
    rows = db_session.execute(
        select(FIE)
        .where(where_clause)
        .order_by(FIE.basefolder, FIE.relative_path, FIE.filename)
        .limit(per_page)
        .offset(offset)
    ).scalars().all()

    data = [
        {
            "id":               r.id,
            "basefolder":       r.basefolder or "",
            "relative_path":    r.relative_path or "",
            "filename":         r.filename or "",
            "filetype":         r.filetype or "",
            "category":         r.category or "",
            "titel":            r.titel or "",
            "name":             r.name or "",
            "performance_date": r.performance_date.isoformat() if r.performance_date else "",
            "site":             r.site or "",
            "hitcount":         r.hitcount or 0,
        }
        for r in rows
    ]

    return jsonify({
        "total":    total,
        "page":     page,
        "per_page": per_page,
        "pages":    max(1, (total + per_page - 1) // per_page),
        "data":     data,
    })
