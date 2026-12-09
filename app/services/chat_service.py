"""Persistent text conversations and single-flight llama-server streaming."""
import asyncio
import json
import logging
import re
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

import httpx
from anyio import CancelScope
from fastapi import HTTPException

from app.core.events import sse
from app.core.security import safe_filename
from app.models.presets import LlamaSampling
from app.models.schemas import TunnelState
from app.services.session_manager import RUNNING

logger = logging.getLogger(__name__)
MAX_REPLY_CHARS = 512_000
QUEUE_SIZE = 64
PING_SECONDS = 15
CHECKPOINT_SECONDS = 2
KEEPALIVE_SECONDS = 30
FINALIZE_RETRY_DELAYS = (0.05, 0.15, 0.35)
SQLITE_MAX_INT = 2**63 - 1
TIMING_FIELDS = {
    "prompt_ms": "prompt_ms",
    "predicted_ms": "predicted_ms",
    "prompt_per_second": "prompt_per_second",
    "predicted_per_second": "tokens_per_second",
}


@dataclass
class ActiveGeneration:
    reply: dict
    user_message_id: str | None
    title: str
    run_id: str | None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(QUEUE_SIZE + 1))
    text_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(QUEUE_SIZE))
    content: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    length: int = 0
    metrics: dict = field(default_factory=dict)
    finish_reason: str | None = None
    cancel_reason: str | None = None
    consumer_closed: bool = False
    disconnect_waited: bool = False
    upstream_task: asyncio.Task = field(init=False, repr=False)
    finalizer: asyncio.Task = field(init=False, repr=False)

    @property
    def conversation_id(self):
        return self.reply["conversation_id"]

    @property
    def message_id(self):
        return self.reply["id"]

    def text(self):
        return {"content": "".join(self.content), "reasoning_content": "".join(self.reasoning)}

    def info(self):
        result = {key: self.reply[key] for key in ("conversation_id", "seq", "preset_id", "model_alias", "gpu")}
        return {**result, "message_id": self.message_id, "user_message_id": self.user_message_id,
                "started_at": self.reply["created_at"]}


class GenerationInProgress(HTTPException):
    def __init__(self, active):
        super().__init__(409, {"detail": "generation_in_progress",
                               "conversation_id": active.conversation_id, "message_id": active.message_id})


class UpstreamError(Exception):
    """A public error code with no upstream response body."""


def public_conversation(row):
    data = dict(row)
    data["sampling"] = json.loads(data.pop("sampling_json"))
    for key in ("title_locked", "archived", "pinned", "enable_thinking"):
        if data[key] is not None:
            data[key] = bool(data[key])
    return data


def public_message(row):
    data = dict(row)
    sampling = data.pop("sampling_json")
    data["sampling"] = json.loads(sampling) if sampling is not None else None
    return data


def auto_title(content):
    title = " ".join(content.split())
    return title if len(title) <= 40 else title[:40] + "…"


def error_code(status, body):
    body = body.lower()
    if any(marker in body for marker in ("context_length_exceeded", "exceed_context_size_error",
                                         "exceeds the available context", "context size exceeded",
                                         "prompt is too long", "input is too large")):
        return "context_length_exceeded"
    if status in {408, 504}:
        return "generation_timeout"
    if status in {429, 503} or any(marker in body for marker in
                                   ("unavailable_error", "model is loading", "model_loading", "no slot available",
                                    "no slot is available", "server is busy")):
        return "model_loading_or_busy"
    return "generation_failed"


def capture_metrics(active, packet):
    usage = packet.get("usage")
    if isinstance(usage, dict):
        tokens = {key: usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens",
                                                  "reasoning_tokens")}
        details = usage.get("completion_tokens_details")
        if tokens["reasoning_tokens"] is None and isinstance(details, dict):
            tokens["reasoning_tokens"] = details.get("reasoning_tokens")
        active.metrics.update({key: value for key, value in tokens.items()
                               if type(value) is int and 0 <= value <= SQLITE_MAX_INT})
    timings = packet.get("timings")
    if isinstance(timings, dict):
        for source, target in TIMING_FIELDS.items():
            value = timings.get(source)
            if type(value) in (int, float) and 0 <= value <= sys.float_info.max:
                active.metrics[target] = float(value)


