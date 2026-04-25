from flask import render_template, request, jsonify
from sqlalchemy import select, func, and_, Text as SAText

import db
from models import SearchLog

from . import auth

APP_CONFIG = auth.return_app_config()

COLUMNS = [
    ("id",                 "ID"),
    ("timestamp",          "Zeitstempel"),
    ("query",              "Suchtext"),
    ("result_count",       "Treffer"),
    ("status",             "Status"),
    ("error",              "Fehler"),
    ("folder",             "Ordner"),
    ("category",           "Kategorie"),
    ("datefrom",           "Datum von"),
    ("dateto",             "Datum bis"),
    ("filetypes",          "Dateitypen"),
    ("include_transcript", "Volltext"),
    ("device_id",          "Gerät"),
    ("user_agent",         "User-Agent"),
]

PAGE_SIZE = 100


def searchlog_browser():
    return render_template(
        "searchlog_browser.html",
        admin_enabled=auth.is_admin(),
        title_short=APP_CONFIG.get("TITLE_SHORT", ""),
        title_long=APP_CONFIG.get("TITLE_LONG", ""),
        columns=COLUMNS,
    )


def searchlog_browser_data():
    SL = SearchLog
    db_session = db.SessionFactory()

    try:
        page = max(1, int(request.args.get("page", 1)))
    except (ValueError, TypeError):
        page = 1
    try:
        per_page = min(500, max(10, int(request.args.get("per_page", PAGE_SIZE))))
    except (ValueError, TypeError):
        per_page = PAGE_SIZE

    conditions = []
    filter_map = {
        "id":                 SL.id,
        "timestamp":          SL.timestamp,
        "query":              SL.query,
        "result_count":       SL.result_count,
        "status":             SL.status,
        "error":              SL.error,
        "folder":             SL.folder,
        "category":           SL.category,
        "datefrom":           SL.datefrom,
        "dateto":             SL.dateto,
        "filetypes":          SL.filetypes,
        "include_transcript": SL.include_transcript,
        "device_id":          SL.device_id,
        "user_agent":         SL.user_agent,
    }

    for col_key, col_attr in filter_map.items():
        val = (request.args.get(f"f_{col_key}") or "").strip()
        if not val:
            continue
        if col_key in ("id", "result_count"):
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
        elif col_key == "include_transcript":
            lower = val.lower()
            if lower in ("ja", "yes", "true", "1"):
                conditions.append(col_attr == True)  # noqa: E712
            elif lower in ("nein", "no", "false", "0"):
                conditions.append(col_attr == False)  # noqa: E712
        else:
            conditions.append(func.cast(col_attr, SAText).ilike(f"%{val}%"))

    where_clause = and_(*conditions) if conditions else True

    total = db_session.execute(
        select(func.count()).select_from(SL).where(where_clause)
    ).scalar() or 0

    offset = (page - 1) * per_page
    rows = db_session.execute(
        select(SL)
        .where(where_clause)
        .order_by(SL.timestamp.desc(), SL.id.desc())
        .limit(per_page)
        .offset(offset)
    ).scalars().all()

    data = [
        {
            "id":                 r.id,
            "timestamp":          r.timestamp.isoformat() if r.timestamp else "",
            "query":              r.query or "",
            "result_count":       r.result_count if r.result_count is not None else "",
            "status":             r.status or "",
            "error":              r.error or "",
            "folder":             r.folder or "",
            "category":           r.category or "",
            "datefrom":           r.datefrom or "",
            "dateto":             r.dateto or "",
            "filetypes":          r.filetypes or "",
            "include_transcript": "Ja" if r.include_transcript else "Nein",
            "device_id":          r.device_id or "",
            "user_agent":         r.user_agent or "",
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
