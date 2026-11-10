"""
web_support.py — Strict JSON responses, signed sessions, login throttling and origin checks.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from datetime import date, datetime, timedelta
from datetime import time as dtime
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse

from config import (
    Settings,
)

log = logging.getLogger("web")


# --------------------------------------------------------------------------- #
# JSON helpers
# --------------------------------------------------------------------------- #
def to_jsonable(value: Any) -> Any:
    """Recursively convert to strict-JSON types (NaN/inf → null, datetimes → ISO strings)."""
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (datetime, date, dtime)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return to_jsonable(dataclasses.asdict(value))
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if isinstance(value, Path):
        return str(value)
    item = getattr(value, "item", None)  # numpy scalars
    if callable(item):
        with suppress(Exception):
            return to_jsonable(item())
    tolist = getattr(value, "tolist", None)  # numpy arrays
    if callable(tolist):
        with suppress(Exception):
            return to_jsonable(tolist())
    return str(value)


def dumps(value: Any) -> str:
    return json.dumps(to_jsonable(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class SafeJSONResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        return dumps(content).encode("utf-8")


def reply(data: Any, status: int = 200) -> SafeJSONResponse:
    return SafeJSONResponse(data, status_code=status)


def result_reply(result: Any) -> SafeJSONResponse:
    """Worker actions return {"ok": bool, "error": str|None, ...}; failures map to HTTP 400."""
    data = to_jsonable(result)
    if not isinstance(data, dict):
        data = {"ok": bool(data)}
    data.setdefault("ok", True)
    return reply(data, 200 if data.get("ok") else 400)


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #
class SessionSigner:
    """Stateless HMAC-SHA256 session tokens: ``<expiry>.<nonce>.<signature>``."""

    def __init__(self, secret: bytes, password: str, max_age_seconds: float):
        # Binding the key to the password invalidates every session when the password changes.
        self._key = hashlib.sha256(secret + b"\x00" + password.encode("utf-8")).digest()
        self.max_age = float(max_age_seconds)
        self._revoked: dict[str, float] = {}
        self._lock = threading.Lock()

    def _sign(self, payload: str) -> str:
        return hmac.new(self._key, payload.encode("ascii"), hashlib.sha256).hexdigest()

    def issue(self) -> str:
        payload = f"{int(time.time() + self.max_age)}.{secrets.token_urlsafe(16)}"
        return f"{payload}.{self._sign(payload)}"

    def verify(self, token: str | None) -> bool:
        if not token or len(token) > 256:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        expires, nonce, signature = parts
        try:
            expected = self._sign(f"{expires}.{nonce}")
            expiry = int(expires)
        except (ValueError, UnicodeEncodeError):
            return False
        if not hmac.compare_digest(signature, expected) or expiry <= time.time():
            return False
        with self._lock:
            return nonce not in self._revoked

    def revoke(self, token: str | None) -> None:
        if not token or not self.verify(token):
            return
        expires, nonce, _ = token.split(".")
        now = time.time()
        with self._lock:
            self._revoked = {n: exp for n, exp in self._revoked.items() if exp > now}
            self._revoked[nonce] = float(expires)


class LoginThrottle:
    """Per-client lockout after repeated wrong passwords."""

    def __init__(self, max_failures: int = 5, window_seconds: float = 300.0, lockout_seconds: float = 300.0):
        self.max_failures = max_failures
        self.window = window_seconds
        self.lockout = lockout_seconds
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def retry_after(self, client: str) -> float:
        with self._lock:
            return max(0.0, self._locked_until.get(client, 0.0) - time.monotonic())

    def failure(self, client: str) -> None:
        now = time.monotonic()
        with self._lock:
            history = self._failures.setdefault(client, deque())
            history.append(now)
            while history and now - history[0] > self.window:
                history.popleft()
            if len(history) >= self.max_failures:
                self._locked_until[client] = now + self.lockout
                history.clear()

    def success(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)
            self._locked_until.pop(client, None)


def load_session_secret(settings: Settings) -> bytes:
    """WEB_SESSION_SECRET, else a random key persisted in DATA_DIR (0600) so restarts keep sessions."""
    if settings.web.session_secret:
        return settings.web.session_secret.encode("utf-8")
    path = Path(settings.app.data_dir) / "web_session.key"
    with suppress(OSError):
        existing = path.read_text(encoding="ascii").strip()
        if len(existing) >= 32:
            return existing.encode("ascii")
    secret = secrets.token_hex(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secret)
    except OSError as exc:
        log.warning("Could not persist the web session key (%s) — sessions end on restart", exc)
    return secret.encode("ascii")


def origin_allowed(headers: Mapping[str, str]) -> bool:
    """Same-origin check: the Origin header (when a browser sends one) must match the Host."""
    origin = headers.get("origin")
    if not origin:
        return True
    if origin == "null":
        return False
    host = (headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip().lower()
    try:
        netloc = urlsplit(origin).netloc.lower()
    except ValueError:
        return False
    return bool(netloc) and netloc == host