class ChatService:
    def __init__(self, settings, repo, presets, coordinator):
        self.repo, self.presets = repo, presets
        self.slot = coordinator.slots["text"]
        self.client = httpx.AsyncClient(
            trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(connect=5.0, read=180.0, write=30.0, pool=5.0),
        )
        self._lock = asyncio.Lock()
        self._active: ActiveGeneration | None = None

    async def startup(self):
        self.repo.recover_streaming_messages()

    async def close(self):
        await self.client.aclose()

    def has_active_generation(self) -> bool:
        return self._active is not None

    def active_conversation_id(self) -> str | None:
        return self._active.conversation_id if self._active else None

    def active_generation_info(self) -> dict | None:
        return self._active.info() if self._active else None

    def service_ready(self):
        return (self.slot.state in RUNNING and self.slot.session is not None
                and self.slot.tunnel.state == TunnelState.CONNECTED and self.slot.tunnel.service_port is not None)

    def status(self):
        session = self.slot.session or {}
        return {"state": self.slot.state, "tunnel_state": self.slot.tunnel.state,
                "service_ready": self.service_ready(), "preset_id": session.get("preset_id"), "gpu": session.get("gpu"),
                "active_generation": self.active_generation_info()}

    def _conversation(self, conv_id):
        row = self.repo.get_conversation(conv_id)
        if row is None:
            raise HTTPException(404, "conversation_not_found")
        return row

    def _message(self, conv_id, msg_id):
        row = self.repo.get_message(msg_id, conversation_id=conv_id)
        if row is None:
            raise HTTPException(404, "message_not_found")
        return row

    def _text_preset(self, preset_id, *, required=True):
        try:
            preset = self.presets.get(preset_id)
        except HTTPException as exc:
            if not required and exc.status_code == 404:
                return None
            raise
        if preset.driver != "llama_cpp":
            raise HTTPException(422, "text_preset_required")
        return preset.llama

    def _conversation_changes(self, payload):
        changes = payload.model_dump(exclude_unset=True)
        if changes.get("preset_id") is not None:
            self._text_preset(changes["preset_id"])
        if "system_prompt" in changes and changes["system_prompt"] is None:
            changes["system_prompt"] = ""
        if "sampling" in changes:
            changes["sampling_json"] = {key: value for key, value in (changes.pop("sampling") or {}).items()
                                        if value is not None}
        for key in ("title", "title_locked", "pinned", "archived"):
            if changes.get(key) is None:
                changes.pop(key, None)
        return changes

    def list_conversations(self, *, query, archived, limit, offset):
        rows, total = self.repo.list_conversations(query=query, archived=archived, limit=limit,
                                                    offset=min(offset, SQLITE_MAX_INT))
        return {"items": [public_conversation(row) for row in rows], "total": total, "limit": limit, "offset": offset}

    def create_conversation(self, payload):
        changes = self._conversation_changes(payload)
        changes["title_locked"] = "title" in changes
        changes.setdefault("title", "新对话")
        return public_conversation(self.repo.create_conversation(changes))

    def update_conversation(self, conv_id, payload):
        self._conversation(conv_id)
        changes = self._conversation_changes(payload)
        if "title" in changes:
            changes.setdefault("title_locked", True)
        return public_conversation(self.repo.update_conversation(conv_id, changes))

    def get_conversation(self, conv_id, *, limit, before_seq):
        if before_seq is not None and before_seq > SQLITE_MAX_INT:
            before_seq = None
        conversation, rows = self.repo.get_chat_history(
            conv_id, limit=min(limit + 1, SQLITE_MAX_INT), before_seq=before_seq, newest=True,
        )
        if conversation is None:
            raise HTTPException(404, "conversation_not_found")
        return {"conversation": public_conversation(conversation),
                "messages": [public_message(row) for row in reversed(rows[:limit])],
                "has_more": len(rows) > limit,
                "active_generation": self.active_generation_info() if self.active_conversation_id() == conv_id else None}

    def _recover_orphaned_stream(self, conv_id):
        if self.active_conversation_id() != conv_id:
            recovered = self.repo.recover_conversation_streaming(conv_id, error_code="persistence_failed")
            if recovered:
                logger.warning("Recovered %d orphaned streaming message(s) in conversation %s", recovered, conv_id)

    async def delete_conversation(self, conv_id):
        async with self._lock:
            if self.active_conversation_id() == conv_id:
                raise GenerationInProgress(self._active)
            self._recover_orphaned_stream(conv_id)
            if not self.repo.delete_conversation(conv_id):
                raise HTTPException(404, "conversation_not_found")
        return {"ok": True, "id": conv_id}

    async def batch_delete(self, ids):
        result = {"deleted": [], "missing": [], "busy": []}
        async with self._lock:
            for conv_id in dict.fromkeys(ids):
                if self.active_conversation_id() == conv_id:
                    result["busy"].append(conv_id)
                else:
                    self._recover_orphaned_stream(conv_id)
                    key = "deleted" if self.repo.delete_conversation(conv_id) else "missing"
                    result[key].append(conv_id)
        return result

    async def delete_message(self, conv_id, msg_id, *, truncate_after):
        async with self._lock:
            self._conversation(conv_id)
            self._message(conv_id, msg_id)
            if self.active_conversation_id() == conv_id:
                raise GenerationInProgress(self._active)
            self._recover_orphaned_stream(conv_id)
            self.repo.delete_message(msg_id, truncate_after=truncate_after)
        return {"ok": True, "id": msg_id}

    def _upstream_payload(self, conversation, options, history, runtime_preset):
        llama = None
        if options.preset_id is not None:
            llama = self._text_preset(options.preset_id)
        elif conversation["preset_id"] is not None:
            llama = self._text_preset(conversation["preset_id"], required=False)
        if llama is None and runtime_preset is not None:
            llama = self._text_preset(runtime_preset, required=False)
        sampling = llama.default_sampling.model_dump(exclude_none=True) if llama else {}
        saved_sampling = LlamaSampling.model_validate_json(conversation["sampling_json"])
        sampling.update(saved_sampling.model_dump(exclude_none=True))
        if options.sampling is not None:
            sampling.update(options.sampling.model_dump(exclude_none=True))

        thinking = llama.enable_thinking if llama else None
        if conversation["enable_thinking"] is not None:
            thinking = bool(conversation["enable_thinking"])
        if options.enable_thinking is not None:
            thinking = options.enable_thinking

        system_prompt = options.system_prompt_override
        if system_prompt is None:
            system_prompt = options.system_prompt
        if system_prompt is None:
            system_prompt = conversation["system_prompt"]
        messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
        messages.extend({"role": row["role"], "content": row["content"]} for row in history
                        if not (row["role"] == "assistant" and row["status"] == "error" and not row["content"]))
        args = {**sampling, "messages": messages, "model": runtime_preset, "stream": True,
                "stream_options": {"include_usage": True}, "cache_prompt": True}
        if thinking is not None:
            args["chat_template_kwargs"] = {"enable_thinking": thinking}
        return args, sampling

    async def start_generation(self, conv_id, options, *, action: Literal["send", "edit", "regenerate"], msg_id=None):
        async with self._lock:
            conversation = self._conversation(conv_id)
            target = self._message(conv_id, msg_id) if msg_id is not None else None
            if target is not None and target["role"] != ("user" if action == "edit" else "assistant"):
                raise HTTPException(422, "invalid_message_role")
            content = options.content if action != "regenerate" else None
            if action != "regenerate" and (not content.strip() or len(content) > 200_000):
                raise HTTPException(422, "invalid_message_content")
            if self._active is not None:
                raise GenerationInProgress(self._active)
            if not self.service_ready():
                raise HTTPException(503, "text_runtime_not_ready", headers={"Retry-After": "5"})

            session = self.slot.session
            port = self.slot.tunnel.service_port
            preset_id = session["preset_id"]
            history = self.repo.list_messages(conv_id, before_seq=target["seq"] if target else None)
            if content is not None:
                history.append({"role": "user", "content": content, "status": "completed"})
            upstream, sampling = self._upstream_payload(conversation, options, history, preset_id)
            assistant = {"session_id": session["id"], "preset_id": preset_id, "model_alias": preset_id,
                         "gpu": session.get("gpu"), "sampling_json": sampling}

            self._recover_orphaned_stream(conv_id)
            if action == "send":
                prompt, reply = self.repo.prepare_generation(conv_id, user={"content": content}, assistant=assistant,
                                                              title=auto_title(content))
            elif action == "edit":
                prompt, reply = self.repo.prepare_edit(conv_id, msg_id, content, assistant=assistant,
                                                        title=auto_title(content))
            else:
                reply = self.repo.prepare_regeneration(conv_id, msg_id, assistant=assistant)
                prompt = next((row for row in reversed(history) if row["role"] == "user"), None)

            title = self.repo.get_conversation(conv_id)["title"]
            active = ActiveGeneration(reply, prompt["id"] if prompt else None, title, self.slot.run_id)
            self._active = active
            active.upstream_task = asyncio.create_task(self._produce(active, port, upstream))
            active.finalizer = asyncio.create_task(self._finalize(active))
            return active

    @staticmethod
    def _cancel(active, reason):
        if active.upstream_task.done() or active.cancel_reason is not None:
            return False
        active.cancel_reason = reason
        active.upstream_task.cancel()
        return True

    async def abort_active(self, reason="runtime_stopped", timeout=3.0):
        active = self._active
        if active is not None:
            self._cancel(active, reason)
            await asyncio.wait({active.finalizer}, timeout=timeout)

    async def stop(self, conv_id):
        async with self._lock:
            self._conversation(conv_id)
            active = self._active
            if active is None or active.conversation_id != conv_id or not self._cancel(active, "cancelled"):
                return {"stopped": False, "message_id": None}
        await asyncio.wait({active.finalizer}, timeout=3)
        return {"stopped": True, "message_id": active.message_id}

    def cancel_for_disconnect(self, active):
        if not active.consumer_closed:
            active.consumer_closed = True
            self._cancel(active, "client_disconnected")

    async def disconnect(self, active):
        self.cancel_for_disconnect(active)
        if not active.finalizer.done() and not active.disconnect_waited:
            with CancelScope(shield=True):
                await asyncio.wait({active.finalizer}, timeout=2)
            active.disconnect_waited = True

    async def stream(self, request, active, *, check_disconnect=True):
        try:
            yield sse("meta", {**active.info(), "title": active.title})
            ping_at = time.monotonic() + PING_SECONDS
            while True:
                remaining = ping_at - time.monotonic()
                if remaining <= 0:
                    if check_disconnect and await request.is_disconnected():
                        return
                    yield sse("ping", {"server_ts": time.time()})
                    ping_at = time.monotonic() + PING_SECONDS
                    continue
                try:
                    event, data = await asyncio.wait_for(active.queue.get(), remaining)
                except TimeoutError:
                    continue
                terminal = event in {"done", "error"}
                if not terminal:
                    active.text_slots.release()
                yield sse(event, data)
                if terminal:
                    return
        finally:
            await self.disconnect(active)

    async def _produce(self, active, port, payload):
        url = f"http://127.0.0.1:{port}/v1/chat/completions"
        async with self.client.stream("POST", url, json=payload, headers={"Accept": "text/event-stream"}) as response:
            if response.status_code != 200:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk[:16_384 - len(body)])
                    if len(body) == 16_384:
                        break
                raise UpstreamError(error_code(response.status_code, body.decode(errors="replace")))
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                if data == "[DONE]":
                    return "completed"
                packet = json.loads(data)
                if error := packet.get("error"):
                    code = error.get("code") if isinstance(error, dict) else None
                    raise UpstreamError(error_code(code if type(code) is int else 200, str(error)))
                capture_metrics(active, packet)
                choices = packet.get("choices")
                if not choices:
                    continue
                choice = choices[0]
                finish_reason = choice.get("finish_reason")
                if isinstance(finish_reason, str) and finish_reason:
                    finish_reason.encode("utf-8")
                    active.finish_reason = finish_reason
                delta = choice.get("delta") or {}
                chunks = []
                for name, key, buffer in (("reasoning", "reasoning_content", active.reasoning),
                                          ("delta", "content", active.content)):
                    text = delta.get(key)
                    if not isinstance(text, str) or not text:
                        continue
                    remaining = MAX_REPLY_CHARS - active.length
                    piece = text[:remaining]
                    piece.encode("utf-8")
                    if piece:
                        buffer.append(piece)
                        active.length += len(piece)
                        chunks.append((name, piece))
                    if len(text) > remaining:
                        active.finish_reason = "length_limit"
                        return "stopped"
                for name, piece in chunks:
                    await active.text_slots.acquire()
                    active.queue.put_nowait((name, {"message_id": active.message_id, "text": piece}))
        raise UpstreamError("upstream_disconnected")

    async def _checkpoint(self, active):
        saved_length = 0
        while True:
            await asyncio.sleep(CHECKPOINT_SECONDS)
            if active.length != saved_length:
                length = active.length
                try:
                    await asyncio.to_thread(self.repo.update_message, active.message_id, active.text(),
                                            expected_status="streaming")
                except sqlite3.Error:
                    logger.warning("Chat checkpoint write failed for message %s", active.message_id)
                else:
                    saved_length = length

    async def _keepalive(self, active):
        while self.slot.run_id == active.run_id:
            try:
                await self.slot.keepalive()
            except (HTTPException, httpx.HTTPError, RuntimeError):
                pass
            await asyncio.sleep(KEEPALIVE_SECONDS)

    async def _finalize(self, active):
        checkpoint = asyncio.create_task(self._checkpoint(active))
        keepalive = asyncio.create_task(self._keepalive(active))
        status = "error"
        failure = None
        try:
            status = await active.upstream_task
        except asyncio.CancelledError:
            status = "stopped"
            active.finish_reason = active.cancel_reason or "cancelled"
        except UpstreamError as exc:
            failure = str(exc)
        except httpx.TimeoutException:
            failure = "generation_timeout"
        except httpx.TransportError:
            failure = "upstream_disconnected"
        except Exception as exc:
            failure = "generation_failed"
            logger.warning("Chat upstream failure for message %s (%s)", active.message_id, type(exc).__name__)
        finally:
            checkpoint.cancel()
            keepalive.cancel()
            await asyncio.gather(checkpoint, keepalive, return_exceptions=True)

        values = {**active.text(), **active.metrics, "status": status, "error_code": failure,
                  "finish_reason": active.finish_reason, "completed_at": time.time()}
        row = None
        for delay in (*FINALIZE_RETRY_DELAYS, None):
            try:
                # Waiters have independent deadlines and never cancel this task or its write.
                row = await asyncio.to_thread(self.repo.update_message, active.message_id, values,
                                              expected_status="streaming")
                if row is None:
                    raise sqlite3.DatabaseError("chat_message_not_streaming")
                break
            except sqlite3.OperationalError:
                if delay is None:
                    logger.warning("Chat final write failed after retries for message %s", active.message_id)
                    failure = "generation_failed"
                    row = None
                else:
                    await asyncio.sleep(delay)
            except sqlite3.Error:
                logger.warning("Chat final write failed for message %s", active.message_id)
                failure = "generation_failed"
                row = None
                break

        terminal = {"conversation_id": active.conversation_id, "message_id": active.message_id,
                    "status": "error" if failure is not None else status, "finish_reason": active.finish_reason,
                    "error_code": failure, "message": public_message(row) if row is not None else None}
        async with self._lock:
            if self._active is active:
                self._active = None
            # Text producers reserve one queue slot for the terminal event, even after a disconnect.
            active.queue.put_nowait(("error" if failure is not None else "done", terminal))

    def export_conversation(self, conv_id, fmt: Literal["md", "json"], include_reasoning: bool):
        row, messages = self.repo.get_chat_history(conv_id)
        if row is None:
            raise HTTPException(404, "conversation_not_found")
        conversation = public_conversation(row)
        messages = [public_message(message) for message in messages]
        if not include_reasoning:
            for message in messages:
                message.pop("reasoning_content")
        exported_at = utc_timestamp(time.time())
        ascii_title = unicodedata.normalize("NFKD", conversation["title"]).encode("ascii", "ignore").decode()
        stem = safe_filename(ascii_title, fallback="conversation")
        filename = safe_filename(f"{stem}.{fmt}")
        if fmt == "json":
            data = {"schema_version": 1, "exported_at": exported_at, "conversation": conversation, "messages": messages}
            return filename, json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        return filename, markdown_export(conversation, messages, exported_at)


