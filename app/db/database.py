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
"""


SCHEMA_V2 = """
CREATE INDEX IF NOT EXISTS sessions_slot_created ON sessions(slot, created_at DESC);
CREATE TABLE IF NOT EXISTS chat_conversations (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, title_locked INTEGER NOT NULL DEFAULT 0,
    preset_id TEXT, system_prompt TEXT NOT NULL DEFAULT '', sampling_json TEXT NOT NULL DEFAULT '{}',
    enable_thinking INTEGER, pinned INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0,
    last_message_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_conv_list ON chat_conversations(archived, pinned DESC, updated_at DESC, id);
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL, role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL DEFAULT '', reasoning_content TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed', error_code TEXT,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    preset_id TEXT, model_alias TEXT, gpu TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
    reasoning_tokens INTEGER, total_tokens INTEGER, prompt_ms REAL, predicted_ms REAL,
    prompt_per_second REAL, tokens_per_second REAL, finish_reason TEXT, sampling_json TEXT,
    created_at REAL NOT NULL, completed_at REAL,
    UNIQUE(conversation_id, seq)
);
CREATE INDEX IF NOT EXISTS chat_msg_conv_seq ON chat_messages(conversation_id, seq);
CREATE INDEX IF NOT EXISTS chat_msg_streaming ON chat_messages(conversation_id) WHERE status = 'streaming';
"""


def _apply_schema(db, schema):
    # executescript may commit before executing DDL, so execute each statement in the current transaction.
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)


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
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise RuntimeError("unsupported_db_schema_version")
            if version == 0:
                _apply_schema(db, SCHEMA)
                db.execute("PRAGMA user_version = 1")
            if version <= 1:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
                if "slot" not in columns:
                    db.execute("ALTER TABLE sessions ADD COLUMN slot TEXT NOT NULL DEFAULT 'image' "
                               "CHECK (slot IN ('image', 'text'))")
                db.execute("UPDATE sessions SET slot = 'text' WHERE driver = 'llama_cpp'")
                _apply_schema(db, SCHEMA_V2)
                db.execute("PRAGMA user_version = 2")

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
