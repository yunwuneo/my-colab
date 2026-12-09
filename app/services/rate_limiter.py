"""Sliding-window accounting for login attempts."""
import ipaddress
import time
from collections import OrderedDict, deque

from app.core.security import trusted_peer


class LoginLimiter:
    def __init__(self, settings, window_seconds=900, per_ip_limit=5, global_limit=20):
        self.settings = settings
        self.window_seconds = window_seconds
        self.per_ip_limit = per_ip_limit
        self.global_limit = global_limit
        self.global_attempts = deque()
        self.addresses = OrderedDict()

    def ip(self, request):
        scope = request.scope
        address = (scope.get("client") or ("unknown", 0))[0]
        if trusted_peer(scope, self.settings):
            chain = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
            for candidate in reversed(chain):
                try:
                    address = str(ipaddress.ip_address(candidate.strip()))
                except ValueError:
                    break
                if not trusted_peer({"client": (address, 0)}, self.settings):
                    break
        return address

    def consume(self, address):
        now = time.monotonic()
        recent = self.addresses.get(address, deque())
        for attempts in (recent, self.global_attempts):
            while attempts and attempts[0] <= now - self.window_seconds:
                attempts.popleft()
        if len(self.global_attempts) >= self.global_limit or len(recent) >= self.per_ip_limit:
            return False
        recent.append(now)
        self.global_attempts.append(now)
        self.addresses[address] = recent
        self.addresses.move_to_end(address)
        if len(self.addresses) > 4096:
            self.addresses.popitem(last=False)
        return True
