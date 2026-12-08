"""SQLite schema for the control plane."""
import os
import sqlite3
from contextlib import contextmanager

from app.core.config import private_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_sessions (
    sid_hash TEXT PRIMARY KEY, username TEXT NOT NULL, expires_at INTEGER NOT NULL,
    credential_id TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_expires ON auth_sessions(expires_at);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, endpoint TEXT UNIQUE, preset_id TEXT NOT NULL,
    driver TEXT NOT NULL, gpu TEXT, high_mem INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL, created_at REAL NOT NULL, ready_at REAL, stopped_at REAL,
    error TEXT, idle_seconds INTEGER NOT NULL, ttl_seconds INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
    prompt_id TEXT NOT NULL, node_id TEXT NOT NULL, remote_subfolder TEXT NOT NULL,
    remote_filename TEXT NOT NULL, filename TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
    width INTEGER, height INTEGER, prompt_summary TEXT, metadata_path TEXT,
    created_at REAL NOT NULL, deleted_at REAL,
    UNIQUE(session_id, prompt_id, node_id, remote_subfolder, remote_filename)
);
CREATE INDEX IF NOT EXISTS artifact_created ON artifacts(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS artifact_session ON artifacts(session_id, created_at DESC);
CREATE TABLE IF NOT EXISTS cu_snapshots (
    id INTEGER PRIMARY KEY, created_at REAL NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY, created_at REAL NOT NULL, action TEXT NOT NULL,
    subject TEXT, details TEXT NOT NULL
);
PRAGMA user_version = 1;
"""


class Database:
    def __init__(self, path):
        self.path = path
        private_dir(path.parent)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()
