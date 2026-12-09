"""Structured log output and a bounded redacted control log."""
import json
import logging
import re
import threading
import time
from collections import OrderedDict, deque

DYNAMIC_SECRET_LIMIT = 128

SECRET_FIELDS = (
    r"authorization|cookie|set-cookie|my_colab_session|my_colab_oidc|x-agent-token|"
    r"x-colab-runtime-proxy-token|refresh_token|access_token|oidc_client_secret|client_secret|"
    r"id_token|nonce|agent_token|code_verifier|password|hf_token|civitai_token"
)
PATTERNS = (
    (re.compile(r"(?im)^((?:set-)?cookie:[ \t]*)[^\r\n]+"), r"\1[redacted]"),
    (re.compile(rf"(?i)([?&](?:{SECRET_FIELDS}|colab-runtime-proxy-token|token|code|state|session_state|error_description)=)[^&\s]+"),
     r"\1[redacted]"),
    (re.compile(r"(?i)(\bbearer\s+)[^\s\"',;]+"), r"\1[redacted]"),
    (re.compile(r"(?i)(\bbasic\s+)[A-Za-z0-9+/]+={0,2}(?=$|[\s\"',;])"), r"\1[redacted]"),
    (re.compile(rf"""(?i)(?<![\w?&-])((?:{SECRET_FIELDS})["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,}}]+)"""), r"\1[redacted]"),
    (re.compile(r"\bhf_[A-Za-z0-9_-]+"), "[redacted]"),
    (re.compile(r"\b(?:v1|oidc1)\.[\w-]{43}\.\d+\.[\w-]+"), "[redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), "[redacted]"),
)


class Redactor:
    def __init__(self):
        self.lock = threading.Lock()
        self.secrets = ()
        self.static_secrets = set()
        self.dynamic_secrets = OrderedDict()

    def register(self, *values, static=False):
        with self.lock:
            for value in values:
                if not isinstance(value, str) or len(value) < 8:
                    continue
                if static:
                    self.static_secrets.add(value)
                    self.dynamic_secrets.pop(value, None)
                elif value not in self.static_secrets:
                    self.dynamic_secrets[value] = None
                    self.dynamic_secrets.move_to_end(value)
            while len(self.dynamic_secrets) > DYNAMIC_SECRET_LIMIT:
                self.dynamic_secrets.popitem(last=False)
            self.secrets = tuple(sorted(self.static_secrets.union(self.dynamic_secrets), key=len, reverse=True))

    def __call__(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        for pattern, replacement in PATTERNS:
            text = pattern.sub(replacement, text)
        return text


redact = Redactor()


class ControlLogs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = deque()
        self.length = 0
        self.end = 0

    def emit(self, record):
        message = redact(record.getMessage())
        if record.exc_info:
            message += "\n" + redact(logging.Formatter().formatException(record.exc_info))
        line = json.dumps({"server_ts": time.time(), "level": record.levelname, "logger": record.name,
                           "message": message}, ensure_ascii=False)
        print(line, flush=True)
        data = (line + "\n").encode()[-1024 * 1024:]
        self.lines.append(data)
        self.length += len(data)
        self.end += len(data)
        while self.length > 1024 * 1024:
            self.length -= len(self.lines.popleft())

    def read(self, offset, limit):
        with self.lock:
            start = self.end - self.length
            reset = offset < start or offset > self.end
            offset = start if reset else offset
            data = b"".join(self.lines)[offset - start:offset - start + limit]
            return {"stream": "control", "offset": offset, "next_offset": offset + len(data),
                    "text": data.decode(errors="replace"), "reset": reset, "eof": offset + len(data) == self.end}


def configure_logging():
    handler = ControlLogs()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = [handler]
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    return handler
