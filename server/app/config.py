"""Runtime settings & persistent secret handling.

Environment variables
---------------------
DATA_DIR                 directory holding gateway.db + config.json (default ./data)
DATABASE_PATH            optional full override of the SQLite path
GATEWAY_ADMIN_PASSWORD   WebUI admin password (auto-generated + persisted on first boot)
GATEWAY_AGENT_TOKEN      Android agent token (auto-generated + persisted on first boot)
GATEWAY_SESSION_SECRET   cookie signing / HMAC secret (auto-generated + persisted)
GATEWAY_PUBLIC_URL       optional absolute URL of this server, used for the WebUI's
                         "Agent WS URL" hint (e.g. http://192.168.1.10:8787)
GATEWAY_SESSION_TTL_SECS WebUI session lifetime (default 7 days)
GATEWAY_KEEPALIVE_POLL_SECS  scheduler tick interval (default 30s)
GATEWAY_SMS_BACKFILL_MAX_PAGES  max pages per full SMS backfill (default 20, clamped 1..200)
GATEWAY_ADB_PATH         path to adb binary (default "adb" via PATH; empty = disabled)
GATEWAY_AGENT_APK        path to agent APK to serve/install (default <server dir>/agent.apk if present)
GATEWAY_ALLOW_ADB_UPDATE allow remote `adb install -r` via API (default false)
GATEWAY_ADB_UPDATE_TIMEOUT  timeout in seconds for remote ADB update (default 180, clamped 30..600)
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def _gen_secret(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _clamped_int_env(name: str, default: int, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, int(raw)))
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


SERVER_DIR = Path(__file__).resolve().parent.parent


class ConfigError(RuntimeError):
    pass


class ConfigStore:
    """Persists generated secrets in ``<DATA_DIR>/config.json`` (0600).

    Precedence: explicit constructor arg > environment variable > persisted
    value > freshly generated (only generated values are persisted; env-provided
    values always win and are never written back).
    """

    def __init__(self, data_dir: str | os.PathLike[str]) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "config.json"
        self._lock = threading.Lock()
        self._data: dict = {}
        self._load()

    # ------------------------------------------------------------------ io
    def _load(self) -> None:
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(self._data, dict):
                    raise ValueError("config.json must contain an object")
            except (ValueError, OSError) as exc:  # corrupted file: keep a backup
                backup = self.path.with_suffix(".json.broken")
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
                self._data = {}
                self._data["_load_error"] = str(exc)

    def _save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
        finally:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        tmp.replace(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # ---------------------------------------------------------------- access
    def get(self, key: str) -> Optional[str]:
        value = self._data.get(key)
        return value if isinstance(value, str) and value else None

    def ensure(self, key: str, generator) -> tuple[str, bool]:
        """Return ``(value, created)`` for a persisted secret."""
        with self._lock:
            existing = self.get(key)
            if existing:
                return existing, False
            value = generator()
            self._data[key] = value
            self._save()
            return value, True


@dataclass
class Settings:
    data_dir: Path
    db_path: Path
    admin_password: str
    admin_password_generated: bool
    agent_token: str
    agent_token_generated: bool
    session_secret: str
    session_ttl_secs: int = 7 * 24 * 3600
    public_url: Optional[str] = None
    keepalive_poll_secs: float = 30.0
    sms_backfill_max_pages: int = 20
    adb_path: Optional[str] = "adb"
    agent_apk: Optional[Path] = None
    allow_adb_update: bool = False
    adb_update_timeout: int = 180
    default_rpc_timeout: float = 45.0
    enable_scheduler: bool = True
    testing: bool = False
    config_path: Optional[Path] = None
    first_boot_credentials: dict = field(default_factory=dict)

    @property
    def default_username(self) -> str:
        return "admin"


def load_settings(
    *,
    data_dir: str | os.PathLike[str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
    admin_password: str | None = None,
    agent_token: str | None = None,
    session_secret: str | None = None,
    enable_scheduler: bool | None = None,
    testing: bool = False,
) -> Settings:
    data = data_dir or os.environ.get("DATA_DIR") or "./data"
    store = ConfigStore(data)

    persisted_admin = store.get("admin_password")
    if admin_password:
        admin_pw, admin_generated = admin_password, False
    elif os.environ.get("GATEWAY_ADMIN_PASSWORD"):
        admin_pw, admin_generated = os.environ["GATEWAY_ADMIN_PASSWORD"], False
    elif persisted_admin:
        admin_pw, admin_generated = persisted_admin, False
    else:
        admin_pw, _ = store.ensure("admin_password", lambda: _gen_secret(12))
        admin_generated = True

    if agent_token:
        token, token_generated = agent_token, False
    elif os.environ.get("GATEWAY_AGENT_TOKEN"):
        token, token_generated = os.environ["GATEWAY_AGENT_TOKEN"], False
    else:
        token, token_generated = store.ensure("agent_token", lambda: _gen_secret(24))

    secret, _ = (
        (session_secret, False)
        if session_secret
        else (
            (os.environ["GATEWAY_SESSION_SECRET"], False)
            if os.environ.get("GATEWAY_SESSION_SECRET")
            else store.ensure("session_secret", _gen_secret)
        )
    )

    if not token:
        raise ConfigError("agent token must not be empty")
    if not admin_pw:
        raise ConfigError("admin password must not be empty")

    if testing and enable_scheduler is None:
        enable_scheduler = False

    raw_db = db_path or os.environ.get("DATABASE_PATH")
    resolved_db = Path(raw_db) if raw_db else store.data_dir / "gateway.db"

    first_boot: dict = {}
    if admin_generated:
        first_boot["admin_password"] = admin_pw
    if token_generated:
        first_boot["agent_token"] = token

    sms_backfill_max_pages = _clamped_int_env("GATEWAY_SMS_BACKFILL_MAX_PAGES", 20, 1, 200)
    adb_update_timeout = _clamped_int_env("GATEWAY_ADB_UPDATE_TIMEOUT", 180, 30, 600)

    raw_adb_path = os.environ.get("GATEWAY_ADB_PATH")
    if raw_adb_path is None:
        adb_path: Optional[str] = "adb"
    else:
        adb_path = raw_adb_path.strip() or None

    raw_agent_apk = os.environ.get("GATEWAY_AGENT_APK")
    if raw_agent_apk is None:
        default_apk = SERVER_DIR / "agent.apk"
        agent_apk: Optional[Path] = default_apk if default_apk.is_file() else None
    elif not raw_agent_apk.strip():
        agent_apk = None
    else:
        agent_apk = Path(raw_agent_apk.strip()).expanduser()

    return Settings(
        data_dir=store.data_dir,
        db_path=Path(resolved_db),
        admin_password=admin_pw,
        admin_password_generated=admin_generated,
        agent_token=token,
        agent_token_generated=bool(token_generated),
        session_secret=secret,
        session_ttl_secs=int(os.environ.get("GATEWAY_SESSION_TTL_SECS", 7 * 24 * 3600)),
        public_url=os.environ.get("GATEWAY_PUBLIC_URL") or None,
        keepalive_poll_secs=float(os.environ.get("GATEWAY_KEEPALIVE_POLL_SECS", 30.0)),
        sms_backfill_max_pages=sms_backfill_max_pages,
        adb_path=adb_path,
        agent_apk=agent_apk,
        allow_adb_update=_bool_env("GATEWAY_ALLOW_ADB_UPDATE", False),
        adb_update_timeout=adb_update_timeout,
        enable_scheduler=(
            enable_scheduler
            if enable_scheduler is not None
            else _bool_env("GATEWAY_ENABLE_SCHEDULER", not testing)
        ),
        testing=testing,
        config_path=store.path,
        first_boot_credentials=first_boot,
    )
