"""Authentication for the WebUI / REST API.

Two credential types are accepted on ``/api/v1/*``:

* ``X-Admin-Token: <GATEWAY_ADMIN_PASSWORD>`` header, or
* a signed session cookie set by ``POST /api/v1/auth/login``.

Session tokens are random 32-byte values; only an HMAC-SHA256 digest is stored in
SQLite so the DB never contains usable bearer tokens. The cookie value is
``<token>.<hmac>`` (HMAC over the token with the persisted session secret) and the
server verifies the DB row too, giving immediate revocation on logout.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException, Request, status

COOKIE_NAME = "asgw_session"


def _hmac(secret: str, msg: str) -> str:
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sign_cookie(session_secret: str, token: str) -> str:
    return f"{token}.{_hmac(session_secret, token)}"


def verify_cookie_signature(session_secret: str, value: str) -> Optional[str]:
    if not value or "." not in value:
        return None
    token, _, sig = value.rpartition(".")
    if not token or not sig:
        return None
    expected = _hmac(session_secret, token)
    if not hmac.compare_digest(expected, sig):
        return None
    return token


def safe_equals(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@dataclass
class Principal:
    username: str
    method: str  # "session" | "admin_token"
    session_token_hash: Optional[str] = None


def parse_bearer(header: Optional[str]) -> Optional[str]:
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    if len(parts) == 1:
        return parts[0].strip()
    return None


def now_secs() -> int:
    return int(time.time())


class AuthManager:
    # Hard cap on tracked throttle keys so a flood of spoofed client IPs
    # cannot grow ``_login_attempts`` without bound.
    MAX_THROTTLE_KEYS = 512

    def __init__(self, db, settings) -> None:
        self.db = db
        self.settings = settings
        self._login_attempts: dict[str, list[float]] = {}
        self.max_attempts = 8
        self.window_secs = 300

    # ----------------------------------------------------------- throttling
    def _throttle_key(self, request: Optional[Request], username: str) -> str:
        host = ""
        if request is not None and request.client is not None:
            host = request.client.host or ""
        return f"{host}|{username.lower()}"

    def _prune_attempts(self, now: float) -> None:
        """Drop stale keys and hard-cap the dict size (memory-exhaustion guard)."""
        for key, stamps in list(self._login_attempts.items()):
            fresh = [t for t in stamps if now - t < self.window_secs]
            if fresh:
                self._login_attempts[key] = fresh
            else:
                self._login_attempts.pop(key, None)
        overflow = len(self._login_attempts) - self.MAX_THROTTLE_KEYS
        if overflow > 0:
            # dicts preserve insertion order: evict the oldest tracked keys
            for key in list(self._login_attempts)[:overflow]:
                self._login_attempts.pop(key, None)

    def check_throttle(self, request: Optional[Request], username: str) -> None:
        key = self._throttle_key(request, username)
        now = time.time()
        attempts = [t for t in self._login_attempts.get(key, []) if now - t < self.window_secs]
        self._login_attempts[key] = attempts
        if len(self._login_attempts) > self.MAX_THROTTLE_KEYS:
            self._prune_attempts(now)
        if len(attempts) >= self.max_attempts:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="登录尝试过于频繁，请稍后再试",
            )

    def note_failure(self, request: Optional[Request], username: str) -> None:
        key = self._throttle_key(request, username)
        now = time.time()
        if key not in self._login_attempts:
            # new key: prune stale entries first, then hard-evict if still full
            self._prune_attempts(now)
            while len(self._login_attempts) >= self.MAX_THROTTLE_KEYS:
                self._login_attempts.pop(next(iter(self._login_attempts)), None)
        self._login_attempts.setdefault(key, []).append(now)

    def note_success(self, request: Optional[Request], username: str) -> None:
        self._login_attempts.pop(self._throttle_key(request, username), None)

    # -------------------------------------------------------------- sessions
    def create_session(self, username: str) -> tuple[str, int]:
        """Create a session row.

        ``expires_at`` is stored in **seconds** since the epoch — the same unit
        ``lookup_session`` and ``Database.expire_sessions`` compare against.
        Leaking a millisecond value here used to make every concurrent login
        prune the others (``DELETE ... WHERE expires_at < now*1000``).
        """
        token = secrets.token_urlsafe(32)
        now = now_secs()
        expires = now + int(self.settings.session_ttl_secs)
        # opportunistic cleanup of genuinely expired sessions (seconds)
        self.db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        self.db.execute(
            "INSERT INTO sessions(token_hash, username, created_at, expires_at) VALUES (?,?,?,?)",
            (hash_token(token), username, now, expires),
        )
        return token, expires

    def revoke_session(self, token: str) -> None:
        self.db.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))

    def lookup_session(self, token: str) -> Optional[str]:
        row = self.db.query_one(
            "SELECT username, expires_at FROM sessions WHERE token_hash = ?", (hash_token(token),)
        )
        if row is None:
            return None
        if int(row["expires_at"]) < now_secs():
            self.revoke_session(token)
            return None
        return str(row["username"])

    # -------------------------------------------------------------- requests
    def authenticate(self, request: Request) -> Principal:
        token_header = request.headers.get("x-admin-token")
        if token_header and safe_equals(token_header.strip(), self.settings.admin_password):
            return Principal(username=self.settings.default_username, method="admin_token")

        bearer = parse_bearer(request.headers.get("authorization"))
        if bearer and safe_equals(bearer, self.settings.admin_password):
            return Principal(username=self.settings.default_username, method="admin_token")

        cookie = request.cookies.get(COOKIE_NAME)
        if cookie:
            token = verify_cookie_signature(self.settings.session_secret, cookie)
            if token:
                user = self.lookup_session(token)
                if user:
                    return Principal(username=user, method="session", session_token_hash=hash_token(token))

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录或会话已过期",
            headers={"WWW-Authenticate": "Bearer"},
        )

    def try_authenticate(self, request: Request) -> Optional[Principal]:
        try:
            return self.authenticate(request)
        except HTTPException:
            return None

    def verify_password(self, password: str) -> bool:
        return safe_equals(password, self.settings.admin_password)
