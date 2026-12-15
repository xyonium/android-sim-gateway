"""SQLite persistence layer (WAL mode, single shared connection + write lock).

All tables live in one DB under ``DATA_DIR``. Writes are serialized through an
``asyncio.Lock`` so API handlers and the keep-alive scheduler can share one
connection safely; reads use ``fetchall``/``fetchone``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

log = logging.getLogger("asgw.db")

SCHEMA_VERSION = 7

#: ``meta`` key holding the persisted audio-bridge configuration
#: (``{"audio_backend": ..., "input_device": ..., "output_device": ...}``).
CALLS_CONFIG_KEY = "calls_config"

#: ``meta`` key holding the Phase 3 dedicated single-phone transparent egress
#: gateway settings (OpenWrt PassWall SOCKS5 node pool). See
#: :data:`DEFAULT_EGRESS_CONFIG` for the shape.
EGRESS_CONFIG_KEY = "egress_config"

#: Default egress-gateway configuration persisted under
#: :data:`EGRESS_CONFIG_KEY`.
#:
#: The phone points its Static Wi-Fi ``Gateway`` + ``DNS`` at this gateway, so
#: *everything* the handset sends (including the modem's IKEv2/IPsec UDP
#: 500/4500 to the carrier ePDG) is captured by a transparent ``sing-box``
#: sidecar for this ONE device and routed to the active SIM's PassWall SOCKS5
#: node. Ordinary home-LAN traffic never passes through it.
#:
#: ``mode``
#:     * ``"auto"``   — follow the active SIM's ``MCC-MNC`` rule
#:     * ``"manual"`` — pin ``manual_proxy_id``
#:     * ``"direct"`` — everything direct (gateway effectively disabled)
#:     * ``"block"``  — fail-closed: reject every non-bypass connection
#: ``default_action`` applies in ``auto`` mode when no rule matches the SIM.
#: ``inbound_mode`` is ``"tproxy"`` (dedicated Linux LAN gateway container:
#: IP forwarding + iptables TPROXY on TCP+UDP) or ``"tun"``.
DEFAULT_EGRESS_CONFIG: dict[str, Any] = {
    "enabled": False,
    "mode": "auto",
    "manual_proxy_id": None,
    "default_action": "direct",
    "bypass_china": True,
    "bypass_google": True,
    "bypass_xiaomi_apple": True,
    "custom_bypass_domains": [],
    "custom_bypass_cidrs": [],
    "lan_dns": "192.168.1.10",
    "remote_dns": "1.1.1.1",
    "tun_address": "172.19.0.1/30",
    "tproxy_port": 7895,
    "dns_listen_port": 53,
    "inbound_mode": "tproxy",
    "config_output_path": "",
    "reload_command": "",
}

#: Every enum-ish config value and the choices it accepts (validated by both
#: ``Database.set_egress_config`` and the Pydantic request model).
EGRESS_MODES = ("auto", "manual", "direct", "block")
EGRESS_DEFAULT_ACTIONS = ("direct", "block")
EGRESS_INBOUND_MODES = ("tproxy", "tun")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sms_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    direction       TEXT NOT NULL CHECK (direction IN ('in','out')),
    slot_index      INTEGER,
    sub_id          INTEGER,
    address         TEXT NOT NULL,
    body            TEXT NOT NULL,
    ts              INTEGER NOT NULL,
    received_at     INTEGER,
    system_sms_id   INTEGER,
    read            INTEGER NOT NULL DEFAULT 0,
    source          TEXT NOT NULL DEFAULT 'agent',
    profile_iccid   TEXT,
    fingerprint     TEXT,
    created_at      INTEGER NOT NULL,
    -- (address, ts) is part of the key: Android SMS ids restart after a
    -- factory reset, and the same id from a different sender is a new message.
    UNIQUE (direction, slot_index, system_sms_id, address, ts),
    UNIQUE (direction, slot_index, address, body, ts)
);
CREATE INDEX IF NOT EXISTS idx_sms_ts ON sms_messages(ts DESC);
CREATE INDEX IF NOT EXISTS idx_sms_slot ON sms_messages(slot_index, ts DESC);
CREATE INDEX IF NOT EXISTS idx_sms_dir ON sms_messages(direction, ts DESC);
CREATE INDEX IF NOT EXISTS idx_sms_fp ON sms_messages(fingerprint);

CREATE TABLE IF NOT EXISTS esim_profiles (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_index      INTEGER NOT NULL,
    se_index        INTEGER NOT NULL,
    eid             TEXT,
    isdr_aid        TEXT,
    iccid           TEXT NOT NULL,
    state           TEXT,
    nickname        TEXT,
    provider_name   TEXT,
    profile_name    TEXT,
    profile_class   TEXT,
    is_estk_dual_se INTEGER NOT NULL DEFAULT 0,
    updated_at      INTEGER NOT NULL,
    UNIQUE (slot_index, se_index, iccid)
);

CREATE TABLE IF NOT EXISTS slot_snapshots (
    slot_index      INTEGER PRIMARY KEY,
    json            TEXT NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_channels (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    kind            TEXT NOT NULL,
    config          TEXT NOT NULL DEFAULT '{}',
    enabled         INTEGER NOT NULL DEFAULT 1,
    last_status     TEXT,
    last_error      TEXT,
    last_sent_at    INTEGER,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS keepalive_tasks (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    enabled             INTEGER NOT NULL DEFAULT 1,
    interval_ms         INTEGER NOT NULL,
    -- v3: 'sms' = 自动切卡发短信, 'reminder' = 仅通知提醒（不绑定卡槽）
    -- v4: + 'micro_data' = 自动切卡微流量, 'call' = 自动切卡短拨号振铃
    task_type           TEXT NOT NULL DEFAULT 'sms',
    -- v4: JSON object of type-specific parameters, NULL when the type needs none
    --     micro_data → {"url": "...", "timeout_ms": 20000}
    --     call       → {"ring_secs": 8}
    action_config       TEXT,
    -- reminder only: free-form card label ("英国 Giffgaff" / "香港 ClubSIM")
    sim_label           TEXT,
    -- reminder only: JSON array of channel ids ("[1,2]"), NULL = all enabled
    -- channels subscribing to notify_keepalive
    channel_ids         TEXT,
    slot_index          INTEGER DEFAULT 0,
    se_index            INTEGER,
    iccid               TEXT,
    keep_iccid          TEXT,
    to_address          TEXT NOT NULL DEFAULT '',
    message             TEXT NOT NULL,
    restore_previous    INTEGER NOT NULL DEFAULT 1,
    last_run_at         INTEGER,
    last_status         TEXT,
    last_error          TEXT,
    next_run_at         INTEGER,
    run_count           INTEGER NOT NULL DEFAULT 0,
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS keepalive_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL,
    started_at      INTEGER NOT NULL,
    finished_at     INTEGER,
    status          TEXT NOT NULL,
    trigger         TEXT NOT NULL DEFAULT 'manual',
    detail          TEXT,
    error           TEXT
);
CREATE INDEX IF NOT EXISTS idx_ka_runs_task ON keepalive_runs(task_id, started_at DESC);

CREATE TABLE IF NOT EXISTS audit_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              INTEGER NOT NULL,
    category        TEXT NOT NULL,
    action          TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'ok',
    slot_index      INTEGER,
    se_index        INTEGER,
    iccid           TEXT,
    message         TEXT,
    detail          TEXT,
    actor           TEXT NOT NULL DEFAULT 'webui',
    related_id      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_cat ON audit_events(category, ts DESC);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash      TEXT PRIMARY KEY,
    username        TEXT NOT NULL,
    created_at      INTEGER NOT NULL,
    expires_at      INTEGER NOT NULL
);

-- Phase 2B: one row per call, updated in place while the call progresses
-- (ringing → active/answered → ended/missed). ``started_at`` / ``ended_at`` are
-- epoch **milliseconds** like every other timestamp in this schema;
-- ``duration_sec`` is the derived talk time in whole seconds.
CREATE TABLE IF NOT EXISTS call_logs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    direction    TEXT NOT NULL CHECK (direction IN ('in','out','unknown')),
    number       TEXT NOT NULL DEFAULT '',
    slot_index   INTEGER,
    sub_id       INTEGER,
    status       TEXT NOT NULL DEFAULT 'ringing',  -- ringing | active | answered | missed | ended
    started_at   INTEGER NOT NULL,
    answered_at  INTEGER,
    ended_at     INTEGER,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_call_logs_ts ON call_logs(started_at DESC);

-- Phase 3 (schema v7): OpenWrt PassWall SOCKS5 node pool.
-- The user exposes individual country nodes on PassWall as SOCKS5 listeners
-- (192.168.1.10:1081 = HK, :1082 = US, :1083 = UK …). One row per listener;
-- ``last_*`` columns cache the result of a real RFC 1928 TCP + UDP ASSOCIATE
-- probe so Fail-Closed routing can refuse a node that cannot carry IKEv2.
CREATE TABLE IF NOT EXISTS socks_proxies (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    region            TEXT NOT NULL DEFAULT '',
    host              TEXT NOT NULL,
    port              INTEGER NOT NULL,
    username          TEXT NOT NULL DEFAULT '',
    password          TEXT NOT NULL DEFAULT '',
    enabled           INTEGER NOT NULL DEFAULT 1,
    last_probe_at     INTEGER,
    last_probe_ok     INTEGER,
    last_udp_ok       INTEGER,
    last_probe_ms     INTEGER,
    last_probe_detail TEXT,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);

-- Phase 3 (schema v6): per-SIM/PLMN VoWiFi egress rules.
-- One row per (MCC, MNC[, ICCID]) telling the egress gateway which PassWall
-- SOCKS5 node must carry that SIM's traffic. ``proxy_group`` / ``selected_node``
-- are the **legacy v6 Clash-side-router** columns: they are kept (never
-- rewritten) so the v6 → v7 upgrade is lossless, but v7 routing only reads
-- ``proxy_id`` (NULL = ``direct`` or ``block`` depending on ``fail_closed``).
CREATE TABLE IF NOT EXISTS egress_rules (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    enabled           INTEGER NOT NULL DEFAULT 1,
    mcc               TEXT NOT NULL,
    mnc               TEXT NOT NULL,
    iccid             TEXT,
    epdg_override     TEXT,
    proxy_group       TEXT NOT NULL DEFAULT '',
    selected_node     TEXT NOT NULL DEFAULT '',
    fail_closed       INTEGER NOT NULL DEFAULT 1,
    auto_switch       INTEGER NOT NULL DEFAULT 1,
    last_probe_at     INTEGER,
    last_probe_ok     INTEGER,
    last_probe_ms     INTEGER,
    last_probe_detail TEXT,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL,
    -- v7: FK-logical reference into socks_proxies (no SQLite FK constraint:
    -- deleting a node must be able to NULL this out explicitly).
    proxy_id          INTEGER
);
CREATE INDEX IF NOT EXISTS idx_egress_plmn ON egress_rules(mcc, mnc);
"""

