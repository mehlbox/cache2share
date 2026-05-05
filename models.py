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
    site             = Column(Text, nullable=True)
    transcript       = Column(Text, nullable=True)
    hitcount         = Column(Integer, default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint("relative_path", "filename", name="uq_rel_path_filename"),
        Index("idx_files_hitcount", "hitcount"),
    )


class FileAccessLog(Base):
    """Anonymous file-access log entry (table: file_access_log)."""
    __tablename__ = "file_access_log"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    timestamp  = Column(DateTime(timezone=True), nullable=False)
    rel_path   = Column(Text, nullable=True)
    filesize   = Column(Integer, nullable=True)
    mime       = Column(Text, nullable=True)
    city       = Column(Text, nullable=True)
    country    = Column(Text, nullable=True)
    user_agent = Column(Text, nullable=True)
    device_id  = Column(Text, nullable=True)
    cached     = Column(Boolean, nullable=True)
    latitude   = Column(Float, nullable=True)
    longitude  = Column(Float, nullable=True)


class SearchLog(Base):
    """Search submissions for admin review (table: search_log)."""
    __tablename__ = "search_log"

    id                 = Column(Integer, primary_key=True, autoincrement=True)
    timestamp          = Column(DateTime(timezone=True), nullable=False)
    query              = Column(Text, nullable=True)
    category           = Column(Text, nullable=True)
    folder             = Column(Text, nullable=True)
    datefrom           = Column(Text, nullable=True)
    dateto             = Column(Text, nullable=True)
    filetypes          = Column(Text, nullable=True)
    include_transcript = Column(Boolean, nullable=False, default=False)
    result_count       = Column(Integer, nullable=True)
    status             = Column(Text, nullable=True)
    error              = Column(Text, nullable=True)
    device_id          = Column(Text, nullable=True)
    user_agent         = Column(Text, nullable=True)
