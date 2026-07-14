import logging
import os
import re

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import scoped_session, sessionmaker

logger = logging.getLogger(__name__)

# This DDL re-runs on every worker boot. "IF NOT EXISTS" does NOT make it free:
# ALTER TABLE still takes an ACCESS EXCLUSIVE lock even when it changes nothing,
# and while that lock is merely *pending* Postgres queues every subsequent reader
# of the table behind it. So one long transaction elsewhere (an index run, a
# pg_dump) turns a no-op migration into a full outage.
#
# Two defences, in order:
#   1. _already_applied() -- skip via a catalog lookup, taking no lock at all.
#      This is the steady state: after the first boot, nothing here locks anything.
#   2. lock_timeout -- if we do need the lock and cannot get it promptly, give up
#      and retry on the next start instead of blocking the app.
DDL_LOCK_TIMEOUT = os.environ.get("DDL_LOCK_TIMEOUT", "3s")

_ADD_COLUMN_RE = re.compile(
    r"ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.I
)
_CREATE_INDEX_RE = re.compile(r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.I)


def _already_applied(conn, stmt: str) -> bool:
    """True if stmt is a no-op, decided from the catalog without locking the table.

    Only recognises the two forms that take heavy locks. Anything else returns
    False and is executed normally (guarded by lock_timeout).
    """
    match = _ADD_COLUMN_RE.search(stmt)
    if match:
        table, column = match.group(1), match.group(2)
        return conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).first() is not None

    match = _CREATE_INDEX_RE.search(stmt)
    if match:
        return conn.execute(
            text("SELECT to_regclass(:n) IS NOT NULL"), {"n": match.group(1)}
        ).scalar()

    return False


def _run_ddl(engine, ddl) -> None:
    """Apply idempotent DDL: skip what is already applied, never block on a lock."""
    with engine.connect() as conn:
        conn.execute(text(f"SET lock_timeout = '{DDL_LOCK_TIMEOUT}'"))
        for stmt in ddl:
            try:
                if _already_applied(conn, stmt):
                    continue
                conn.execute(text(stmt))
                # Commit per statement so one skipped item cannot roll back the rest.
                conn.commit()
            except SQLAlchemyError as exc:
                conn.rollback()
                logger.warning("Skipping DDL (will retry on next start): %s -- %s", stmt, exc)


def _build_engine():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL environment variable is not set. "
            "Example: postgresql://user:password@host:5432/dbname"
        )
    app_env = os.environ.get("APP_ENV", "production")
    if app_env == "production":
        # Bounded QueuePool (SQLAlchemy default class). Safe here because the app
        # runs plain-thread gthread workers (NOT gevent/eventlet), and every
        # request returns its session via teardown_appcontext -> SessionFactory.remove().
        # Reusing connections removes per-request connect/auth/TLS churn under load.
        # Budget: workers * (pool_size + max_overflow) must stay under Postgres
        # max_connections (e.g. 4 workers * 12 = 48, well under the 100 default).
        return create_engine(
            url,
            pool_size=8,
            max_overflow=4,
            pool_pre_ping=True,
            pool_recycle=300,
        )
    return create_engine(url, pool_size=5, max_overflow=10, pool_pre_ping=True)


def _setup_search_indexes(engine) -> None:
    """Create pg_trgm extension and GIN indexes for fast LIKE/ILIKE searches.
    All statements use IF NOT EXISTS – safe to call on every startup."""
    ddl = [
        "CREATE EXTENSION IF NOT EXISTS pg_trgm",
        "CREATE INDEX IF NOT EXISTS idx_files_filename_trgm    ON files USING GIN (filename    gin_trgm_ops)",
        "CREATE INDEX IF NOT EXISTS idx_files_relpath_trgm     ON files USING GIN (relative_path gin_trgm_ops)",
        "CREATE INDEX IF NOT EXISTS idx_files_transcript_trgm  ON files USING GIN (transcript  gin_trgm_ops)",
        "CREATE INDEX IF NOT EXISTS idx_files_basefolder        ON files (basefolder)",
        "CREATE INDEX IF NOT EXISTS idx_files_performance_date  ON files (performance_date)",
        "CREATE INDEX IF NOT EXISTS idx_files_filetype          ON files (filetype)",
    ]
    _run_ddl(engine, ddl)


def _setup_search_log_schema(engine) -> None:
    """Keep search-log schema compatible when the app starts after small changes."""
    ddl = [
        "ALTER TABLE search_log ADD COLUMN IF NOT EXISTS device_id TEXT",
        "ALTER TABLE search_log ADD COLUMN IF NOT EXISTS daterange TEXT",
    ]
    _run_ddl(engine, ddl)


def _setup_file_index_schema(engine) -> None:
    """Keep file-index schema compatible when the app starts after small changes."""
    ddl = [
        "ALTER TABLE files ADD COLUMN IF NOT EXISTS capture_time TIMESTAMP",
        "ALTER TABLE files ADD COLUMN IF NOT EXISTS fingerprint TEXT",
        "ALTER TABLE files ADD COLUMN IF NOT EXISTS mtime DOUBLE PRECISION",
        "CREATE INDEX IF NOT EXISTS idx_files_hitcount ON files (hitcount)",
        "CREATE INDEX IF NOT EXISTS idx_files_fingerprint ON files (fingerprint)",
    ]
    _run_ddl(engine, ddl)


def _setup_file_path_fingerprint_schema(engine) -> None:
    """Keep path->fingerprint lookup schema compatible for offline fallback."""
    ddl = [
        "CREATE TABLE IF NOT EXISTS file_path_fingerprints (relative_path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
        "ALTER TABLE file_path_fingerprints ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ",
        "UPDATE file_path_fingerprints SET updated_at = NOW() WHERE updated_at IS NULL",
        "ALTER TABLE file_path_fingerprints ALTER COLUMN updated_at SET DEFAULT NOW()",
        "ALTER TABLE file_path_fingerprints ALTER COLUMN updated_at SET NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_file_path_fingerprints_fingerprint ON file_path_fingerprints (fingerprint)",
    ]
    _run_ddl(engine, ddl)


def _setup_file_access_log_schema(engine) -> None:
    """Keep file-access-log schema compatible when the app starts after small changes."""
    ddl = [
        "ALTER TABLE file_access_log ADD COLUMN IF NOT EXISTS category TEXT",
        "ALTER TABLE file_access_log ADD COLUMN IF NOT EXISTS fingerprint TEXT",
        "ALTER TABLE file_access_log ADD COLUMN IF NOT EXISTS ip_version SMALLINT",
        "CREATE INDEX IF NOT EXISTS idx_file_access_log_fingerprint ON file_access_log (fingerprint)",
    ]
    _run_ddl(engine, ddl)


engine = _build_engine()
try:
    from models import Base
    Base.metadata.create_all(engine)
    _setup_file_index_schema(engine)
    _setup_file_path_fingerprint_schema(engine)
    _setup_search_log_schema(engine)
    _setup_file_access_log_schema(engine)
except Exception:
    # Non-fatal during startup/migration if the database is not ready yet.
    pass

SessionFactory = scoped_session(sessionmaker(bind=engine))

try:
    _setup_search_indexes(engine)
except Exception:
    # Non-fatal: indexes may already exist or the extension may be unavailable.
    pass
