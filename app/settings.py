import errno
import json
import logging
import os
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import PositiveInt, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import labels

ROOT = Path(__file__).resolve().parent.parent


class ImportSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_ignore_empty=True, extra="ignore"
    )
    RETENTION_DAYS: PositiveInt = 90
    MAX_BATCH_BYTES: PositiveInt = 2 * 1024**3
    MAX_EXPANDED_BYTES: PositiveInt = 20 * 1024**3
    MAX_FILE_BYTES: PositiveInt = 256 * 1024**2
    MAX_BATCH_FILES: PositiveInt = 2000
    MAX_ARCHIVE_DEPTH: PositiveInt = 5
    DISK_WARN_PERCENT: PositiveInt = 85
    DISK_STOP_PERCENT: PositiveInt = 90

    @model_validator(mode="after")
    def check_disk_limits(self):
        if not self.DISK_WARN_PERCENT < self.DISK_STOP_PERCENT < 100:
            raise ValueError(
                "磁盘阈值须满足 0 < DISK_WARN_PERCENT < DISK_STOP_PERCENT < 100"
            )
        return self


DATA = Path(os.getenv("FIELD_DATA", ROOT / ".data"))
CONFIG = Path(os.getenv("PROJECT_CONFIG", ROOT / "config/projects.json"))
ZONE = ZoneInfo(os.getenv("FIELD_TZ", "Asia/Shanghai"))
_limits = ImportSettings()
KEEP = _limits.RETENTION_DAYS
READ_BYTES = int(os.getenv("READ_BYTES", "16384"))
MAX_UPLOAD = _limits.MAX_BATCH_BYTES
MAX_EXPANDED = _limits.MAX_EXPANDED_BYTES
MAX_FILE = _limits.MAX_FILE_BYTES
MAX_FILES = _limits.MAX_BATCH_FILES
MAX_ARCHIVE_DEPTH = _limits.MAX_ARCHIVE_DEPTH
DISK_WARN = _limits.DISK_WARN_PERCENT
DISK_STOP = _limits.DISK_STOP_PERCENT
_reserve_lock = threading.Lock()


def disk_full(exc):
    if isinstance(exc, OSError):
        return exc.errno in (errno.ENOSPC, errno.EDQUOT)
    code = getattr(exc, "sqlite_errorcode", None)
    return code == sqlite3.SQLITE_FULL or (
        code
        in (
            sqlite3.SQLITE_IOERR_SHMSIZE,
            sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_IOERR_WRITE,
        )
        and shutil.disk_usage(DATA).free < 1024**2
    )


