"""Setup wizard state: one-time setup token (only its hash is stored), open/closed flag, browser sessions.

The state lives in ``<data_dir>/setup.json`` (0600) so the admin CLI (run as root) and the running server
share it without a restart: the server reads it on every wizard request.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

TOKEN_PREFIX = "mgws_"
TOKEN_TTL_S = 24 * 3600
SESSION_TTL_S = 15 * 60
MAX_FAILURES = 10
FAILURE_WINDOW_S = 300


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def write_private_json(path: Path, data: dict) -> None:
    """Atomic write, mode 0600: a crash leaves the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_open(path: Path) -> bool:
    """Open = never closed (or reopened). A missing file means a fresh install: open."""
    return not load(path).get("done", False)


def new_token(path: Path, *, reopen: bool = False) -> str:
    """Issue a new one-time setup token and return it (the caller shows it once). Invalidates older ones."""
    state = load(path)
    if state.get("done") and not reopen:
        raise RuntimeError("setup is closed; use --reopen to open it again")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    state.update(
        done=False,
        token_sha256=_sha256(token),
        token_created_at=int(time.time()),
        generation=int(state.get("generation", 0)) + 1,
    )
    state.pop("done_at", None)
    write_private_json(path, state)
    return token


def close(path: Path, how: str) -> None:
    state = load(path)
    state.update(done=True, done_at=int(time.time()), closed_by=how)
    state.pop("token_sha256", None)
    write_private_json(path, state)


def status(path: Path) -> dict:
    state = load(path)
    created = state.get("token_created_at")
    valid = bool(state.get("token_sha256")) and isinstance(created, int) and time.time() - created < TOKEN_TTL_S
    return {
        "open": not state.get("done", False),
        "setup_token_valid": valid and not state.get("done", False),
        "closed_at": state.get("done_at"),
        "closed_by": state.get("closed_by"),
    }


def consume_token(path: Path, given: str) -> int | None:
    """Check ``given`` against the stored hash; on success burn it (one-time) and return the generation."""
    state = load(path)
    expected = state.get("token_sha256")
    created = state.get("token_created_at")
    if state.get("done") or not isinstance(expected, str) or not isinstance(created, int):
        return None
    if time.time() - created >= TOKEN_TTL_S:
        return None
    if not hmac.compare_digest(_sha256(given.strip()), expected):
        return None
    state.pop("token_sha256", None)
    state["token_used_at"] = int(time.time())
    write_private_json(path, state)
    return int(state.get("generation", 0))


def generation(path: Path) -> int:
    return int(load(path).get("generation", 0))


@dataclass
class Session:
    sid: str
    csrf: str
    generation: int
    expires: float
    data: dict = field(default_factory=dict)  # in-memory only (e.g. the experimental login flow)


class Sessions:
    """Browser sessions for the wizard: in memory, short-lived, bound to the token generation."""

    def __init__(self, ttl: float = SESSION_TTL_S):
        self.ttl = ttl
        self._items: dict[str, Session] = {}
        self._failures: list[float] = []

    def create(self, gen: int) -> Session:
        self._gc()
        s = Session(secrets.token_urlsafe(32), secrets.token_urlsafe(32), gen, time.monotonic() + self.ttl)
        self._items[s.sid] = s
        return s

    def get(self, sid: str | None, gen: int) -> Session | None:
        self._gc()
        s = self._items.get(sid or "")
        if s is None or s.generation != gen:
            return None
        return s

    def drop_all(self) -> None:
        for s in self._items.values():
            s.data.clear()
        self._items.clear()

    def _gc(self) -> None:
        now = time.monotonic()
        for sid in [k for k, v in self._items.items() if v.expires <= now]:
            self._items.pop(sid).data.clear()

    def note_failure(self) -> None:
        self._failures.append(time.monotonic())

    def locked(self) -> bool:
        cutoff = time.monotonic() - FAILURE_WINDOW_S
        self._failures = [t for t in self._failures if t > cutoff]
        return len(self._failures) >= MAX_FAILURES
