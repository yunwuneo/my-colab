"""Reopen legacy and future SQLite files without touching application state."""

import json
import sqlite3
from contextlib import closing

import pytest

from app.db.database import Database, SCHEMA
from app.db.repositories import Repositories


def test_v1_to_v2_migration_preserves_existing_rows_and_is_idempotent(tmp_path):
    path = tmp_path / "migration.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        db.execute("PRAGMA user_version = 1")
        db.executemany(
            """INSERT INTO sessions
               (id, name, endpoint, preset_id, driver, state, created_at, idle_seconds, ttl_seconds)
               VALUES (?, ?, ?, ?, ?, 'READY', 42, 480, 7200)""",
            [("image-id", "image", "runtime-a", "pure-comfyui", "comfyui"),
             ("text-id", "text", "runtime-b", "qwen3-8b-abliterated", "llama_cpp")],
        )
        db.execute("INSERT INTO kv_state VALUES (?, ?)", ("active_endpoint", json.dumps("runtime-a")))

    migrated = Database(path)
    repo = Repositories(migrated)
    conv = repo.create_conversation({"title": "Migration test"})
    repo.create_message(conv["id"], {"role": "assistant", "session_id": "text-id", "content": "preserved"})

    with Database(path).connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert [tuple(row) for row in db.execute("SELECT id, slot, endpoint FROM sessions ORDER BY id")] == [
            ("image-id", "image", "runtime-a"), ("text-id", "text", "runtime-b"),
        ]
        assert db.execute("SELECT count(*) FROM pragma_table_info('sessions') WHERE name='slot'").fetchone()[0] == 1
        assert tuple(db.execute("SELECT content, session_id FROM chat_messages").fetchone()) == ("preserved", "text-id")
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert Repositories(Database(path)).get("active_endpoint") == "runtime-a"


def test_future_schema_is_rejected_without_rewriting_tables(tmp_path):
    path = tmp_path / "future.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE future_record (note TEXT)")
        db.execute("INSERT INTO future_record VALUES ('retain me')")
        db.execute("PRAGMA user_version = 3")
    with pytest.raises(RuntimeError, match="unsupported_db_schema_version"):
        Database(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (3,)
        assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [("future_record",)]
        assert db.execute("SELECT note FROM future_record").fetchall() == [("retain me",)]