#: ``call_logs.status`` values (PROTOCOL.md has no such column; this is the
#: server-side lifecycle of one call row).
CALL_STATUSES = ("ringing", "active", "answered", "missed", "ended")

#: Statuses that still describe a live call (a new call row is only created when
#: the previous one already reached a terminal status).
CALL_LIVE_STATUSES = ("ringing", "active", "answered")


def _now() -> int:
    return int(time.time() * 1000)


# --- schema migrations ------------------------------------------------------
# v2: sms_messages UNIQUE (direction, slot_index, system_sms_id) →
#     UNIQUE (direction, slot_index, system_sms_id, address, ts) so a phone
#     factory reset (ids restart at 1) cannot silently drop real messages.
_SMS_COLUMNS = (
    "id, direction, slot_index, sub_id, address, body, ts, received_at, system_sms_id,"
    " read, source, profile_iccid, fingerprint, created_at"
)


_SMS_INDEXES = {
    "idx_sms_ts": "CREATE INDEX IF NOT EXISTS idx_sms_ts ON sms_messages(ts DESC)",
    "idx_sms_slot": "CREATE INDEX IF NOT EXISTS idx_sms_slot ON sms_messages(slot_index, ts DESC)",
    "idx_sms_dir": "CREATE INDEX IF NOT EXISTS idx_sms_dir ON sms_messages(direction, ts DESC)",
    "idx_sms_fp": "CREATE INDEX IF NOT EXISTS idx_sms_fp ON sms_messages(fingerprint)",
}


