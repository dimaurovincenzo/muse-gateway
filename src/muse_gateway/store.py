"""SQLite persistence: token (hash only) -> Muse side chat, files produced by Muse."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

TOKEN_PREFIX = "mgw_"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    hint TEXT NOT NULL,
    session_id TEXT NOT NULL UNIQUE,
    rate_per_min REAL,
    created_at REAL NOT NULL,
    chat_ready_at REAL,
    revoked_at REAL,
    last_used_at REAL,
    requests INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    token_id TEXT NOT NULL REFERENCES tokens(id),
    kind TEXT NOT NULL,
    muse_path TEXT,
    local_path TEXT,
    mime TEXT,
    label TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS files_token ON files(token_id);
"""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


@dataclass(frozen=True)
class TokenRow:
    id: str
    name: str
    hint: str
    session_id: str
    rate_per_min: float | None
    created_at: float
    chat_ready_at: float | None
    revoked_at: float | None
    last_used_at: float | None
    requests: int

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def public(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "hint": self.hint,
            "session_id": self.session_id,
            "rate_per_min": self.rate_per_min,
            "created_at": self.created_at,
            "chat_ready_at": self.chat_ready_at,
            "revoked_at": self.revoked_at,
            "last_used_at": self.last_used_at,
            "requests": self.requests,
            "active": self.active,
        }


_COLS = "id,name,hint,session_id,rate_per_min,created_at,chat_ready_at,revoked_at,last_used_at,requests"


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(tokens)")}
        for col, typ in (("system_hash", "TEXT"), ("util_session_id", "TEXT")):
            if col not in cols:
                self._db.execute(f"ALTER TABLE tokens ADD COLUMN {col} {typ}")
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def close(self) -> None:
        self._db.close()

    def _row(self, row) -> TokenRow | None:
        return TokenRow(*row) if row else None

    def create_token(self, name: str, rate_per_min: float | None = None) -> tuple[str, TokenRow]:
        """Creates a token and a new side-chat id. Returns (clear token, row); the clear token is not stored."""
        name = name.strip()
        if not name or len(name) > 80:
            raise ValueError("name: 1-80 caratteri")
        token = new_token()
        tid = "tok_" + secrets.token_hex(6)
        sid = str(uuid.uuid4())
        with self._lock:
            self._db.execute(
                "INSERT INTO tokens(id,name,token_hash,hint,session_id,rate_per_min,created_at) VALUES(?,?,?,?,?,?,?)",
                (tid, name, hash_token(token), token[-4:], sid, rate_per_min, time.time()),
            )
        row = self.get(tid)
        assert row is not None
        return token, row

    def get(self, tid: str) -> TokenRow | None:
        with self._lock:
            return self._row(self._db.execute(f"SELECT {_COLS} FROM tokens WHERE id=?", (tid,)).fetchone())

    def by_token(self, token: str) -> TokenRow | None:
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None
        with self._lock:
            row = self._db.execute(f"SELECT {_COLS} FROM tokens WHERE token_hash=?", (hash_token(token),)).fetchone()
        return self._row(row)

    def list(self) -> list[TokenRow]:
        with self._lock:
            return [TokenRow(*r) for r in self._db.execute(f"SELECT {_COLS} FROM tokens ORDER BY created_at")]

    def mark_ready(self, tid: str) -> None:
        with self._lock:
            self._db.execute("UPDATE tokens SET chat_ready_at=? WHERE id=?", (time.time(), tid))

    def revoke(self, tid: str) -> TokenRow | None:
        with self._lock:
            self._db.execute("UPDATE tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (time.time(), tid))
        return self.get(tid)

    def touch(self, tid: str) -> None:
        with self._lock:
            self._db.execute("UPDATE tokens SET last_used_at=?, requests=requests+1 WHERE id=?", (time.time(), tid))

    def add_file(
        self,
        token_id: str,
        kind: str,
        *,
        muse_path: str | None = None,
        local_path: str | None = None,
        mime: str | None = None,
        label: str | None = None,
    ) -> str:
        fid = "f_" + secrets.token_hex(8)
        with self._lock:
            self._db.execute(
                "INSERT INTO files(id,token_id,kind,muse_path,local_path,mime,label,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (fid, token_id, kind, muse_path, local_path, mime, label, time.time()),
            )
        return fid

    def set_local_path(self, fid: str, path: str) -> None:
        with self._lock:
            self._db.execute("UPDATE files SET local_path=? WHERE id=?", (path, fid))

    def system_hash(self, tid: str) -> str | None:
        with self._lock:
            r = self._db.execute("SELECT system_hash FROM tokens WHERE id=?", (tid,)).fetchone()
        return r[0] if r else None

    def set_system_hash(self, tid: str, h: str) -> None:
        with self._lock:
            self._db.execute("UPDATE tokens SET system_hash=? WHERE id=?", (h, tid))

    def util_session(self, tid: str) -> str:
        """Second chat of the token, used only by /v1/audio/* (keeps the token's own conversation clean)."""
        with self._lock:
            r = self._db.execute("SELECT util_session_id FROM tokens WHERE id=?", (tid,)).fetchone()
            if r and r[0]:
                return r[0]
            sid = str(uuid.uuid4())
            self._db.execute("UPDATE tokens SET util_session_id=? WHERE id=?", (sid, tid))
            return sid

    def get_file(self, token_id: str, fid: str) -> dict | None:
        with self._lock:
            r = self._db.execute(
                "SELECT id,kind,muse_path,local_path,mime,label FROM files WHERE id=? AND token_id=?", (fid, token_id)
            ).fetchone()
        return dict(zip(("id", "kind", "muse_path", "local_path", "mime", "label"), r, strict=True)) if r else None