def utc_timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def fenced_text(value):
    length = max((len(match.group()) for match in re.finditer(r"`+", value)), default=2)
    fence = "`" * max(3, length + 1)
    return f"{fence}\n{value}\n{fence}"


def markdown_message(value):
    # Interrupted replies may rely on EOF to close a code block. Each exported
    # message needs its own closing fence before token statistics or the next role.
    fence = None
    for line in re.split(r"\r\n?|\n", value):
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if not match:
            continue
        marker, suffix = match.groups()
        if fence is None:
            if marker[0] == "~" or "`" not in suffix:
                fence = marker
        elif marker.startswith(fence) and not suffix.strip(" \t"):
            fence = None
    return value if fence is None else f"{value}\n{fence}"


def markdown_export(conversation, messages, exported_at):
    models = list(dict.fromkeys(message["model_alias"] for message in messages if message["model_alias"]))
    model = ", ".join(models) or conversation["preset_id"] or "—"
    parts = [f"# {conversation['title']}",
             f"- 模型：{model}\n- 创建时间：{utc_timestamp(conversation['created_at'])}\n"
             f"- 导出时间：{exported_at}\n- 总 tokens：{conversation['total_tokens']}"]
    if conversation["system_prompt"]:
        parts.extend(["## System Prompt", fenced_text(conversation["system_prompt"])])
    for message in messages:
        parts.append(f"## {message['role'].capitalize()}")
        if reasoning := message.get("reasoning_content"):
            parts.append(f"<details><summary>思考过程</summary>\n\n{fenced_text(reasoning)}\n\n</details>")
        if message["content"]:
            parts.append(markdown_message(message["content"]))
        stats = [f"{message[key]} {label}" for key, label in
                 (("prompt_tokens", "prompt tokens"), ("completion_tokens", "completion tokens"),
                  ("reasoning_tokens", "reasoning tokens"), ("total_tokens", "total tokens"),
                  ("tokens_per_second", "tok/s")) if message[key] is not None]
        if stats:
            parts.append(" · ".join(stats))
    return "\n\n".join(parts) + "\n"