def _create_sms_table_sql() -> str:
    """``CREATE TABLE`` statement (no indexes) for ``sms_messages``."""
    start = _SCHEMA.index("CREATE TABLE IF NOT EXISTS sms_messages")
    end = _SCHEMA.index("CREATE TABLE IF NOT EXISTS esim_profiles")
    return _SCHEMA[start:end].split("CREATE INDEX")[0].rstrip().rstrip(";") + ";"


def _migrate_sms_unique(conn: sqlite3.Connection) -> None:
    """Rebuild ``sms_messages`` with the v2 UNIQUE key, keeping every row.

    Every DDL statement runs as its own implicit transaction
    (``legacy_alter_table`` keeps ``ALTER TABLE RENAME`` from rewriting index
    references), so no explicit ``BEGIN``/``COMMIT`` is involved and a
    half-applied migration can always be retried.
    """
    conn.execute("PRAGMA legacy_alter_table=ON")
    try:
        conn.execute("ALTER TABLE sms_messages RENAME TO sms_messages_v1")
        # the old auto-named UNIQUE indexes are dropped with the table itself
        for index_sql in _SMS_INDEXES.values():
            conn.execute("DROP INDEX IF EXISTS " + index_sql.split("ON")[0].split("EXISTS")[1].strip())
        # a fresh table may already exist (new install path) — reuse it
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sms_messages'"
        ).fetchone():
            conn.execute("DROP TABLE sms_messages")
        conn.execute(_create_sms_table_sql())
        conn.execute(
            f"INSERT OR IGNORE INTO sms_messages({_SMS_COLUMNS})"
            f" SELECT {_SMS_COLUMNS} FROM sms_messages_v1 ORDER BY ts, id"
        )
        conn.execute("DROP TABLE sms_messages_v1")
        for index_sql in _SMS_INDEXES.values():
            conn.execute(index_sql)
    finally:
        conn.execute("PRAGMA legacy_alter_table=OFF")


