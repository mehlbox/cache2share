from flask import render_template, request, jsonify
from sqlalchemy import select, func, and_, Text as SAText

import db
from models import FileAccessLog

from . import auth

APP_CONFIG = auth.return_app_config()

COLUMNS = [
    ("id",         "ID"),
    ("timestamp",  "Zeitstempel"),
    ("fingerprint", "Fingerprint"),
    ("rel_path",   "Pfad"),
    ("category",   "Kategorie"),
    ("mime",       "MIME"),
    ("filesize",   "Größe (B)"),
    ("city",       "Stadt"),
    ("country",    "Land"),
    ("user_agent", "User-Agent"),
    ("device_id",  "Gerät"),
    ("cached",     "Gecacht"),
    ("latitude",   "Breitengrad"),
    ("longitude",  "Längengrad"),
    ("ip_version", "IP-Version"),
]

PAGE_SIZE = 100


def fileaccesslog_browser():
    return render_template(
        "fileaccesslog_browser.html",
        admin_enabled=auth.is_admin(),
        title_short=APP_CONFIG.get("TITLE_SHORT", ""),
        title_long=APP_CONFIG.get("TITLE_LONG", ""),
        columns=COLUMNS,
    )


def fileaccesslog_browser_data():
    FAL = FileAccessLog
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
        "id":         FAL.id,
        "timestamp":  FAL.timestamp,
        "fingerprint": FAL.fingerprint,
        "rel_path":   FAL.rel_path,
        "category":   FAL.category,
        "mime":       FAL.mime,
        "filesize":   FAL.filesize,
        "city":       FAL.city,
        "country":    FAL.country,
        "user_agent": FAL.user_agent,
        "device_id":  FAL.device_id,
        "cached":     FAL.cached,
        "latitude":   FAL.latitude,
        "longitude":  FAL.longitude,
        "ip_version": FAL.ip_version,
    }

    numeric_cols = {"id", "filesize", "latitude", "longitude", "ip_version"}

    for col_key, col_attr in filter_map.items():
        val = (request.args.get(f"f_{col_key}") or "").strip()
        if not val:
            continue
        if col_key in numeric_cols:
            try:
                if val.startswith(">="):
                    conditions.append(col_attr >= float(val[2:]))
                elif val.startswith(">"):
                    conditions.append(col_attr > float(val[1:]))
                elif val.startswith("<="):
                    conditions.append(col_attr <= float(val[2:]))
                elif val.startswith("<"):
                    conditions.append(col_attr < float(val[1:]))
                else:
                    conditions.append(col_attr == float(val))
            except ValueError:
                pass
        elif col_key == "cached":
            lower = val.lower()
            if lower in ("ja", "yes", "true", "1"):
                conditions.append(col_attr == True)  # noqa: E712
            elif lower in ("nein", "no", "false", "0"):
                conditions.append(col_attr == False)  # noqa: E712
        else:
            # timestamp and text columns: cast to text for ilike
            conditions.append(func.cast(col_attr, SAText).ilike(f"%{val}%"))

    where_clause = and_(*conditions) if conditions else True

    total = db_session.execute(
        select(func.count()).select_from(FAL).where(where_clause)
    ).scalar() or 0

    offset = (page - 1) * per_page
    rows = db_session.execute(
        select(FAL)
        .where(where_clause)
        .order_by(FAL.timestamp.desc())
        .limit(per_page)
        .offset(offset)
    ).scalars().all()

    data = [
        {
            "id":         r.id,
            "timestamp":  r.timestamp.isoformat() if r.timestamp else "",
            "fingerprint": r.fingerprint or "",
            "rel_path":   r.rel_path or "",
            "category":   r.category or "",
            "mime":       r.mime or "",
            "filesize":   r.filesize if r.filesize is not None else "",
            "city":       r.city or "",
            "country":    r.country or "",
            "user_agent": r.user_agent or "",
            "device_id":  r.device_id or "",
            "cached":     ("Ja" if r.cached else "Nein") if r.cached is not None else "",
            "latitude":   r.latitude if r.latitude is not None else "",
            "longitude":  r.longitude if r.longitude is not None else "",
            "ip_version": r.ip_version if r.ip_version is not None else "",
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
