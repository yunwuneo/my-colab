"""Database operations used by HTTP handlers and lifecycle tasks."""
import json
import time


class Repositories:
    def __init__(self, database):
        self.db = database

    def _one(self, statement, params=()):
        with self.db.connection() as db:
            row = db.execute(statement, params).fetchone()
            return dict(row) if row is not None else None

    def _write(self, statement, params):
        with self.db.connection() as db:
            return db.execute(statement, params).rowcount

    def get(self, key, default=None):
        row = self._one("SELECT value FROM kv_state WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def put(self, key, value):
        self._write("INSERT INTO kv_state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value)))

    def discard(self, key):
        self._write("DELETE FROM kv_state WHERE key=?", (key,))

    def add_auth(self, sid_hash, username, expires, credential_id):
        now = time.time()
        with self.db.connection() as db:
            db.execute("DELETE FROM auth_sessions WHERE expires_at<=? OR credential_id!=?", (now, credential_id))
            db.execute("INSERT INTO auth_sessions VALUES (?, ?, ?, ?, ?)",
                       (sid_hash, username, expires, credential_id, now))

    def get_auth(self, sid_hash, expires, credential_id):
        return self._one("SELECT username, expires_at FROM auth_sessions WHERE sid_hash=? AND expires_at=? AND credential_id=? AND expires_at>?",
                         (sid_hash, expires, credential_id, time.time()))

    def revoke_auth(self, sid_hash):
        self._write("DELETE FROM auth_sessions WHERE sid_hash=?", (sid_hash,))

    def save_session(self, session):
        columns = ("id", "name", "endpoint", "preset_id", "driver", "gpu", "high_mem", "state", "created_at",
                   "ready_at", "stopped_at", "error", "idle_seconds", "ttl_seconds")
        keys = ", ".join(columns)
        assignments = ", ".join(f"{key}=excluded.{key}" for key in columns[1:])
        self._write(f"INSERT INTO sessions ({keys}) VALUES ({','.join('?' for _ in columns)}) "
                    f"ON CONFLICT(id) DO UPDATE SET {assignments}", tuple(session.get(key) for key in columns))

    def get_session(self, session_id):
        return self._one("SELECT * FROM sessions WHERE id=?", (session_id,))

    def session_for_endpoint(self, endpoint):
        return self._one("SELECT * FROM sessions WHERE endpoint=?", (endpoint,))

    def add_artifact(self, artifact):
        columns = ("id", "session_id", "prompt_id", "node_id", "remote_subfolder", "remote_filename", "filename",
                   "path", "kind", "size_bytes", "sha256", "width", "height", "prompt_summary", "metadata_path", "created_at")
        return bool(self._write(
            f"INSERT INTO artifacts ({', '.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
            "ON CONFLICT(session_id,prompt_id,node_id,remote_subfolder,remote_filename) DO NOTHING",
            tuple(artifact.get(key) for key in columns),
        ))

    def find_artifact(self, session_id, prompt_id, node_id, subfolder, filename):
        return self._one("SELECT id FROM artifacts WHERE session_id=? AND prompt_id=? AND node_id=? "
                         "AND remote_subfolder=? AND remote_filename=?",
                         (session_id, prompt_id, node_id, subfolder, filename))

    def get_artifact(self, artifact_id):
        return self._one("SELECT * FROM artifacts WHERE id=? AND deleted_at IS NULL", (artifact_id,))

    def delete_artifact(self, artifact_id):
        self._write("UPDATE artifacts SET deleted_at=? WHERE id=?", (time.time(), artifact_id))

    def list_artifacts(self, *, limit, offset, session_id=None, kind=None, query=None):
        filters, values = ["deleted_at IS NULL"], []
        for key, value in (("session_id", session_id), ("kind", kind)):
            if value:
                filters.append(f"{key}=?")
                values.append(value)
        if query:
            filters.append("(instr(lower(filename),lower(?)) > 0 OR instr(lower(prompt_summary),lower(?)) > 0)")
            values.extend([query, query])
        condition = " AND ".join(filters)
        with self.db.connection() as db:
            total = db.execute(f"SELECT COUNT(*) FROM artifacts WHERE {condition}", values).fetchone()[0]
            rows = db.execute(f"SELECT * FROM artifacts WHERE {condition} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                              [*values, limit, offset])
            return [dict(row) for row in rows], total

    def add_ccu(self, data):
        self._write("INSERT INTO cu_snapshots(created_at,data) VALUES (?,?)", (time.time(), json.dumps(data)))

    def latest_ccu(self):
        row = self._one("SELECT data FROM cu_snapshots ORDER BY id DESC LIMIT 1")
        return json.loads(row["data"]) if row else None

    def audit(self, action, subject=None, details=None):
        self._write("INSERT INTO audit_events(created_at,action,subject,details) VALUES (?,?,?,?)",
                    (time.time(), action, subject, json.dumps(details or {})))