# v3: multi-type keep-alive. ``reminder`` tasks never touch a SIM slot or an
# eSIM profile, so they need a type discriminator, a free-form card label and
# an optional push-channel allowlist. All of it is additive: existing rows stay
# ``task_type='sms'`` and keep every column they already had.
_KEEPALIVE_V3_COLUMNS: tuple[tuple[str, str], ...] = (
    ("task_type", "TEXT NOT NULL DEFAULT 'sms'"),
    ("sim_label", "TEXT"),
    ("channel_ids", "TEXT"),
)
_KEEPALIVE_V3_COLUMNS_NAMES = tuple(name for name, _ in _KEEPALIVE_V3_COLUMNS)


def _table_columns(conn: sqlite3.Connection, table: str) -> dict[str, sqlite3.Row]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return {}
    return {str(r[1]): r for r in rows}


def _migrate_keepalive_v3(conn: sqlite3.Connection) -> list[str]:
    """Add the v3 keep-alive columns to ``keepalive_tasks`` (idempotent).

    ``ALTER TABLE ... ADD COLUMN`` never rewrites existing rows, so every
    existing task keeps its data and simply defaults to ``task_type='sms'``.
    The column list is read first so a fresh database (where ``_SCHEMA``
    already created them) or a re-run of a half-applied migration is a no-op.
    """
    cols = _table_columns(conn, "keepalive_tasks")
    if not cols:
        return []
    added: list[str] = []
    for name, decl in _KEEPALIVE_V3_COLUMNS:
        if name in cols:
            continue
        conn.execute(f"ALTER TABLE keepalive_tasks ADD COLUMN {name} {decl}")
        added.append(name)
    if added:
        log.info("keepalive_tasks migrated to v3 (added %s)", ", ".join(added))
    # Backfill: an old task could never have had an empty recipient.
    conn.execute("UPDATE keepalive_tasks SET to_address = '' WHERE to_address IS NULL")
    return added


# v4: ``micro_data`` / ``call`` keep-alive types need type-specific parameters
# (probe URL + timeout, ring duration) that are meaningless for ``sms`` and
# ``reminder``. One nullable JSON column carries them instead of growing the
# table by two columns per future task type:
#     micro_data → {"url": "https://connectivitycheck.gstatic.com/generate_204", "timeout_ms": 20000}
#     call       → {"ring_secs": 8}     (the dialed number lives in to_address)
_KEEPALIVE_V4_COLUMNS: tuple[tuple[str, str], ...] = (("action_config", "TEXT"),)
_KEEPALIVE_V4_COLUMNS_NAMES = tuple(name for name, _ in _KEEPALIVE_V4_COLUMNS)


