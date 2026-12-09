"""In-process bounded SSE fanout."""
import asyncio
import json
import time
from contextlib import asynccontextmanager


class EventBus:
    def __init__(self):
        self.subscribers = set()

    def publish(self, kind, data=None):
        payload = (kind, {"server_ts": time.time(), **(data or {})})
        for queue in tuple(self.subscribers):
            if queue.full():
                self.subscribers.discard(queue)
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(payload)

    @asynccontextmanager
    async def subscribe(self):
        queue = asyncio.Queue(maxsize=400)
        self.subscribers.add(queue)
        try:
            yield queue
        finally:
            self.subscribers.discard(queue)


def sse(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"
