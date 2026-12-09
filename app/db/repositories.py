"""Database operations used by HTTP handlers and lifecycle tasks."""
import hmac
import json
import time
from uuid import uuid4

AUDIT_INSERT = "INSERT INTO audit_events(created_at,action,subject,details) VALUES (?,?,?,?)"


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

    @staticmethod
    def _put_state(db, values):
        db.executemany("INSERT INTO kv_state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       ((key, json.dumps(value)) for key, value in values.items()))

    def update_state(self, values, *, remove=()):
        with self.db.connection() as db:
            self._put_state(db, values)
            db.executemany("DELETE FROM kv_state WHERE key=?", ((key,) for key in remove))

    def add_auth(self, sid_hash, username, expires, credential_id,
                 valid_credential_ids: tuple[str, ...] | str | None = None, *, revoke_sid_hashes=(), audit_event=None):
        valid = credential_id if valid_credential_ids is None else valid_credential_ids
        valid = (valid,) if isinstance(valid, str) else valid
        if not valid or credential_id not in valid:
            raise ValueError("invalid credential_id")
        placeholders = ",".join("?" for _ in valid)
        now = time.time()
        with self.db.connection() as db:
            db.execute(f"DELETE FROM auth_sessions WHERE expires_at<=? OR credential_id NOT IN ({placeholders})",
                       (now, *valid))
            if revoke_sid_hashes:
                db.executemany("DELETE FROM auth_sessions WHERE sid_hash=?", ((sid,) for sid in revoke_sid_hashes))
            db.execute("INSERT INTO auth_sessions VALUES (?, ?, ?, ?, ?)",
                       (sid_hash, username, expires, credential_id, now))
            if audit_event is not None:
                action, details = audit_event
                db.execute(AUDIT_INSERT, (now, action, username, json.dumps(details)))

    def get_auth(self, sid_hash, expires, valid_credential_ids: tuple[str, ...] | str):
        valid = (valid_credential_ids,) if isinstance(valid_credential_ids, str) else valid_credential_ids
        if not valid:
            return None
        placeholders = ",".join("?" for _ in valid)
        return self._one("SELECT username, expires_at, credential_id FROM auth_sessions "
                         f"WHERE sid_hash=? AND expires_at=? AND credential_id IN ({placeholders}) AND expires_at>?",
                         (sid_hash, expires, *valid, time.time()))

    def revoke_auth(self, sid_hash):
        self._write("DELETE FROM auth_sessions WHERE sid_hash=?", (sid_hash,))

    def put_oidc_tx(self, state_hash, payload, *, max_pending=64) -> bool:
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM kv_state WHERE key >= 'oidc_tx:' AND key < 'oidc_tx;' "
                       "AND CASE WHEN json_valid(value) THEN COALESCE(json_extract(value, '$.expires_at') <= ?, 1) "
                       "ELSE 1 END", (time.time(),))
            pending = db.execute("SELECT COUNT(*) FROM kv_state WHERE key >= 'oidc_tx:' AND key < 'oidc_tx;'").fetchone()[0]
            if pending >= max_pending:
                return False
            return bool(db.execute("INSERT INTO kv_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                                   (f"oidc_tx:{state_hash}", json.dumps(payload))).rowcount)

    def consume_oidc_tx(self, state_hash, bind_hashes) -> tuple[str, dict | None]:
        key = f"oidc_tx:{state_hash}"
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
            if row is None:
                return "missing", None
            payload = json.loads(row["value"])
            if not any(hmac.compare_digest(payload["bind_hash"], candidate) for candidate in bind_hashes):
                return "mismatch", None
            db.execute("DELETE FROM kv_state WHERE key=?", (key,))
            if payload["expires_at"] <= time.time():
                return "expired", payload
            return "ok", payload

    def save_session(self, session, *, state_values=None):
        columns = ("id", "name", "endpoint", "preset_id", "driver", "gpu", "high_mem", "state", "created_at",
                   "ready_at", "stopped_at", "error", "idle_seconds", "ttl_seconds", "slot")
        slot = session.get("slot") or ("text" if session.get("driver") == "llama_cpp" else "image")
        values = {**session, "slot": slot}
        keys = ", ".join(columns)
        assignments = ", ".join(f"{key}=excluded.{key}" for key in columns[1:])
        with self.db.connection() as db:
            db.execute(f"INSERT INTO sessions ({keys}) VALUES ({','.join('?' for _ in columns)}) "
                       f"ON CONFLICT(id) DO UPDATE SET {assignments}", tuple(values.get(key) for key in columns))
            if state_values:
                self._put_state(db, state_values)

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
        self._write(AUDIT_INSERT, (time.time(), action, subject, json.dumps(details or {})))

    def create_conversation(self, conversation=None, **fields):
        values = {**(conversation or {}), **fields}
        now = time.time()
        values.setdefault("id", str(uuid4()))
        values.setdefault("title", "New conversation")
        values.setdefault("created_at", now)
        values.setdefault("updated_at", now)
        with self.db.connection() as db:
            self._insert_chat(db, "chat_conversations", values)
            return self._chat_row(db, "chat_conversations", values["id"])

    def get_conversation(self, conversation_id):
        return self._one("SELECT * FROM chat_conversations WHERE id=?", (conversation_id,))

    def list_conversations(self, *, limit=50, offset=0, archived=False, pinned=None, query=None):
        filters, values = [], []
        for key, value in (("archived", archived), ("pinned", pinned)):
            if value is not None:
                filters.append(f"c.{key}=?")
                values.append(value)
        if query:
            filters.append("""(instr(lower(c.title), lower(?)) > 0 OR EXISTS (
                SELECT 1 FROM chat_messages AS m WHERE m.conversation_id=c.id
                AND (instr(lower(m.content), lower(?)) > 0 OR instr(lower(m.reasoning_content), lower(?)) > 0)
            ))""")
            values.extend((query, query, query))
        where = "WHERE " + " AND ".join(filters) if filters else ""
        with self.db.connection() as db:
            db.execute("BEGIN")
            total = db.execute(f"SELECT count(*) FROM chat_conversations AS c {where}", values).fetchone()[0]
            rows = db.execute(f"""SELECT c.*, coalesce((
                                  SELECT substr(m.content, 1, 160) FROM chat_messages AS m
                                  WHERE m.conversation_id=c.id ORDER BY m.seq DESC LIMIT 1
                              ), '') AS last_message_preview FROM chat_conversations AS c {where} """
                              "ORDER BY c.pinned DESC, c.updated_at DESC, c.id LIMIT ? OFFSET ?",
                              (*values, limit, offset))
            return [dict(row) for row in rows], total

    def update_conversation(self, conversation_id, changes=None, **fields):
        values = {**(changes or {}), **fields, "updated_at": time.time()}
        with self.db.connection() as db:
            self._update_chat(db, "chat_conversations", conversation_id, values)
            return self._chat_row(db, "chat_conversations", conversation_id)

    def delete_conversation(self, conversation_id):
        return bool(self._write("DELETE FROM chat_conversations WHERE id=?", (conversation_id,)))

    def get_message(self, message_id, *, conversation_id=None):
        if conversation_id is None:
            return self._one("SELECT * FROM chat_messages WHERE id=?", (message_id,))
        return self._one("SELECT * FROM chat_messages WHERE id=? AND conversation_id=?", (message_id, conversation_id))

    def list_messages(self, conversation_id, *, limit=-1, offset=0, query=None, before_seq=None, newest=False):
        with self.db.connection() as db:
            return self._list_chat_messages(db, conversation_id, limit=limit, offset=offset, query=query,
                                            before_seq=before_seq, newest=newest)

    def get_chat_history(self, conversation_id, *, limit=-1, before_seq=None, newest=False):
        with self.db.connection() as db:
            db.execute("BEGIN")
            conversation = self._chat_row(db, "chat_conversations", conversation_id)
            if conversation is None:
                return None, []
            messages = self._list_chat_messages(db, conversation_id, limit=limit, before_seq=before_seq, newest=newest)
            return conversation, messages

    @staticmethod
    def _list_chat_messages(db, conversation_id, *, limit, offset=0, query=None, before_seq=None, newest=False):
        sql = "SELECT * FROM chat_messages WHERE conversation_id=?"
        values = [conversation_id]
        if query:
            sql += " AND (instr(lower(content), lower(?)) > 0 OR instr(lower(reasoning_content), lower(?)) > 0)"
            values.extend((query, query))
        if before_seq is not None:
            sql += " AND seq<?"
            values.append(before_seq)
        order = "DESC" if newest else "ASC"
        return [dict(row) for row in db.execute(f"{sql} ORDER BY seq {order} LIMIT ? OFFSET ?",
                                                (*values, limit, offset))]

    def create_message(self, conversation_id, message=None, **fields):
        values = {**(message or {}), **fields}
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._append_message(db, conversation_id, values)
            self._recount_chat(db, conversation_id)
            return row

    def update_message(self, message_id, changes=None, *, expected_status=None, **fields):
        values = {**(changes or {}), **fields}
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._chat_row(db, "chat_messages", message_id)
            if row is None or (expected_status is not None and row["status"] != expected_status):
                return None
            self._update_chat(db, "chat_messages", message_id, values)
            self._recount_chat(db, row["conversation_id"])
            return self._chat_row(db, "chat_messages", message_id)

    def delete_message(self, message_id, *, truncate_after=False):
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._chat_row(db, "chat_messages", message_id)
            if row is None:
                return False
            if truncate_after:
                db.execute("DELETE FROM chat_messages WHERE conversation_id=? AND seq>=?",
                           (row["conversation_id"], row["seq"]))
            else:
                db.execute("DELETE FROM chat_messages WHERE id=?", (message_id,))
            self._recount_chat(db, row["conversation_id"])
            return True

    def truncate_messages(self, conversation_id, after_seq):
        with self.db.connection() as db:
            deleted = db.execute("DELETE FROM chat_messages WHERE conversation_id=? AND seq>?",
                                 (conversation_id, after_seq)).rowcount
            if deleted:
                self._recount_chat(db, conversation_id)
            return deleted

    def prepare_generation(self, conversation_id, *, assistant=None, user=None, title=None):
        """Append a user turn and its streaming assistant row in one transaction."""
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_no_stream(db, conversation_id)
            prompt = None
            if user is not None:
                prompt = self._append_message(db, conversation_id, {**user, "role": "user", "status": "completed"})
                if prompt["seq"] == 1 and title is not None:
                    self._set_chat_auto_title(db, conversation_id, title)
            reply = self._append_message(db, conversation_id, {
                **(assistant or {}), "role": "assistant", "status": "streaming",
            })
            self._recount_chat(db, conversation_id)
            return prompt, reply

    def prepare_edit(self, conversation_id, message_id, content, *, assistant=None, title=None):
        """Edit a user turn, discard its successors, and append a streaming reply."""
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            prompt = self._chat_row(db, "chat_messages", message_id)
            if prompt is None or prompt["conversation_id"] != conversation_id or prompt["role"] != "user":
                return None
            self._require_no_stream(db, conversation_id)
            self._update_chat(db, "chat_messages", message_id, {"content": content})
            if prompt["seq"] == 1 and title is not None:
                self._set_chat_auto_title(db, conversation_id, title)
            db.execute("DELETE FROM chat_messages WHERE conversation_id=? AND seq>?", (conversation_id, prompt["seq"]))
            reply = self._append_message(db, conversation_id, {**(assistant or {}), "role": "assistant", "status": "streaming"})
            self._recount_chat(db, conversation_id)
            return self._chat_row(db, "chat_messages", message_id), reply

    def prepare_regeneration(self, conversation_id, message_id, *, assistant=None):
        """Replace an assistant turn and its successors with a streaming reply."""
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            reply = self._chat_row(db, "chat_messages", message_id)
            if reply is None or reply["conversation_id"] != conversation_id or reply["role"] != "assistant":
                return None
            self._require_no_stream(db, conversation_id)
            db.execute("DELETE FROM chat_messages WHERE conversation_id=? AND seq>=?", (conversation_id, reply["seq"]))
            replacement = self._append_message(db, conversation_id, {
                **(assistant or {}), "seq": reply["seq"], "role": "assistant", "status": "streaming",
            })
            self._recount_chat(db, conversation_id)
            return replacement

    def recover_streaming_messages(self):
        now = time.time()
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            conversations = db.execute("SELECT DISTINCT conversation_id FROM chat_messages WHERE status='streaming'").fetchall()
            affected = db.execute("UPDATE chat_messages SET status='stopped', finish_reason='interrupted', "
                                  "error_code='server_restarted', completed_at=? WHERE status='streaming'",
                                  (now,)).rowcount
            for row in conversations:
                self._recount_chat(db, row["conversation_id"], now)
            return affected

    def recover_conversation_streaming(self, conversation_id, error_code="persistence_failed"):
        now = time.time()
        with self.db.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            affected = db.execute(
                "UPDATE chat_messages SET status='stopped', finish_reason='interrupted', "
                "error_code=?, completed_at=? WHERE conversation_id=? AND status='streaming'",
                (error_code, now, conversation_id),
            ).rowcount
            if affected:
                self._recount_chat(db, conversation_id, now)
            return affected

    @staticmethod
    def _set_chat_auto_title(db, conversation_id, title):
        db.execute("UPDATE chat_conversations SET title=? WHERE id=? AND title_locked=0", (title, conversation_id))

    @staticmethod
    def _require_no_stream(db, conversation_id):
        if db.execute("SELECT 1 FROM chat_messages WHERE conversation_id=? AND status='streaming'",
                      (conversation_id,)).fetchone():
            raise ValueError("conversation_streaming")

    @staticmethod
    def _chat_row(db, table, row_id):
        row = db.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _chat_values(table, values, *, insert=False):
        allowed = {"title", "title_locked", "preset_id", "system_prompt", "sampling_json", "enable_thinking",
                   "pinned", "archived", "updated_at"} if table == "chat_conversations" else {
            "content", "reasoning_content", "status", "error_code", "session_id", "preset_id", "model_alias", "gpu",
            "prompt_tokens", "completion_tokens", "reasoning_tokens", "total_tokens", "prompt_ms", "predicted_ms",
            "prompt_per_second", "tokens_per_second", "finish_reason", "sampling_json", "completed_at",
        }
        if insert:
            allowed |= {"id", "created_at"}
            if table == "chat_messages":
                allowed |= {"conversation_id", "seq", "role"}
        if values.keys() - allowed:
            raise ValueError("unknown chat repository fields")
        if "sampling_json" in values and isinstance(values["sampling_json"], dict):
            values = {**values, "sampling_json": json.dumps(values["sampling_json"], allow_nan=False)}
        return values

    def _insert_chat(self, db, table, values):
        values = self._chat_values(table, values, insert=True)
        columns = ", ".join(values)
        placeholders = ",".join("?" for _ in values)
        db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))

    def _update_chat(self, db, table, row_id, values):
        values = self._chat_values(table, values)
        if values:
            assignments = ", ".join(f"{key}=?" for key in values)
            db.execute(f"UPDATE {table} SET {assignments} WHERE id=?", (*values.values(), row_id))

    def _append_message(self, db, conversation_id, values):
        now = time.time()
        row = {**values, "conversation_id": conversation_id}
        row.setdefault("id", str(uuid4()))
        row.setdefault("created_at", now)
        if "seq" not in row:
            row["seq"] = db.execute("SELECT coalesce(max(seq), 0)+1 FROM chat_messages WHERE conversation_id=?",
                                    (conversation_id,)).fetchone()[0]
        if row.get("status") != "streaming":
            row.setdefault("completed_at", now)
        self._insert_chat(db, "chat_messages", row)
        return self._chat_row(db, "chat_messages", row["id"])

    @staticmethod
    def _recount_chat(db, conversation_id, now=None):
        db.execute("""
            UPDATE chat_conversations SET (message_count, total_tokens, last_message_at) = (
                SELECT count(*), coalesce(sum(total_tokens), 0), max(created_at)
                FROM chat_messages WHERE conversation_id=?
            ), updated_at=?
            WHERE id=?
        """, (conversation_id, time.time() if now is None else now, conversation_id))