def _migrate_keepalive_v4(conn: sqlite3.Connection) -> list[str]:
    """Add the v4 ``action_config`` column to ``keepalive_tasks`` (idempotent).

    Pure ``ALTER TABLE ... ADD COLUMN``: existing rows keep every value and
    simply read back ``NULL`` (= "this task type has no extra parameters").
    The column is probed first so a fresh database (``_SCHEMA`` already has it)
    or a re-run of a half-applied migration is a no-op.
    """
    cols = _table_columns(conn, "keepalive_tasks")
    if not cols:
        return []
    added: list[str] = []
    for name, decl in _KEEPALIVE_V4_COLUMNS:
        if name in cols:
            continue
        conn.execute(f"ALTER TABLE keepalive_tasks ADD COLUMN {name} {decl}")
        added.append(name)
    if added:
        log.info("keepalive_tasks migrated to v4 (added %s)", ", ".join(added))
    return added


def _create_keepalive_table_sql() -> str:
    """``CREATE TABLE`` statement for ``keepalive_tasks`` straight from ``_SCHEMA``."""
    start = _SCHEMA.index("CREATE TABLE IF NOT EXISTS keepalive_tasks")
    end = _SCHEMA.index("CREATE TABLE IF NOT EXISTS keepalive_runs")
    return _SCHEMA[start:end].rstrip().rstrip(";") + ";"


def _keepalive_needs_rebuild(conn: sqlite3.Connection) -> bool:
    """True when ``slot_index`` is still ``NOT NULL`` (v1/v2 shipped it that way).

    A ``reminder`` task is deliberately *unbound*: ``slot_index`` must be able to
    stay ``NULL``. ``ALTER TABLE ADD COLUMN`` cannot relax an existing NOT NULL,
    so such a database needs the table rebuilt once.
    """
    col = _table_columns(conn, "keepalive_tasks").get("slot_index")
    return bool(col is not None and col[3])  # row index 3 = notnull flag


def _rebuild_keepalive_table(conn: sqlite3.Connection) -> None:
    """Recreate ``keepalive_tasks`` with nullable ``slot_index``, keeping every row.

    Mirrors ``_migrate_sms_unique``: each DDL statement is its own implicit
    transaction, so a half-finished rebuild is retried on the next start.
    """
    conn.execute("PRAGMA legacy_alter_table=ON")
    try:
        conn.execute("ALTER TABLE keepalive_tasks RENAME TO keepalive_tasks_v2")
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='keepalive_tasks'"
        ).fetchone():
            conn.execute("DROP TABLE keepalive_tasks")
        conn.execute(_create_keepalive_table_sql())
        old_cols = set(_table_columns(conn, "keepalive_tasks_v2"))
        new_cols = [
            name for name in _table_columns(conn, "keepalive_tasks") if name in old_cols
        ]
        columns = ", ".join(new_cols)
        conn.execute(
            f"INSERT INTO keepalive_tasks({columns}) SELECT {columns} FROM keepalive_tasks_v2"
        )
        conn.execute("DROP TABLE keepalive_tasks_v2")
    finally:
        conn.execute("PRAGMA legacy_alter_table=OFF")


def _schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.Error:
        return 0
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


# v5: call control. ``call_logs`` is a brand-new additive table (no existing
# row is rewritten), so the whole migration is the ``CREATE TABLE IF NOT
# EXISTS`` block in ``_SCHEMA`` plus its index. The probe below only exists so
# ``migration_notes`` can report what actually happened on this boot.
def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    )


# v7: the side-router (mihomo/sing-box Clash API) design is replaced by a pool
# of OpenWrt PassWall **SOCKS5** listeners plus a dedicated single-phone
# transparent gateway. Two additive changes, no row is ever rewritten:
#   * ``socks_proxies`` — brand new table (``CREATE TABLE IF NOT EXISTS``)
#   * ``egress_rules.proxy_id`` — new nullable column (``ALTER TABLE ADD``)
# The v6 columns (``proxy_group`` / ``selected_node`` / ``last_probe_*``) stay
# in place so a v6 database keeps every value and can be rolled back.
_RULE_V7_COLUMNS: tuple[tuple[str, str], ...] = (("proxy_id", "INTEGER"),)


