"""JSON document database (TinyDB) for the hosted server: users, web sessions, API/OAuth tokens and
OAuth client state. One file: STATE_DIR/db.json.

Security model:
- Passwords are hashed with scrypt (stdlib) and a per-user salt.
- Session cookies, API tokens, OAuth tokens and OAuth codes are random 256-bit values; only their
  SHA-256 hash is stored, so a leaked db.json cannot be replayed.
- Tokens and sessions never expire. They stay valid until revoked (dashboard / logout / user removal).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from tinydb import Query, TinyDB
from tinydb.table import Document

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")
MIN_PASSWORD = 8
TOKEN_TOUCH_INTERVAL = 60  # seconds between last_used_at writes
PENDING_TTL = 15 * 60      # OAuth consent requests
CODE_TTL = 10 * 60         # OAuth authorization codes

Q = Query()


def now() -> int:
    return int(time.time())


def sha256(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_secret(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


# --------------------------------------------------------------------------- passwords

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, maxmem=64 * 1024 * 1024, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, expected = stored.split("$")
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                            dklen=len(expected) // 2, maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(dk.hex(), expected)
    except Exception:  # noqa: BLE001
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))  # equalizes timing for unknown usernames


class AuthError(ValueError):
    """User-facing validation error."""


# --------------------------------------------------------------------------- store


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # encoding must be explicit: TinyDB otherwise uses the OS default (cp1252 on Windows)
        self._db = TinyDB(path, encoding="utf-8", indent=1, ensure_ascii=False, sort_keys=False)
        self._lock = threading.RLock()
        self.users = self._db.table("users", cache_size=0)
        self.sessions = self._db.table("sessions", cache_size=0)
        self.tokens = self._db.table("tokens", cache_size=0)
        self.clients = self._db.table("oauth_clients", cache_size=0)
        self.pending = self._db.table("oauth_requests", cache_size=0)
        self.codes = self._db.table("oauth_codes", cache_size=0)
        self.settings = self._db.table("settings", cache_size=0)
        self._ensure_meta()

    def _ensure_meta(self) -> None:
        with self._lock:
            if not self.settings.contains(Q.key == "schema_version"):
                self.settings.insert({"key": "schema_version", "value": 1})

    # ---- settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self.settings.get(Q.key == key)
            return row["value"] if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self.settings.upsert({"key": key, "value": value}, Q.key == key)

    # ---- bootstrap
    def setup_code(self) -> str | None:
        """One-time code required to create the first (admin) account. None once a user exists."""
        with self._lock:
            if len(self.users):
                return None
            code = self.get_setting("setup_code")
            if not code:
                code = "-".join(secrets.token_hex(3).upper() for _ in range(3))
                self.set_setting("setup_code", code)
            return code

    # ---- users
    def user_count(self) -> int:
        with self._lock:
            return len(self.users)

    def create_user(self, username: str, password: str, *, is_admin: bool = False) -> dict:
        username = (username or "").strip().lower()
        if not USERNAME_RE.match(username):
            raise AuthError("Username must be 3–32 characters: lowercase letters, digits, '.', '_' or '-'.")
        if len(password or "") < MIN_PASSWORD:
            raise AuthError(f"Password must be at least {MIN_PASSWORD} characters.")
        with self._lock:
            if self.users.contains(Q.username == username):
                raise AuthError("That username is taken.")
            user = {
                "id": uuid.uuid4().hex,
                "username": username,
                "password_hash": hash_password(password),
                "is_admin": is_admin,
                "disabled": False,
                "created_at": now(),
                "last_login_at": None,
            }
            self.users.insert(user)
            if is_admin:
                self.set_setting("setup_code", None)
            return user

    def get_user(self, user_id: str) -> dict | None:
        with self._lock:
            return self.users.get(Q.id == user_id)

    def list_users(self) -> list[dict]:
        with self._lock:
            return sorted(self.users.all(), key=lambda u: u["created_at"])

    def authenticate(self, username: str, password: str) -> dict | None:
        username = (username or "").strip().lower()
        with self._lock:
            user = self.users.get(Q.username == username)
        ok = check_password(password or "", user["password_hash"] if user else _DUMMY_HASH)
        if not user or not ok or user.get("disabled"):
            return None
        with self._lock:
            self.users.update({"last_login_at": now()}, Q.id == user["id"])
        return user

    def set_password(self, user_id: str, password: str) -> None:
        if len(password or "") < MIN_PASSWORD:
            raise AuthError(f"Password must be at least {MIN_PASSWORD} characters.")
        with self._lock:
            self.users.update({"password_hash": hash_password(password)}, Q.id == user_id)

    def update_user(self, user_id: str, **fields: Any) -> None:
        allowed = {k: v for k, v in fields.items() if k in ("is_admin", "disabled")}
        with self._lock:
            self.users.update(allowed, Q.id == user_id)
            if allowed.get("disabled"):
                self.sessions.remove(Q.user_id == user_id)

    def delete_user(self, user_id: str) -> None:
        with self._lock:
            self.users.remove(Q.id == user_id)
            self.sessions.remove(Q.user_id == user_id)
            self.tokens.remove(Q.user_id == user_id)
            self.codes.remove(Q.user_id == user_id)

    def admin_count(self) -> int:
        with self._lock:
            return self.users.count((Q.is_admin == True) & (Q.disabled == False))  # noqa: E712

    # ---- web sessions (never expire; ended by logout, password change, disable or delete)
    def create_session(self, user_id: str, user_agent: str = "") -> str:
        raw = new_secret("igs")
        with self._lock:
            self.sessions.insert({
                "hash": sha256(raw),
                "user_id": user_id,
                "csrf": secrets.token_urlsafe(24),
                "created_at": now(),
                "last_seen_at": now(),
                "user_agent": user_agent[:200],
            })
        return raw

    def get_session(self, raw: str | None) -> tuple[dict, dict] | None:
        if not raw:
            return None
        h = sha256(raw)
        with self._lock:
            sess = self.sessions.get(Q.hash == h)
            if not sess:
                return None
            user = self.users.get(Q.id == sess["user_id"])
            if not user or user.get("disabled"):
                return None
            if now() - sess.get("last_seen_at", 0) > TOKEN_TOUCH_INTERVAL:
                self.sessions.update({"last_seen_at": now()}, Q.hash == h)
            return sess, user

    def delete_session(self, raw: str | None) -> None:
        if raw:
            with self._lock:
                self.sessions.remove(Q.hash == sha256(raw))

    def delete_other_sessions(self, user_id: str, keep_raw: str | None) -> None:
        keep = sha256(keep_raw) if keep_raw else None
        with self._lock:
            self.sessions.remove((Q.user_id == user_id) & (Q.hash != keep))

    # ---- tokens: kind = "api" | "oauth_access" | "oauth_refresh" (never expire)
    def create_token(self, user_id: str, name: str, *, kind: str = "api", client_id: str | None = None,
                     scopes: list[str] | None = None, pair_id: str | None = None,
                     resource: str | None = None) -> tuple[str, dict]:
        prefix = {"api": "iga", "oauth_access": "igo", "oauth_refresh": "igr"}[kind]
        raw = new_secret(prefix)
        rec = {
            "id": uuid.uuid4().hex,
            "user_id": user_id,
            "kind": kind,
            "name": (name or "token").strip()[:60] or "token",
            "hash": sha256(raw),
            "hint": raw[:8] + "…" + raw[-4:],
            "client_id": client_id,
            "scopes": scopes or [],
            "resource": resource,
            "pair_id": pair_id,
            "created_at": now(),
            "last_used_at": None,
        }
        with self._lock:
            self.tokens.insert(rec)
        return raw, rec

    def find_token(self, raw: str, kinds: tuple[str, ...]) -> tuple[dict, dict] | None:
        """Look up a token by its raw value. Returns (token, user) if valid."""
        if not raw:
            return None
        h = sha256(raw)
        with self._lock:
            tok = self.tokens.get(Q.hash == h)
            if not tok or tok["kind"] not in kinds:
                return None
            user = self.users.get(Q.id == tok["user_id"])
            if not user or user.get("disabled"):
                return None
            if now() - (tok.get("last_used_at") or 0) > TOKEN_TOUCH_INTERVAL:
                self.tokens.update({"last_used_at": now()}, Q.hash == h)
            return tok, user

    def list_tokens(self, user_id: str) -> list[dict]:
        with self._lock:
            return sorted(self.tokens.search(Q.user_id == user_id), key=lambda t: -t["created_at"])

    def revoke_token(self, token_id: str, user_id: str | None = None) -> bool:
        """Revoke one token (and its OAuth partner). If user_id is given, it must own the token."""
        with self._lock:
            tok = self.tokens.get(Q.id == token_id)
            if not tok or (user_id and tok["user_id"] != user_id):
                return False
            if tok.get("pair_id"):
                self.tokens.remove(Q.pair_id == tok["pair_id"])
            else:
                self.tokens.remove(Q.id == token_id)
            return True

    def revoke_raw(self, raw: str) -> None:
        with self._lock:
            tok = self.tokens.get(Q.hash == sha256(raw))
        if tok:
            self.revoke_token(tok["id"])

    # ---- OAuth clients (dynamic client registration)
    def save_client(self, client_id: str, info: dict) -> None:
        with self._lock:
            self.clients.upsert({"client_id": client_id, "info": info, "created_at": now()}, Q.client_id == client_id)

    def get_client(self, client_id: str) -> dict | None:
        with self._lock:
            row = self.clients.get(Q.client_id == client_id)
            return row["info"] if row else None

    # ---- OAuth pending authorization requests
    def save_pending(self, data: dict) -> str:
        req_id = secrets.token_urlsafe(24)
        with self._lock:
            self.pending.remove(Q.created_at < now() - PENDING_TTL)
            self.pending.insert({"id": req_id, "created_at": now(), **data})
        return req_id

    def get_pending(self, req_id: str) -> dict | None:
        with self._lock:
            row = self.pending.get(Q.id == req_id)
            if row and row["created_at"] < now() - PENDING_TTL:
                self.pending.remove(Q.id == req_id)
                return None
            return dict(row) if row else None

    def delete_pending(self, req_id: str) -> None:
        with self._lock:
            self.pending.remove(Q.id == req_id)

    # ---- OAuth authorization codes (short-lived, single use)
    def save_code(self, data: dict) -> str:
        raw = secrets.token_urlsafe(32)
        with self._lock:
            self.codes.remove(Q.expires_at < now())
            self.codes.insert({"hash": sha256(raw), "expires_at": now() + CODE_TTL, **data})
        return raw

    def get_code(self, raw: str) -> dict | None:
        with self._lock:
            row = self.codes.get(Q.hash == sha256(raw))
            return dict(row) if row else None

    def delete_code(self, raw: str) -> None:
        with self._lock:
            self.codes.remove(Q.hash == sha256(raw))


def as_dict(doc: Document | dict | None) -> dict | None:
    return dict(doc) if doc is not None else None