def maintain_reserve(*, create=True):
    """Leave SQLite room to open WAL/SHM and persist deletion requests."""
    path = DATA / ".cleanup-reserve"
    with _reserve_lock:
        usage = shutil.disk_usage(DATA)
        size = min(64 * 1024**2, usage.total // 16)
        if usage.free < size // 4:
            path.unlink(missing_ok=True)
            return
        if (
            not create
            or (usage.total - usage.free + size) * 100 >= DISK_STOP * usage.total
        ):
            return
        if path.exists() and path.stat().st_size == size:
            return
        try:
            # A sparse file would free no blocks in an emergency.
            with path.open("wb") as f:
                if hasattr(os, "posix_fallocate"):
                    os.posix_fallocate(f.fileno(), 0, size)
                else:
                    block = bytes(1024**2)
                    for start in range(0, size, len(block)):
                        f.write(block[: size - start])
        except OSError as exc:
            path.unlink(missing_ok=True)
            logging.getLogger(__name__).warning("无法预留清理空间 %s", exc)


def projects():
    return json.loads(CONFIG.read_text())


def uid():
    return uuid4().hex


def now():
    return datetime.now(ZONE)


def deadline(at):
    return datetime.combine(
        at.astimezone(ZONE).date() + timedelta(days=KEEP), time.min, ZONE
    ).timestamp()


@contextmanager
def database():
    maintain_reserve(create=False)
    db = sqlite3.connect(DATA / "ledger.sqlite", timeout=60)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            yield db
    finally:
        db.close()


def setup():
    DATA.mkdir(parents=True, exist_ok=True)
    maintain_reserve()
    for folder in ("incoming", "pieces", "svn", "svn-auth"):
        (DATA / folder).mkdir(parents=True, exist_ok=True)
    with database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
          CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, project TEXT, created REAL);
          CREATE INDEX IF NOT EXISTS batches_time ON batches(created, id);
          CREATE TABLE IF NOT EXISTS batch_deletions(
            batch TEXT PRIMARY KEY REFERENCES batches(id) ON DELETE CASCADE);
          CREATE TABLE IF NOT EXISTS index_reclaim(
            id INTEGER PRIMARY KEY CHECK(id=1), needs_space INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS files(
            id TEXT PRIMARY KEY, batch TEXT, path TEXT, shop TEXT DEFAULT '', tags TEXT DEFAULT '[]',
            source_hint TEXT DEFAULT '', status TEXT, error TEXT DEFAULT '', note TEXT DEFAULT '',
            size INTEGER DEFAULT 0, version TEXT, kind TEXT DEFAULT '', created REAL,
            instance TEXT NOT NULL DEFAULT '');
          CREATE INDEX IF NOT EXISTS files_batch ON files(batch);
          CREATE INDEX IF NOT EXISTS files_status ON files(status);
          CREATE INDEX IF NOT EXISTS files_version ON files(version);
          CREATE TABLE IF NOT EXISTS file_deletions(
            file_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE);
          CREATE VIEW IF NOT EXISTS cleanup_batches AS
            SELECT batch FROM batch_deletions
            UNION SELECT f.batch FROM file_deletions d JOIN files f ON f.id=d.file_id;
          CREATE TABLE IF NOT EXISTS archive_manifests(
            project TEXT, format TEXT, size INTEGER, digest TEXT, rules INTEGER,
            payload TEXT NOT NULL, checksum TEXT NOT NULL, created REAL NOT NULL,
            PRIMARY KEY(project,format,size,digest,rules));
          CREATE INDEX IF NOT EXISTS archive_age ON archive_manifests(created);
          CREATE TABLE IF NOT EXISTS archive_inputs(
            file_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
            pack_id TEXT NOT NULL, name TEXT NOT NULL, depth INTEGER NOT NULL,
            pack_digest TEXT NOT NULL, position INTEGER NOT NULL, log_digest TEXT NOT NULL,
            UNIQUE(pack_id,position));
          CREATE TABLE IF NOT EXISTS versions(
            id TEXT PRIMARY KEY, origin TEXT, gen TEXT, size INTEGER, digest TEXT, lines INTEGER,
            created REAL, UNIQUE(origin,digest));
          CREATE INDEX IF NOT EXISTS versions_origin ON versions(origin,size);
          CREATE INDEX IF NOT EXISTS versions_gen ON versions(gen);
          CREATE TABLE IF NOT EXISTS pieces(
            gen TEXT, start INTEGER, stop INTEGER, line INTEGER, expiry REAL, id TEXT PRIMARY KEY);
          CREATE INDEX IF NOT EXISTS pieces_gen ON pieces(gen,start);
          CREATE TABLE IF NOT EXISTS missing_pieces(
            id TEXT PRIMARY KEY REFERENCES pieces(id) ON DELETE CASCADE);
          CREATE TABLE IF NOT EXISTS anchors(gen TEXT, line INTEGER, pos INTEGER, PRIMARY KEY(gen,line));
          CREATE TABLE IF NOT EXISTS publication(id INTEGER PRIMARY KEY CHECK(id=1), committed INTEGER,
            published INTEGER, preparing INTEGER);
          INSERT OR IGNORE INTO publication(id,committed,published,preparing) VALUES(1,0,0,0);
        """)
        if not any(
            r["name"] == "preparing_file"
            for r in db.execute("PRAGMA table_info(publication)")
        ):
            db.execute("ALTER TABLE publication ADD COLUMN preparing_file TEXT")
        if not any(
            r["name"] == "instance" for r in db.execute("PRAGMA table_info(files)")
        ):
            db.execute("ALTER TABLE files ADD COLUMN instance TEXT NOT NULL DEFAULT ''")
        config = projects()
        labels.setup(db, config)
        db.execute("""CREATE TABLE IF NOT EXISTS projects(
            project_key TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
            deleted INTEGER NOT NULL DEFAULT 0)""")
        # Existing names are already part of the immutable log origin and SVN mapping.
        db.executemany(
            "INSERT OR IGNORE INTO projects(project_key, name) VALUES(?, ?)",
            [(name, name) for name in config],
        )
        db.execute("""INSERT OR IGNORE INTO projects(project_key, name, deleted)
                      SELECT DISTINCT project, project, 1 FROM batches""")
