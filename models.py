from datetime import datetime, timezone

from sqlalchemy import Column, Integer, Text, Boolean, Float, Date, DateTime, Index, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


class FileIndexEntry(Base):
    """One row per indexed file (table: files)."""
    __tablename__ = "files"

    id               = Column(Integer, primary_key=True, autoincrement=True)
    relative_path    = Column(Text, nullable=True)
    basefolder       = Column(Text, nullable=True)
    filename         = Column(Text, nullable=True)
    filetype         = Column(Text, nullable=True)
    category         = Column(Text, nullable=True)
    titel            = Column(Text, nullable=True)
    name             = Column(Text, nullable=True)
    performance_date = Column(Date, nullable=True)
    capture_time     = Column(DateTime, nullable=True)
    fingerprint      = Column(Text, nullable=True)   # content id (fp2:...), stable across databases
    mtime            = Column(Float, nullable=True)  # st_mtime, cheap "has it changed?" gate for reindex
    transcript       = Column(Text, nullable=True)
    hitcount         = Column(Integer, default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint("relative_path", "filename", name="uq_rel_path_filename"),
        Index("idx_files_hitcount", "hitcount"),
        Index("idx_files_fingerprint", "fingerprint"),
    )


class FilePathFingerprint(Base):
    """Current path -> fingerprint lookup used for offline cache fallback and age tracking of fingerprints."""
    __tablename__ = "file_path_fingerprints"

    relative_path = Column(Text, primary_key=True)
    fingerprint   = Column(Text, nullable=False)
    updated_at    = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        Index("idx_file_path_fingerprints_fingerprint", "fingerprint"),
    )


class FileAccessLog(Base):
    """Anonymous file-access log entry (table: file_access_log)."""
    __tablename__ = "file_access_log"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    timestamp  = Column(DateTime(timezone=True), nullable=False)
    fingerprint = Column(Text, nullable=True)
    rel_path   = Column(Text, nullable=True)
    category   = Column(Text, nullable=True)
    filesize   = Column(Integer, nullable=True)
    mime       = Column(Text, nullable=True)
    city       = Column(Text, nullable=True)
    country    = Column(Text, nullable=True)
    user_agent = Column(Text, nullable=True)
    device_id  = Column(Text, nullable=True)
    cached     = Column(Boolean, nullable=True)
    latitude   = Column(Float, nullable=True)
    longitude  = Column(Float, nullable=True)
    ip_version = Column(Integer, nullable=True)   # 4 or 6; NULL if unknown

    __table_args__ = (
        Index("idx_file_access_log_fingerprint", "fingerprint"),
    )


class SearchLog(Base):
    """Search submissions for admin review (table: search_log)."""
    __tablename__ = "search_log"

    id                 = Column(Integer, primary_key=True, autoincrement=True)
    timestamp          = Column(DateTime(timezone=True), nullable=False)
    query              = Column(Text, nullable=True)
    category           = Column(Text, nullable=True)
    folder             = Column(Text, nullable=True)
    daterange          = Column(Text, nullable=True)
    filetypes          = Column(Text, nullable=True)
    include_transcript = Column(Boolean, nullable=False, default=False)
    result_count       = Column(Integer, nullable=True)
    device_id          = Column(Text, nullable=True)