def _migrate_egress_v7(conn: sqlite3.Connection) -> list[str]:
    """Add ``egress_rules.proxy_id`` (idempotent, lossless).

    ``ALTER TABLE ... ADD COLUMN`` never rewrites existing rows: every v6 rule
    keeps its PLMN, ePDG override, Fail-Closed flag and probe history, and
    simply starts out with ``proxy_id = NULL``. The column list is read first,
    so a fresh database (``_SCHEMA`` already declares it) or a re-run after a
    half-applied migration is a no-op.
    """
    cols = _table_columns(conn, "egress_rules")
    if not cols:
        return []
    added: list[str] = []
    for name, decl in _RULE_V7_COLUMNS:
        if name in cols:
            continue
        conn.execute(f"ALTER TABLE egress_rules ADD COLUMN {name} {decl}")
        added.append(name)
    if added:
        log.info("egress_rules migrated to v7 (added %s)", ", ".join(added))
    return added


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()
        # Filled in by ``connect()``: what the last schema upgrade changed.
        self.migration_notes: dict = {}

    # ------------------------------------------------------------- lifecycle
    def connect(self) -> None:
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        for pragma in ("wal_autocheckpoint=1000",):
            try:
                conn.execute(f"PRAGMA {pragma}")
            except sqlite3.Error:
                pass
        self._conn = conn
        previous_version = _schema_version(conn)
        # v1 → v2 rebuilds sms_messages; capture the link *before* the new
        # script runs, because CREATE TABLE IF NOT EXISTS will not add the
        # v3 columns to a keepalive_tasks table created by an older release.
        keepalive_existed = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='keepalive_tasks'"
            ).fetchone()
        )
        call_logs_existed = _has_table(conn, "call_logs")
        egress_rules_existed = _has_table(conn, "egress_rules")
        socks_proxies_existed = _has_table(conn, "socks_proxies")
        conn.executescript(_SCHEMA)
        if previous_version == 1 and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sms_messages'"
        ).fetchone():
            _migrate_sms_unique(conn)
        keepalive_columns = _table_columns(conn, "keepalive_tasks")
        if keepalive_existed or (previous_version and previous_version < SCHEMA_VERSION):
            _migrate_keepalive_v3(conn)
        rebuilt = False
        if keepalive_existed and _keepalive_needs_rebuild(conn):
            _rebuild_keepalive_table(conn)
            rebuilt = True
            log.info("keepalive_tasks rebuilt (slot_index is now nullable for reminder tasks)")
        # v4 runs *after* a possible rebuild: the rebuilt table is created from
        # ``_SCHEMA`` (already v4) but the INSERT only copies the columns that
        # existed, so a second probe here is what guarantees the column exists.
        keepalive_v4_added: list[str] = []
        if keepalive_existed or (previous_version and previous_version < SCHEMA_VERSION):
            keepalive_v4_added = _migrate_keepalive_v4(conn)
        # v7 runs for every database that predates it. A fresh database already
        # has ``proxy_id`` (``_SCHEMA`` declares it) so the probe returns [].
        egress_v7_added: list[str] = []
        if previous_version < SCHEMA_VERSION:
            egress_v7_added = _migrate_egress_v7(conn)
        with conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
        self.migration_notes = {
            "previous_version": previous_version,
            "keepalive_v3_added": sorted(
                set(_KEEPALIVE_V3_COLUMNS_NAMES) - set(keepalive_columns)
            )
            if keepalive_existed
            else [],
            "keepalive_rebuilt": rebuilt,
            "keepalive_v4_added": keepalive_v4_added,
            # v5 is additive: a brand-new call_logs table on an older database
            "call_logs_created": not call_logs_existed,
            # v6 is additive too: egress_rules is a brand-new table and the
            # side-router config lives in ``meta`` (no row is rewritten).
            "egress_rules_created": not egress_rules_existed,
            # v7: PassWall SOCKS5 pool table + the nullable ``proxy_id`` column
            # added to the existing egress rules (every v6 value is preserved).
            "socks_proxies_created": not socks_proxies_existed,
            "egress_v7_added": egress_v7_added,
        }
        if not call_logs_existed:
            log.info("call_logs table created (schema v5: call control)")
        if not egress_rules_existed:
            log.info("egress_rules table created (schema v6: VoWiFi egress side-router)")
        if not socks_proxies_existed:
            log.info("socks_proxies table created (schema v7: PassWall SOCKS5 node pool)")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.connect()
        assert self._conn is not None
        return self._conn

    # ----------------------------------------------------------------- reads
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        cur = self.conn.execute(sql, tuple(params))
        return [dict(row) for row in cur.fetchall()]

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[dict]:
        cur = self.conn.execute(sql, tuple(params))
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def scalar(self, sql: str, params: Sequence[Any] = ()) -> Any:
        cur = self.conn.execute(sql, tuple(params))
        row = cur.fetchone()
        return None if row is None else row[0]

    # ---------------------------------------------------------------- writes
    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        cur = self.conn.execute(sql, tuple(params))
        return cur.lastrowid or 0

    def _write(self, fn):
        if self.conn.in_transaction:
            return fn()
        self.conn.execute("BEGIN")
        try:
            result = fn()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        if self.conn.in_transaction:
            self.conn.execute("COMMIT")
        return result

    async def write(self, fn):
        """Serialize a write callable under the async lock."""
        async with self._lock:
            return self._write(fn)

    async def execute_async(self, sql: str, params: Sequence[Any] = ()) -> int:
        return await self.write(lambda: self.execute(sql, params))

    def execute_many(self, sql: str, rows: Iterable[Sequence[Any]]) -> int:
        cur = self.conn.executemany(sql, [tuple(r) for r in rows])
        return cur.rowcount

    async def execute_many_async(self, sql: str, rows: Iterable[Sequence[Any]]) -> int:
        rows = list(rows)
        return await self.write(lambda: self.execute_many(sql, rows))

    async def upsert_profile_rows(self, rows: list[tuple]) -> int:
        return await self.execute_many_async(
            """
            INSERT INTO esim_profiles
                (slot_index, se_index, eid, isdr_aid, iccid, state, nickname,
                 provider_name, profile_name, profile_class, is_estk_dual_se, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(slot_index, se_index, iccid) DO UPDATE SET
                eid=excluded.eid,
                isdr_aid=excluded.isdr_aid,
                state=excluded.state,
                nickname=COALESCE(excluded.nickname, esim_profiles.nickname),
                provider_name=COALESCE(excluded.provider_name, esim_profiles.provider_name),
                profile_name=COALESCE(excluded.profile_name, esim_profiles.profile_name),
                profile_class=COALESCE(excluded.profile_class, esim_profiles.profile_class),
                is_estk_dual_se=excluded.is_estk_dual_se,
                updated_at=excluded.updated_at
            """,
            rows,
        )

    async def snapshot_slots(self, slots: list[dict]) -> None:
        now = _now()
        rows = [
            (int(s.get("slot_index", i)), json.dumps(s, ensure_ascii=False), now)
            for i, s in enumerate(slots)
            if isinstance(s, dict) and s.get("slot_index", i) is not None
        ]
        if not rows:
            return
        await self.execute_many_async(
            "INSERT INTO slot_snapshots(slot_index, json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(slot_index) DO UPDATE SET json=excluded.json, updated_at=excluded.updated_at",
            rows,
        )

    def cached_slots(self) -> list[dict]:
        return [json.loads(r["json"]) for r in self.query("SELECT json FROM slot_snapshots ORDER BY slot_index")]

    # ----------------------------------------------------------------- misc
    def get_meta(self, key: str) -> Optional[str]:
        row = self.query_one("SELECT value FROM meta WHERE key = ?", (key,))
        return None if row is None else row["value"]

    def set_meta(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_meta_json(self, key: str) -> dict:
        """Decode a ``meta`` value as a JSON object; corrupt/missing → ``{}``."""
        raw = self.get_meta(key)
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("meta key %r holds invalid JSON (ignored)", key)
            return {}
        return value if isinstance(value, dict) else {}

    def set_meta_json(self, key: str, value: dict) -> None:
        self.set_meta(key, json.dumps(value, ensure_ascii=False))

    def set_meta_async(self, key: str, value: str) -> Any:
        """``set_meta`` serialized under the shared write lock (call it from tasks)."""
        return self.write(lambda: self.set_meta(key, value))

    # ------------------------------------------------------------- egress
    @staticmethod
    def _coerce_egress_value(key: str, default: Any, value: Any) -> Any:
        """Coerce one stored/requested value to the shape of its default.

        ``DEFAULT_EGRESS_CONFIG`` mixes four shapes: booleans (bypass
        switches), ints (ports), ``None``-or-int (``manual_proxy_id``), lists
        of strings (domain / CIDR blacklists) and free text. Anything that
        cannot be coerced falls back to ``default`` so a corrupt ``meta`` row
        can never crash the egress service.
        """
        if default is None:
            # ``manual_proxy_id``: None or a positive int
            if value is None or value == "":
                return None
            try:
                proxy_id = int(value)
            except (TypeError, ValueError):
                return None
            return proxy_id if proxy_id > 0 else None
        if isinstance(default, bool):
            return bool(value)
        if isinstance(default, int):
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        if isinstance(default, (list, tuple)):
            if value is None:
                return []
            if isinstance(value, str):
                value = value.replace("\r", "\n").split("\n")
            if not isinstance(value, (list, tuple, set)):
                return list(default)
            out: list[str] = []
            for item in value:
                text = str(item or "").strip()
                if text and text not in out:
                    out.append(text)
            return out
        return "" if value is None else str(value)

    def get_egress_config(self) -> dict[str, Any]:
        """Merged egress config (stored JSON over :data:`DEFAULT_EGRESS_CONFIG`)."""
        merged = dict(DEFAULT_EGRESS_CONFIG)
        raw = self.get_meta_json(EGRESS_CONFIG_KEY)
        for key, default in DEFAULT_EGRESS_CONFIG.items():
            if key not in raw:
                continue
            merged[key] = self._coerce_egress_value(key, default, raw[key])
        return merged

    def set_egress_config(self, config: dict[str, Any]) -> dict[str, Any]:
        clean = dict(DEFAULT_EGRESS_CONFIG)
        for key, default in DEFAULT_EGRESS_CONFIG.items():
            clean[key] = self._coerce_egress_value(key, default, config.get(key, default))
        if clean["mode"] not in EGRESS_MODES:
            clean["mode"] = DEFAULT_EGRESS_CONFIG["mode"]
        if clean["default_action"] not in EGRESS_DEFAULT_ACTIONS:
            clean["default_action"] = DEFAULT_EGRESS_CONFIG["default_action"]
        if clean["inbound_mode"] not in EGRESS_INBOUND_MODES:
            clean["inbound_mode"] = DEFAULT_EGRESS_CONFIG["inbound_mode"]
        for key, low, high in (
            ("tproxy_port", 1, 65535),
            ("dns_listen_port", 1, 65535),
        ):
            clean[key] = max(low, min(int(clean[key]), high))
        self.set_meta_json(EGRESS_CONFIG_KEY, clean)
        return clean

    # ------------------------------------------------------- socks proxies
    def clear_proxy_references(self, proxy_id: int) -> int:
        """Detach every reference to a deleted SOCKS5 proxy.

        Rules that pointed at it fall back to ``proxy_id = NULL`` (= ``direct``
        in auto/manual mode unless Fail-Closed turns them into ``block``) and
        a ``manual_proxy_id`` pin is cleared, so a deleted node can never be
        resolved into a ``socks-<id>`` outbound that no longer exists.
        """
        cur = self.conn.execute(
            "UPDATE egress_rules SET proxy_id = NULL, updated_at = ? WHERE proxy_id = ?",
            (_now(), int(proxy_id)),
        )
        rules_cleared = cur.rowcount
        config = self.get_egress_config()
        if config.get("manual_proxy_id") == int(proxy_id):
            config["manual_proxy_id"] = None
            self.set_egress_config(config)
        return rules_cleared

    def ping(self) -> bool:
        return self.scalar("SELECT 1") == 1

    def journal_mode(self) -> str:
        return str(self.scalar("PRAGMA journal_mode") or "").lower()

    def expire_sessions(self, now_secs: Optional[int] = None) -> int:
        """Delete expired session rows.

        ``sessions.expires_at`` is stored in **epoch seconds** (see
        ``AuthManager.create_session``); comparing against milliseconds here
        would wipe every live session on each call.
        """
        now_secs = int(time.time()) if now_secs is None else int(now_secs)
        cur = self.conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_secs,))
        return cur.rowcount


def now_ms() -> int:
    return _now()
