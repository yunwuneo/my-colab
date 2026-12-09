"""Incremental, deduplicated ComfyUI output sync and image metadata."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import struct
import time
import zlib
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.core.security import remote_path_parts, safe_filename

logger = logging.getLogger(__name__)
MAX_METADATA = 8 * 1024 * 1024
KINDS = {"images": "image", "gifs": "video", "videos": "video", "audio": "audio"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def parse_png(stream):
    result = {}
    remaining = MAX_METADATA
    while header := stream.read(8):
        if len(header) != 8:
            break
        size, kind = struct.unpack(">I4s", header)
        if kind == b"IEND":
            break
        if kind == b"IHDR" and size == 13:
            data = stream.read(size)
            if len(data) != size:
                break
            result["width"], result["height"] = struct.unpack(">II", data[:8])
        elif kind in (b"tEXt", b"iTXt") and size <= remaining:
            remaining -= size
            data = stream.read(size)
            key, sep, value = data.partition(b"\0")
            if sep and key in (b"prompt", b"workflow"):
                try:
                    if kind == b"iTXt":
                        flag, compression = value[:2]
                        _, _, rest = value[2:].partition(b"\0")
                        _, _, value = rest.partition(b"\0")
                        if flag == 1 and compression == 0:
                            value = zlib.decompressobj().decompress(value, remaining + 1)
                            if len(value) > remaining:
                                continue
                            remaining -= len(value)
                        elif flag != 0:
                            continue
                    result[key.decode()] = json.loads(value)
                except (ValueError, zlib.error, RecursionError):
                    pass
                finally:
                    stream.seek(4, 1)
                continue
        else:
            stream.seek(size, 1)
        stream.seek(4, 1)
    return result


def parse_jpeg(stream):
    while stream.read(1) == b"\xff":
        marker = stream.read(1)
        while marker == b"\xff":
            marker = stream.read(1)
        if not marker or marker in (b"\xd9", b"\xda"):
            break
        if marker == b"\x01" or 0xD0 <= marker[0] <= 0xD7:
            continue
        size = int.from_bytes(stream.read(2), "big")
        if size < 2:
            break
        if marker[0] in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            frame = stream.read(5)
            if len(frame) == 5:
                height, width = struct.unpack(">HH", frame[1:])
                return {"width": width, "height": height}
            break
        stream.seek(size - 2, 1)
    return {}


def parse_webp(stream):
    while header := stream.read(8):
        if len(header) != 8:
            break
        kind, size = struct.unpack("<4sI", header)
        if kind == b"VP8X" and size >= 10:
            data = stream.read(10)
            if len(data) == 10:
                return {"width": int.from_bytes(data[4:7], "little") + 1,
                        "height": int.from_bytes(data[7:10], "little") + 1}
        if kind == b"VP8 " and size >= 10:
            data = stream.read(10)
            if data[3:6] == b"\x9d\x01\x2a" and len(data) == 10:
                width, height = struct.unpack("<HH", data[6:])
                return {"width": width & 0x3FFF, "height": height & 0x3FFF}
        if kind == b"VP8L" and size >= 5:
            data = stream.read(5)
            if len(data) == 5 and data[0] == 0x2F:
                bits = int.from_bytes(data[1:], "little")
                return {"width": (bits & 0x3FFF) + 1, "height": ((bits >> 14) & 0x3FFF) + 1}
        stream.seek(size + (size % 2), 1)
    return {}


def read_metadata(path):
    with path.open("rb") as stream:
        signature = stream.read(12)
        if signature.startswith(PNG_SIGNATURE):
            stream.seek(8)
            return parse_png(stream)
        if signature.startswith(b"\xff\xd8"):
            stream.seek(2)
            return parse_jpeg(stream)
        if signature[:4] == b"RIFF" and signature[8:12] == b"WEBP":
            return parse_webp(stream)
    return {}


def prompt_summary(prompt):
    if not isinstance(prompt, dict):
        return None
    values = []
    for node in prompt.values():
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        for key in ("text", "prompt", "clip_l", "t5xxl"):
            value = node["inputs"].get(key)
            if isinstance(value, str):
                text = " ".join(value.split())[:300]
                if text and text not in values:
                    values.append(text)
                    if len(values) == 3:
                        return " · ".join(values)[:600]
    return " · ".join(values)[:600] or None


def public_artifact(row):
    return {key: value for key, value in row.items() if key not in {"path", "metadata_path", "deleted_at"}} | {
        "file_url": f"/_colab/api/outputs/{row['id']}/file",
    }


class OutputSyncer:
    def __init__(self, settings, repositories, events):
        self.root = settings.outputs_dir.resolve()
        self.min_free = settings.output_min_free_mb * 1024**2
        self.max_file = settings.output_max_file_mb * 1024**2
        self.repo = repositories
        self.events = events
        self.client = None
        self.tasks = []
        self.downloads = {}
        self.semaphore = asyncio.Semaphore(2)
        self.history_lock = asyncio.Lock()
        self.session = None
        self.port = None

    async def start(self, session, port):
        await self.close()
        self.session = session.copy()
        self.port = port
        self.client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=20)
        self.tasks = [asyncio.create_task(self._listen()), asyncio.create_task(self._poll())]

    async def close(self):
        client, self.client = self.client, None
        self.session = None
        tasks = [*self.tasks, *self.downloads.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.downloads.clear()
        if client is not None:
            await client.aclose()

    async def flush(self, timeout=30):
        if self.client is None:
            return {"queued": 0, "pending": 0}
        result = {"queued": 0, "pending": 0}
        try:
            async with asyncio.timeout(timeout):
                result = await self.sync()
                while self.downloads:
                    await asyncio.wait(tuple(self.downloads.values()))
        except (TimeoutError, httpx.HTTPError, RuntimeError, ValueError):
            logger.warning("Output flush incomplete")
        return result | {"pending": len(self.downloads)}

    async def sync(self, prompt_id=None):
        async with self.history_lock:
            client, session = self.client, self.session
            if client is None or session is None:
                return {"queued": 0, "pending": 0}
            path = "/history"
            if prompt_id:
                if not isinstance(prompt_id, str) or len(prompt_id) > 128 or not all(
                    char.isascii() and (char.isalnum() or char in "-_") for char in prompt_id
                ):
                    return {"queued": 0, "pending": len(self.downloads)}
                path += f"/{prompt_id}"
            response = await client.get(path)
            if client is not self.client or session is not self.session:
                raise RuntimeError("Output sync session closed")
            response.raise_for_status()
            history = response.json()
            queued = 0
            if isinstance(history, dict):
                for pid, entry in history.items():
                    if not isinstance(entry, dict) or not isinstance(entry.get("outputs"), dict):
                        continue
                    for node_id, outputs in entry["outputs"].items():
                        queued += self._enqueue(pid, node_id, outputs)
            return {"queued": queued, "pending": len(self.downloads)}

    def _enqueue(self, prompt_id, node_id, outputs):
        if not isinstance(outputs, dict):
            return 0
        queued = 0
        session_id = self.session["id"]
        for group, kind in KINDS.items():
            entries = outputs.get(group)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if len(self.downloads) >= 512:
                    return queued
                if not isinstance(item, dict) or item.get("type") != "output":
                    continue
                folder, file = item.get("subfolder", ""), item.get("filename")
                if not isinstance(file, str) or not isinstance(folder, str):
                    continue
                try:
                    remote_path_parts(folder, file)
                except ValueError:
                    continue
                key = (session_id, str(prompt_id), str(node_id), folder, file)
                if key in self.downloads or self.repo.find_artifact(*key):
                    continue
                task = asyncio.create_task(self._download(key, kind))
                self.downloads[key] = task
                queued += 1
        return queued

    async def _listen(self):
        while True:
            try:
                async with connect(
                    f"ws://127.0.0.1:{self.port}/ws?clientId=my-colab-syncer",
                    proxy=None, max_size=32 * 1024 * 1024, additional_headers={},
                ) as websocket:
                    async for message in websocket:
                        if not isinstance(message, str):
                            continue
                        try:
                            data = json.loads(message)
                            if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
                                continue
                            payload = data["data"]
                            if data["type"] == "executed" and payload.get("prompt_id"):
                                self._enqueue(payload["prompt_id"], payload.get("node", ""), payload.get("output"))
                            elif data["type"] == "execution_success" and payload.get("prompt_id"):
                                await self.sync(payload["prompt_id"])
                        except (ValueError, httpx.HTTPError, RuntimeError, KeyError):
                            continue
            except (OSError, TimeoutError, WebSocketException):
                await asyncio.sleep(2)

    async def _poll(self):
        while True:
            try:
                await self.sync()
            except (httpx.HTTPError, RuntimeError, ValueError):
                pass
            await asyncio.sleep(15)

    async def _download(self, key, kind):
        session_id, prompt_id, node_id, folder, file = key
        part = dest = meta = None
        saved = False
        try:
            async with self.semaphore:
                artifact_id = str(uuid4())
                date = datetime.now(timezone.utc).date().isoformat()
                directory = self.root / date / safe_filename(self.session["name"], "session")
                if not directory.resolve().is_relative_to(self.root):
                    raise ValueError("invalid output directory")
                directory.mkdir(parents=True, exist_ok=True)
                filename = safe_filename(file)
                dest = directory / f"{artifact_id}_{filename}"
                part = dest.with_name(dest.name + ".part")
                if shutil.disk_usage(directory).free <= self.min_free:
                    raise ValueError("Insufficient disk space for output")
                digest = hashlib.sha256()
                size = 0
                async with self.client.stream("GET", "/view", params={
                    "filename": file, "subfolder": folder, "type": "output",
                }) as response:
                    response.raise_for_status()
                    length = response.headers.get("content-length", "")
                    if length.isascii() and length.isdecimal() and len(length) <= 20 and int(length) > self.max_file:
                        raise ValueError("Output exceeds file size limit")
                    with part.open("xb") as stream:
                        async for chunk in response.aiter_bytes(1024 * 1024):
                            size += len(chunk)
                            if size > self.max_file:
                                raise ValueError("Output exceeds file size limit")
                            if shutil.disk_usage(directory).free - len(chunk) < self.min_free:
                                raise ValueError("Insufficient disk space for output")
                            stream.write(chunk)
                            digest.update(chunk)
                os.replace(part, dest)
                metadata = await asyncio.to_thread(read_metadata, dest)
                meta = directory / f"{artifact_id}.meta.json"
                meta.write_text(json.dumps(metadata, ensure_ascii=True), encoding="utf-8")
                row = {
                    "id": artifact_id, "session_id": session_id, "prompt_id": prompt_id, "node_id": node_id,
                    "remote_subfolder": folder, "remote_filename": file, "filename": filename, "kind": kind,
                    "path": str(dest.relative_to(self.root)), "size_bytes": size, "sha256": digest.hexdigest(),
                    "width": metadata.get("width"), "height": metadata.get("height"),
                    "prompt_summary": prompt_summary(metadata.get("prompt")),
                    "metadata_path": str(meta.relative_to(self.root)), "created_at": time.time(),
                }
                saved = self.repo.add_artifact(row)
                if saved:
                    self.events.publish("artifact_created", {"slot": "image", "artifact": public_artifact(row)})
        except (httpx.HTTPError, OSError, ValueError, RecursionError):
            logger.warning("Could not sync ComfyUI output")
        finally:
            if not saved:
                for path in (part, dest, meta):
                    if path is not None:
                        path.unlink(missing_ok=True)
            self.downloads.pop(key, None)

    def local_path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("invalid output path")
        return path
