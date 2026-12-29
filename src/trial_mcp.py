"""Zero-dependency single-process SQLite trial MCP server (`unitares-trial`).

Provides a minimal 6-tool local experience over MCP stdio using only base
package dependencies (`mcp`, `governance_core`, `src.knowledge_graph` tag/status
helpers, `src.portable_bundle`) and Python's stdlib ``sqlite3``. Intentionally
isolated from `src.db`, `src.cache`, `asyncpg`, `redis`, and `src.mcp_handlers`.

A check-in is a record by default: the trial scores nothing. Setting
``UNITARES_CHECKIN_ASSESSOR=eisv`` adds the advisory EISV estimate to each one.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import threading
from typing import Any, Awaitable, Callable, Sequence
import unicodedata
import uuid

from mcp.server.stdio import stdio_server
from mcp.types import Resource, TextContent, Tool

import governance_core as gc
from src.checkin_assessor import (
    ASSESSOR_EISV,
    ASSESSOR_NONE,
    CHECKIN_ASSESSOR_ENV,
    CheckinAssessorConfigError,
    checkin_assessor,
)
from src.knowledge_graph import (
    CLOSURE_CLASS_ADMITTING_STATUSES,
    VALID_DISCOVERY_STATUSES,
    normalize_tags,
)
from src.mcp_compat import make_lowlevel_server
from src.portable_bundle import canonical_json, create_bundle, validate_bundle
from src.versioning import load_version_from_file


SCHEMA_VERSION = 3
PREDICTION_TTL_SECONDS = 3600.0
MAX_SUMMARY_LEN = 1000
MAX_DETAILS_LEN = 98304
MAX_NOTE_LEN = 16000
_CORE_BUNDLE_KEYS = frozenset({
    "id",
    "agent_id",
    "type",
    "summary",
    "details",
    "tags",
    "severity",
    "status",
    "closure_class",
    "timestamp",
    "created_at",
    "updated_at",
    "resolved_at",
    "superseded_by",
})

_INSTRUCTIONS_HEAD = (
    "UNITARES (trial mode): local single-machine SQLite record with 6 core tools. "
    "Search prior findings (`search_shared_memory`), record discoveries or supersede stale ones "
    "(`store_finding`), resolve or annotate findings (`update_finding`), bind sessions (`start_session`), "
    "record a check-in at a milestone (`sync_state`), and record what happened (`record_result`). "
    "Responses return bare results by default (pass response_mode='full' for detail). "
)
_INSTRUCTIONS_TAIL = (
    "Multi-host edit leases and multi-model consult/request_review require the full stack. "
    "Export findings anytime via `unitares-trial export-bundle <dir>`."
)
TRIAL_INSTRUCTIONS = (
    _INSTRUCTIONS_HEAD
    + "A check-in is a record: nothing is scored, paused or blocked. "
    + _INSTRUCTIONS_TAIL
)
TRIAL_INSTRUCTIONS_EISV = (
    _INSTRUCTIONS_HEAD
    + "Each check-in also returns an advisory EISV estimate (posture='observe': it never pauses or blocks). "
    + _INSTRUCTIONS_TAIL
)


def trial_assessor() -> str:
    """The trial's check-in assessor: ``none`` unless the operator names one.

    Same variable and values as the server (``src.checkin_assessor``), other
    default: the server falls back to ``eisv``, the trial to ``none``. An
    unknown value raises CheckinAssessorConfigError in both.
    """
    if not os.getenv(CHECKIN_ASSESSOR_ENV, "").strip():
        return ASSESSOR_NONE
    return checkin_assessor()


def trial_instructions(assessor: str) -> str:
    return TRIAL_INSTRUCTIONS_EISV if assessor == ASSESSOR_EISV else TRIAL_INSTRUCTIONS


VALID_DISCOVERY_TYPES = frozenset({
    "architectural_decision",
    "bug_found",
    "bug_fix",
    "documentation",
    "experiment",
    "exploration",
    "improvement",
    "insight",
    "learning",
    "note",
    "observation",
    "pattern",
    "question",
    "refactoring",
    "rule",
    "topic_rollup",
})
_DISCOVERY_TYPE_ALIASES = {"bug": "bug_found"}
VALID_SEVERITIES = frozenset({"low", "medium", "high", "critical"})
CLOSURE_CLASSES = frozenset({"duplicate", "fix_verified", "not_reproducible", "obsolete", "unobserved"})
UPDATABLE_STATUSES = frozenset({"open", "resolved", "closed", "wont_fix", "archived"})
_CLOSING_STATUSES = frozenset({"resolved", "closed", "wont_fix", "superseded"})
VALID_OUTCOME_TYPES = frozenset({
    "test_passed",
    "test_failed",
    "task_completed",
    "task_failed",
    "tool_rejected",
    "dialectic_resolved",
})
_BAD_OUTCOME_TYPES = frozenset({"test_failed", "task_failed", "tool_rejected"})
_FTS_TOKEN_RE = re.compile(r"[^\W_]+")


def default_db_path() -> Path:
    """Return the XDG-scoped local SQLite path for single-process trial state."""
    override = os.getenv("UNITARES_TRIAL_DB", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.getenv("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    return base / "unitares" / "trial.sqlite3"


def _trial_version() -> str:
    return load_version_from_file(Path(__file__).resolve().parent.parent)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _json_response(payload: dict[str, Any]) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


def _error_response(message: str, **extra: Any) -> list[TextContent]:
    body: dict[str, Any] = {"success": False, "error": message}
    body.update(extra)
    return _json_response(body)


def _validate_unit_interval(value: Any, name: str, *, allow_none: bool = False) -> tuple[float | None, str | None]:
    if value is None:
        return (None, None) if allow_none else (None, f"{name} must be a number in [0.0, 1.0]")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{name} must be a finite number in [0.0, 1.0]"
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1.0:
        return None, f"{name} must be in [0.0, 1.0]"
    return num, None


def _norm_search_text(text: str) -> str:
    """Fold width, case, and Latin combining marks to match FTS5 unicode61."""
    out: list[str] = []
    skip_mn = False
    for ch in unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text).casefold()):
        if unicodedata.category(ch) == "Mn":
            if skip_mn:
                continue
        else:
            skip_mn = ord(ch) < 0x0250
        out.append(ch)
    return unicodedata.normalize("NFC", "".join(out))


def _compile_fts_terms(query: str) -> list[str]:
    seen: set[str] = set()
    terms: list[str] = []
    for tok in _FTS_TOKEN_RE.findall(_norm_search_text(query)):
        if tok not in seen:
            seen.add(tok)
            terms.append(tok)
    return terms


def _mode_is_full(arguments: dict[str, Any]) -> bool:
    return str(arguments.get("response_mode") or "bare").strip().lower() == "full"


@dataclass(frozen=True)
class _TrialEstimate:
    """One check-in's advisory EISV estimate, as stored and returned."""

    E: float
    I: float  # noqa: E741
    S: float
    V: float
    phi: float
    control_feedback: float
    risk_score: float
    advisory_verdict: str


@dataclass(frozen=True)
class _TrialToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[["TrialStore", "TrialSessionState", dict[str, Any]], Awaitable[Sequence[TextContent]]]
    writes_session: bool = False


_TRIAL_SPECS: list[_TrialToolSpec] = []


def _register_trial_tool(
    *,
    name: str,
    description: str,
    input_schema: dict[str, Any],
    writes_session: bool = False,
):
    def decorator(func):
        _TRIAL_SPECS.append(
            _TrialToolSpec(
                name=name,
                description=description,
                input_schema=input_schema,
                handler=func,
                writes_session=writes_session,
            )
        )
        return func

    return decorator


class TrialSessionState:
    """Connection-local identity binding for one stdio MCP session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.agent_uuid: str | None = None
        self.client_session_id: str | None = None
        self.was_implicit: bool = False

    def snapshot(self) -> tuple[str | None, str | None, bool]:
        with self._lock:
            return self.agent_uuid, self.client_session_id, self.was_implicit

    def bind(self, agent_uuid: str, client_session_id: str, *, implicit: bool) -> None:
        with self._lock:
            self.agent_uuid = agent_uuid
            self.client_session_id = client_session_id
            self.was_implicit = implicit


# The estimate columns are null on a check-in recorded without an assessor.
_TRIAL_STATES_DDL = """
    CREATE TABLE IF NOT EXISTS {table} (
        checkpoint_id TEXT PRIMARY KEY,
        agent_uuid TEXT NOT NULL REFERENCES trial_identities(agent_uuid),
        seq INTEGER NOT NULL,
        E REAL,
        I REAL,
        S REAL,
        V REAL,
        coherence REAL,
        phi REAL,
        risk_score REAL,
        advisory_verdict TEXT,
        complexity REAL NOT NULL,
        task_type TEXT NOT NULL DEFAULT 'mixed',
        response_text TEXT,
        core_version TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (agent_uuid, seq)
    )
    """
_TRIAL_STATES_COLUMNS = (
    "checkpoint_id, agent_uuid, seq, E, I, S, V, coherence, phi, risk_score, "
    "advisory_verdict, complexity, task_type, response_text, core_version, created_at"
)

_CORE_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS trial_identities (
        agent_uuid TEXT PRIMARY KEY,
        parent_agent_id TEXT,
        spawn_reason TEXT,
        client_hint TEXT,
        implicit INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trial_sessions (
        client_session_id TEXT PRIMARY KEY,
        agent_uuid TEXT NOT NULL REFERENCES trial_identities(agent_uuid),
        implicit INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        last_active TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trial_discoveries (
        id TEXT PRIMARY KEY,
        agent_uuid TEXT NOT NULL,
        type TEXT NOT NULL,
        summary TEXT NOT NULL,
        details TEXT NOT NULL DEFAULT '',
        tags_json TEXT NOT NULL DEFAULT '[]',
        tags_text TEXT NOT NULL DEFAULT '',
        severity TEXT NOT NULL DEFAULT 'low',
        status TEXT NOT NULL DEFAULT 'open',
        closure_class TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        resolved_at TEXT,
        unresolved_supersedes_json TEXT NOT NULL DEFAULT '[]',
        extra_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_trial_disc_status_created
        ON trial_discoveries(status, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS trial_supersedes (
        target_id TEXT NOT NULL REFERENCES trial_discoveries(id),
        replacement_id TEXT NOT NULL REFERENCES trial_discoveries(id),
        created_at TEXT NOT NULL,
        PRIMARY KEY (target_id, replacement_id)
    )
    """,
    _TRIAL_STATES_DDL.format(table="trial_states"),
    """
    CREATE TABLE IF NOT EXISTS trial_predictions (
        prediction_id TEXT PRIMARY KEY,
        checkpoint_id TEXT NOT NULL REFERENCES trial_states(checkpoint_id),
        agent_uuid TEXT NOT NULL REFERENCES trial_identities(agent_uuid),
        confidence REAL NOT NULL,
        created_at TEXT NOT NULL,
        consumed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trial_outcomes (
        outcome_id TEXT PRIMARY KEY,
        agent_uuid TEXT NOT NULL REFERENCES trial_identities(agent_uuid),
        paired_checkpoint_id TEXT REFERENCES trial_states(checkpoint_id),
        prediction_id TEXT REFERENCES trial_predictions(prediction_id),
        outcome_type TEXT NOT NULL,
        outcome_score REAL,
        is_bad INTEGER NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
)

_FTS_SCHEMA_STATEMENTS = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS trial_discoveries_fts USING fts5(
        summary,
        details,
        tags_text,
        content='trial_discoveries',
        content_rowid='rowid'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trial_disc_ai AFTER INSERT ON trial_discoveries BEGIN
        INSERT INTO trial_discoveries_fts(rowid, summary, details, tags_text)
        VALUES (new.rowid, new.summary, new.details, new.tags_text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trial_disc_ad AFTER DELETE ON trial_discoveries BEGIN
        INSERT INTO trial_discoveries_fts(trial_discoveries_fts, rowid, summary, details, tags_text)
        VALUES ('delete', old.rowid, old.summary, old.details, old.tags_text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trial_disc_au AFTER UPDATE ON trial_discoveries BEGIN
        INSERT INTO trial_discoveries_fts(trial_discoveries_fts, rowid, summary, details, tags_text)
        VALUES ('delete', old.rowid, old.summary, old.details, old.tags_text);
        INSERT INTO trial_discoveries_fts(rowid, summary, details, tags_text)
        VALUES (new.rowid, new.summary, new.details, new.tags_text);
    END
    """,
)


class TrialStore:
    """Thread-safe, lock-serialized single-file (or :memory:) SQLite store."""

    def __init__(self, db_path: str | Path | None = None, *, assessor: str | None = None) -> None:
        self.assessor = trial_assessor() if assessor is None else assessor
        if self.assessor not in (ASSESSOR_EISV, ASSESSOR_NONE):
            raise ValueError(f"assessor must be 'eisv' or 'none'; got {assessor!r}")
        raw = default_db_path() if db_path is None else db_path
        self.is_memory = str(raw) == ":memory:"
        self.db_path = Path(":memory:") if self.is_memory else Path(raw).expanduser()
        self._lock = threading.Lock()
        self.wal_enabled = False
        self.fts5_enabled = False
        self._conn = self._open_and_init()

    def _ensure_private_paths(self) -> None:
        if self.db_path.is_symlink():
            raise RuntimeError(f"Refusing symlinked trial database path: {self.db_path}")
        parent = self.db_path.parent
        if parent.is_symlink():
            raise RuntimeError(f"Refusing symlinked trial directory: {parent}")
        existed = parent.exists()
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not existed:
            os.chmod(parent, 0o700)
        if self.db_path.exists():
            info = self.db_path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError(f"Trial database path is not a regular file: {self.db_path}")

    def _chmod_sidecars(self) -> None:
        if self.is_memory:
            return
        for candidate in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            try:
                if candidate.exists() and not candidate.is_symlink():
                    os.chmod(candidate, 0o600)
            except OSError:
                pass

    def _open_and_init(self) -> sqlite3.Connection:
        with self._lock:
            if not self.is_memory:
                self._ensure_private_paths()
            old_umask = os.umask(0o077) if not self.is_memory else None
            try:
                conn = sqlite3.connect(
                    ":memory:" if self.is_memory else str(self.db_path),
                    isolation_level=None,
                    check_same_thread=False,
                )
            finally:
                if old_umask is not None:
                    os.umask(old_umask)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            # Off for the upgrade below: rebuilding trial_states drops a table
            # others reference, and this pragma is ignored inside a transaction.
            conn.execute("PRAGMA foreign_keys=OFF")

            user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if user_ver > SCHEMA_VERSION:
                conn.close()
                raise RuntimeError(
                    f"Unsupported trial database schema version {user_ver} (max supported {SCHEMA_VERSION})"
                )

            if not self.is_memory:
                try:
                    mode_row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                    self.wal_enabled = bool(mode_row and str(mode_row[0]).lower() == "wal")
                except sqlite3.Error:
                    self.wal_enabled = False
                conn.execute("PRAGMA synchronous=NORMAL")

            conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in _CORE_SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                disc_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(trial_discoveries)").fetchall()}
                if "extra_json" not in disc_cols:
                    conn.execute("ALTER TABLE trial_discoveries ADD COLUMN extra_json TEXT NOT NULL DEFAULT '{}'")
                state_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(trial_states)").fetchall()}
                if "task_type" not in state_cols:
                    conn.execute("ALTER TABLE trial_states ADD COLUMN task_type TEXT NOT NULL DEFAULT 'mixed'")
                if "response_text" not in state_cols:
                    conn.execute("ALTER TABLE trial_states ADD COLUMN response_text TEXT")
                self._allow_unassessed_states(conn)
                fts_existed = (
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trial_discoveries_fts'"
                    ).fetchone()
                    is not None
                )
                try:
                    for stmt in _FTS_SCHEMA_STATEMENTS:
                        conn.execute(stmt)
                    if not fts_existed:
                        conn.execute("INSERT INTO trial_discoveries_fts(trial_discoveries_fts) VALUES ('rebuild')")
                    self.fts5_enabled = True
                except sqlite3.OperationalError:
                    self.fts5_enabled = False

                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                conn.close()
                raise
            conn.execute("PRAGMA foreign_keys=ON")

            self._chmod_sidecars()
            return conn

    @staticmethod
    def _allow_unassessed_states(conn: sqlite3.Connection) -> None:
        """Drop NOT NULL from the estimate columns of a pre-v3 trial_states.

        SQLite cannot alter a column constraint, so the table is copied and
        swapped. Runs inside the caller's transaction with foreign keys off.
        """
        not_null = {
            str(r["name"]) for r in conn.execute("PRAGMA table_info(trial_states)").fetchall() if r["notnull"]
        }
        if "E" not in not_null:
            return
        conn.execute(_TRIAL_STATES_DDL.format(table="trial_states_v3"))
        conn.execute(
            f"INSERT INTO trial_states_v3 ({_TRIAL_STATES_COLUMNS}) "
            f"SELECT {_TRIAL_STATES_COLUMNS} FROM trial_states"
        )
        conn.execute("DROP TABLE trial_states")
        conn.execute("ALTER TABLE trial_states_v3 RENAME TO trial_states")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RuntimeError("trial database upgrade would break a reference between records; nothing was changed")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _begin_immediate(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def _rollback_quietly(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _mint_session_in_tx(
        self,
        *,
        parent_agent_id: str | None = None,
        spawn_reason: str | None = None,
        client_hint: str | None = None,
        implicit: bool = False,
    ) -> tuple[str, str, str]:
        now_iso = _utc_now().isoformat()
        agent_uuid = str(uuid.uuid4())
        csid = f"trial-{secrets.token_urlsafe(18)}"
        self._conn.execute(
            """
            INSERT INTO trial_identities (agent_uuid, parent_agent_id, spawn_reason, client_hint, implicit, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (agent_uuid, parent_agent_id, spawn_reason, client_hint, 1 if implicit else 0, now_iso),
        )
        self._conn.execute(
            """
            INSERT INTO trial_sessions (client_session_id, agent_uuid, implicit, created_at, last_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (csid, agent_uuid, 1 if implicit else 0, now_iso, now_iso),
        )
        return agent_uuid, csid, now_iso

    def _resolve_writer_in_tx(
        self,
        session_state: TrialSessionState,
        explicit_csid: Any,
    ) -> tuple[str | None, str | None, bool, str | None]:
        """Resolve writer inside an active BEGIN IMMEDIATE transaction.

        Returns ``(agent_uuid, client_session_id, first_implicit_mint, error_message)``.
        """
        if explicit_csid is not None:
            csid = str(explicit_csid).strip()
            row = self._conn.execute(
                "SELECT agent_uuid FROM trial_sessions WHERE client_session_id = ?",
                (csid,),
            ).fetchone()
            if row is None:
                return None, None, False, f"Unknown client_session_id '{csid}'. Call start_session first."
            now_iso = _utc_now().isoformat()
            self._conn.execute(
                "UPDATE trial_sessions SET last_active = ? WHERE client_session_id = ?",
                (now_iso, csid),
            )
            return str(row["agent_uuid"]), csid, False, None

        bound_uuid, bound_csid, _ = session_state.snapshot()
        if bound_uuid and bound_csid:
            row = self._conn.execute(
                "SELECT agent_uuid FROM trial_sessions WHERE client_session_id = ?",
                (bound_csid,),
            ).fetchone()
            if row is not None:
                now_iso = _utc_now().isoformat()
                self._conn.execute(
                    "UPDATE trial_sessions SET last_active = ? WHERE client_session_id = ?",
                    (now_iso, bound_csid),
                )
                return str(row["agent_uuid"]), bound_csid, False, None

        agent_uuid, csid, _ = self._mint_session_in_tx(implicit=True)
        return agent_uuid, csid, True, None

    def start_session(self, session_state: TrialSessionState, arguments: dict[str, Any]) -> dict[str, Any]:
        full = _mode_is_full(arguments)
        explicit_csid = arguments.get("client_session_id")
        force_new = bool(arguments.get("force_new", False))
        parent_agent_id = arguments.get("parent_agent_id")
        if parent_agent_id is not None:
            parent_agent_id = str(parent_agent_id).strip() or None
        spawn_reason = arguments.get("spawn_reason")
        if spawn_reason is not None:
            spawn_reason = str(spawn_reason).strip() or None
        elif parent_agent_id is not None:
            spawn_reason = "explicit"
        client_hint = arguments.get("client_hint")
        if client_hint is not None:
            client_hint = str(client_hint).strip()[:120] or None

        with self._lock:
            self._begin_immediate()
            try:
                now_iso = _utc_now().isoformat()
                if explicit_csid is not None:
                    csid = str(explicit_csid).strip()
                    row = self._conn.execute(
                        """
                        SELECT s.agent_uuid, s.created_at, i.parent_agent_id
                        FROM trial_sessions s
                        JOIN trial_identities i ON i.agent_uuid = s.agent_uuid
                        WHERE s.client_session_id = ?
                        """,
                        (csid,),
                    ).fetchone()
                    if row is None:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"Unknown client_session_id '{csid}'."}
                    self._conn.execute(
                        "UPDATE trial_sessions SET implicit = 0, last_active = ? WHERE client_session_id = ?",
                        (now_iso, csid),
                    )
                    self._conn.execute("COMMIT")
                    session_state.bind(str(row["agent_uuid"]), csid, implicit=False)
                    out: dict[str, Any] = {
                        "success": True,
                        "agent_uuid": str(row["agent_uuid"]),
                        "client_session_id": csid,
                        "resumed": True,
                    }
                    if row["parent_agent_id"]:
                        out["parent_agent_id"] = row["parent_agent_id"]
                    if full:
                        out["created_at"] = row["created_at"]
                        out["mode"] = "trial_sqlite"
                    return out

                bound_uuid, bound_csid, was_implicit = session_state.snapshot()
                if not force_new and bound_uuid and bound_csid and parent_agent_id is None:
                    row = self._conn.execute(
                        "SELECT agent_uuid, created_at FROM trial_sessions WHERE client_session_id = ?",
                        (bound_csid,),
                    ).fetchone()
                    if row is not None:
                        self._conn.execute(
                            "UPDATE trial_sessions SET implicit = 0, last_active = ? WHERE client_session_id = ?",
                            (now_iso, bound_csid),
                        )
                        self._conn.execute(
                            "UPDATE trial_identities SET implicit = 0, client_hint = COALESCE(?, client_hint) WHERE agent_uuid = ?",
                            (client_hint, bound_uuid),
                        )
                        self._conn.execute("COMMIT")
                        session_state.bind(bound_uuid, bound_csid, implicit=False)
                        out = {
                            "success": True,
                            "agent_uuid": bound_uuid,
                            "client_session_id": bound_csid,
                            "adopted_implicit" if was_implicit else "reused": True,
                        }
                        if full:
                            out["created_at"] = row["created_at"]
                            out["mode"] = "trial_sqlite"
                        return out

                agent_uuid, csid, created_at = self._mint_session_in_tx(
                    parent_agent_id=parent_agent_id,
                    spawn_reason=spawn_reason,
                    client_hint=client_hint,
                    implicit=False,
                )
                self._conn.execute("COMMIT")
                session_state.bind(agent_uuid, csid, implicit=False)
            except Exception:
                self._rollback_quietly()
                raise

        out = {
            "success": True,
            "agent_uuid": agent_uuid,
            "client_session_id": csid,
        }
        if parent_agent_id:
            out["parent_agent_id"] = parent_agent_id
        if full:
            out["created_at"] = created_at
            out["mode"] = "trial_sqlite"
        return out

    def _next_discovery_id_in_tx(self, base_dt: datetime) -> str:
        candidate = base_dt
        for _ in range(1000):
            iso = candidate.isoformat()
            exists = self._conn.execute(
                "SELECT 1 FROM trial_discoveries WHERE id = ?",
                (iso,),
            ).fetchone()
            if exists is None:
                return iso
            candidate += timedelta(microseconds=1)
        raise RuntimeError("Unable to allocate unique discovery_id")

    def _supersession_creates_cycle(self, target_id: str, new_id: str) -> bool:
        if target_id == new_id:
            return True
        visited: set[str] = set()
        stack = [new_id]
        while stack:
            cur = stack.pop()
            if cur == target_id:
                return True
            if cur in visited:
                continue
            visited.add(cur)
            rows = self._conn.execute(
                "SELECT replacement_id FROM trial_supersedes WHERE target_id = ?",
                (cur,),
            ).fetchall()
            stack.extend(str(r["replacement_id"]) for r in rows)
        return False

    def store_finding(self, session_state: TrialSessionState, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_summary = arguments.get("summary")
        if not isinstance(raw_summary, str) or not raw_summary.strip():
            return {"success": False, "error": "summary is required"}
        summary = raw_summary.strip()
        if len(summary) > MAX_SUMMARY_LEN:
            return {"success": False, "error": f"summary exceeds {MAX_SUMMARY_LEN} characters"}

        raw_details = arguments.get("details", "")
        if raw_details is None:
            details = ""
        elif isinstance(raw_details, str):
            details = raw_details
        else:
            return {"success": False, "error": "details must be a string"}
        if len(details) > MAX_DETAILS_LEN:
            return {"success": False, "error": f"details exceeds {MAX_DETAILS_LEN} characters"}

        raw_type = str(arguments.get("discovery_type") or "note").strip().lower()
        discovery_type = _DISCOVERY_TYPE_ALIASES.get(raw_type, raw_type)
        if discovery_type not in VALID_DISCOVERY_TYPES:
            return {"success": False, "error": f"Invalid discovery_type '{raw_type}'"}

        severity = str(arguments.get("severity") or "low").strip().lower()
        if severity not in VALID_SEVERITIES:
            return {"success": False, "error": f"Invalid severity '{severity}'"}

        tags = normalize_tags(arguments.get("tags") or [])
        supersedes = arguments.get("supersedes")
        if supersedes is not None:
            supersedes = str(supersedes).strip()
            if not supersedes:
                return {"success": False, "error": "supersedes cannot be empty"}

        full = _mode_is_full(arguments)
        explicit_csid = arguments.get("client_session_id")
        now_dt = _utc_now()
        now_iso = now_dt.isoformat()

        with self._lock:
            self._begin_immediate()
            try:
                agent_uuid, csid, first_implicit, err = self._resolve_writer_in_tx(session_state, explicit_csid)
                if err or not agent_uuid or not csid:
                    self._conn.execute("ROLLBACK")
                    return {"success": False, "error": err or "Session resolution failed"}

                discovery_id = self._next_discovery_id_in_tx(now_dt)

                if supersedes is not None:
                    target_row = self._conn.execute(
                        "SELECT id, status FROM trial_discoveries WHERE id = ?",
                        (supersedes,),
                    ).fetchone()
                    if target_row is None:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"Supersedes target '{supersedes}' not found."}
                    existing_sup = [
                        str(r["replacement_id"])
                        for r in self._conn.execute(
                            "SELECT replacement_id FROM trial_supersedes WHERE target_id = ?",
                            (supersedes,),
                        ).fetchall()
                    ]
                    if existing_sup or str(target_row["status"]) == "superseded":
                        self._conn.execute("ROLLBACK")
                        return {
                            "success": False,
                            "error": f"Target '{supersedes}' is already superseded.",
                            "superseded_by": existing_sup,
                        }
                    if self._supersession_creates_cycle(supersedes, discovery_id):
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"Supersession cycle rejected for '{supersedes}'."}

                tags_json = json.dumps(tags, ensure_ascii=False)
                tags_text = " ".join(tags)
                self._conn.execute(
                    """
                    INSERT INTO trial_discoveries
                        (id, agent_uuid, type, summary, details, tags_json, tags_text, severity, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                    """,
                    (discovery_id, agent_uuid, discovery_type, summary, details, tags_json, tags_text, severity, now_iso, now_iso),
                )

                if supersedes is not None:
                    existing = [
                        str(r["replacement_id"])
                        for r in self._conn.execute(
                            "SELECT replacement_id FROM trial_supersedes WHERE target_id = ? ORDER BY created_at ASC, replacement_id ASC",
                            (supersedes,),
                        ).fetchall()
                    ]
                    if existing:
                        self._conn.execute("ROLLBACK")
                        return {
                            "success": False,
                            "error": f"Target '{supersedes}' is already superseded.",
                            "superseded_by": existing,
                        }
                    cur = self._conn.execute(
                        "UPDATE trial_discoveries SET status = 'superseded', updated_at = ? WHERE id = ? AND status != 'superseded'",
                        (now_iso, supersedes),
                    )
                    if cur.rowcount == 0:
                        self._conn.execute("ROLLBACK")
                        return {
                            "success": False,
                            "error": f"Target '{supersedes}' is already superseded.",
                            "superseded_by": existing,
                        }
                    self._conn.execute(
                        "INSERT INTO trial_supersedes (target_id, replacement_id, created_at) VALUES (?, ?, ?)",
                        (supersedes, discovery_id, now_iso),
                    )

                self._conn.execute("COMMIT")
                if first_implicit:
                    session_state.bind(agent_uuid, csid, implicit=True)
            except Exception:
                self._rollback_quietly()
                raise

        out: dict[str, Any] = {
            "success": True,
            "discovery_id": discovery_id,
            "agent_uuid": agent_uuid,
        }
        if first_implicit:
            out["implicit_session"] = True
            out["client_session_id"] = csid
        if supersedes is not None:
            out["superseded"] = supersedes
        if full:
            out.update(type=discovery_type, severity=severity, tags=tags, created_at=now_iso)
        return out

    def update_finding(self, session_state: TrialSessionState, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_id = arguments.get("discovery_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return {"success": False, "error": "discovery_id is required"}
        discovery_id = raw_id.strip()

        new_status = arguments.get("status")
        if new_status is not None:
            new_status = str(new_status).strip().lower()
            if new_status == "superseded":
                return {
                    "success": False,
                    "error": "Use store_finding(supersedes=...) to supersede a finding with its replacement.",
                }
            if new_status not in UPDATABLE_STATUSES:
                return {"success": False, "error": f"Invalid status '{new_status}'"}

        raw_note = arguments.get("resolution_notes")
        note: str | None = None
        if raw_note is not None:
            if not isinstance(raw_note, str):
                return {"success": False, "error": "resolution_notes must be a string"}
            note = raw_note.strip()
            if len(note) > MAX_NOTE_LEN:
                return {"success": False, "error": f"resolution_notes exceeds {MAX_NOTE_LEN} characters"}
            if not note:
                note = None

        raw_cc = arguments.get("closure_class")
        closure_class: str | None = None
        if raw_cc is not None:
            closure_class = str(raw_cc).strip().lower()
            if closure_class not in CLOSURE_CLASSES:
                return {"success": False, "error": f"Invalid closure_class '{closure_class}'"}

        if new_status is None and note is None and closure_class is None:
            return {"success": False, "error": "Provide status, resolution_notes, or closure_class"}

        full = _mode_is_full(arguments)
        explicit_csid = arguments.get("client_session_id")
        now_iso = _utc_now().isoformat()

        with self._lock:
            self._begin_immediate()
            try:
                agent_uuid, csid, first_implicit, err = self._resolve_writer_in_tx(session_state, explicit_csid)
                if err or not agent_uuid or not csid:
                    self._conn.execute("ROLLBACK")
                    return {"success": False, "error": err or "Session resolution failed"}

                row = self._conn.execute(
                    "SELECT id, status, details, closure_class, resolved_at FROM trial_discoveries WHERE id = ?",
                    (discovery_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return {"success": False, "error": f"Discovery '{discovery_id}' not found."}

                current_status = str(row["status"])
                if current_status == "superseded" and new_status is not None and new_status != "superseded":
                    self._conn.execute("ROLLBACK")
                    return {
                        "success": False,
                        "error": f"Superseded discovery '{discovery_id}' cannot transition to '{new_status}'.",
                    }

                effective_status = new_status if new_status is not None else current_status
                effective_cc = closure_class if closure_class is not None else row["closure_class"]
                effective_resolved_at = row["resolved_at"]

                if closure_class is not None and effective_status not in CLOSURE_CLASS_ADMITTING_STATUSES:
                    self._conn.execute("ROLLBACK")
                    return {
                        "success": False,
                        "error": f"closure_class cannot be set while status is '{effective_status}'",
                    }

                if new_status == "open":
                    effective_cc = None
                    effective_resolved_at = None
                elif new_status in _CLOSING_STATUSES and effective_resolved_at is None:
                    effective_resolved_at = now_iso

                updated_details = str(row["details"] or "")
                if note is not None:
                    block = f"Resolution notes ({now_iso}):\n{note}"
                    updated_details = f"{updated_details}\n\n{block}" if updated_details else block
                    if len(updated_details) > MAX_DETAILS_LEN:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"details exceeds {MAX_DETAILS_LEN} characters after note"}

                self._conn.execute(
                    """
                    UPDATE trial_discoveries
                    SET status = ?, details = ?, closure_class = ?, updated_at = ?, resolved_at = ?
                    WHERE id = ?
                    """,
                    (effective_status, updated_details, effective_cc, now_iso, effective_resolved_at, discovery_id),
                )
                self._conn.execute("COMMIT")
                if first_implicit:
                    session_state.bind(agent_uuid, csid, implicit=True)
            except Exception:
                self._rollback_quietly()
                raise

        out: dict[str, Any] = {
            "success": True,
            "discovery_id": discovery_id,
            "status": effective_status,
            "agent_uuid": agent_uuid,
        }
        if first_implicit:
            out["implicit_session"] = True
            out["client_session_id"] = csid
        if effective_cc is not None:
            out["closure_class"] = effective_cc
        if full:
            out["updated_at"] = now_iso
            if effective_resolved_at is not None:
                out["resolved_at"] = effective_resolved_at
            if note is not None:
                out["note_appended"] = True
        return out

    def _resolve_supersession_in_lock(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ids:
            return {}
        from collections import deque

        rows = self._conn.execute(
            """
            SELECT s.target_id, s.replacement_id, s.created_at AS edge_created_at,
                   d.id AS node_exists, d.status AS status, d.closure_class AS closure_class,
                   d.created_at AS node_created_at
            FROM trial_supersedes s
            LEFT JOIN trial_discoveries d ON d.id = s.replacement_id
            ORDER BY s.created_at ASC, s.replacement_id ASC
            """
        ).fetchall()
        if not rows:
            return {}

        out_adj: dict[str, set[str]] = {}
        rev_adj: dict[str, set[str]] = {}
        vertices: set[str] = set()
        node_info: dict[str, dict[str, Any]] = {}
        max_in_edge_ts: dict[str, str] = {}
        for r in rows:
            u = str(r["target_id"])
            v = str(r["replacement_id"])
            vertices.add(u)
            vertices.add(v)
            out_adj.setdefault(u, set()).add(v)
            rev_adj.setdefault(v, set()).add(u)
            e_ts = str(r["edge_created_at"] or "")
            if e_ts >= max_in_edge_ts.get(v, ""):
                max_in_edge_ts[v] = e_ts
            if v not in node_info:
                node_info[v] = {
                    "node_exists": r["node_exists"],
                    "status": str(r["status"] or "open"),
                    "closure_class": str(r["closure_class"] or ""),
                    "node_ts": str(r["node_created_at"] or ""),
                }

        rem_out: dict[str, int] = {x: len(out_adj.get(x, ())) for x in vertices}
        peel_q: deque[str] = deque(x for x, deg in rem_out.items() if deg == 0)
        acyclic: set[str] = set()
        while peel_q:
            sink = peel_q.popleft()
            acyclic.add(sink)
            for pred in rev_adj.get(sink, ()):
                rem_out[pred] -= 1
                if rem_out[pred] == 0:
                    peel_q.append(pred)

        invalid_classes = {"obsolete", "duplicate", "not_reproducible"}
        out: dict[str, dict[str, Any]] = {}
        for root in ids:
            direct_neighbors = out_adj.get(root)
            if not direct_neighbors:
                continue
            active_scores: dict[str, tuple[str, str, str]] = {}
            contested_scores: dict[str, tuple[str, str, str]] = {}
            truncated = root not in acyclic
            visited: set[str] = set()
            bfs: deque[str] = deque(direct_neighbors)
            while bfs:
                curr = bfs.popleft()
                if curr in visited:
                    continue
                visited.add(curr)
                if curr == root or curr not in acyclic:
                    truncated = True
                further = out_adj.get(curr)
                if further:
                    for nxt in further:
                        if nxt not in visited:
                            bfs.append(nxt)
                    continue
                meta = node_info.get(curr)
                if not meta or meta["node_exists"] is None or curr == root:
                    continue
                st = meta["status"]
                cc = meta["closure_class"]
                edge_ts = max_in_edge_ts.get(curr, "")
                score = (meta["node_ts"] or edge_ts, edge_ts, curr)
                if st == "disputed":
                    contested_scores[curr] = score
                elif st in ("superseded", "wont_fix") or cc in invalid_classes:
                    continue
                else:
                    active_scores[curr] = score
            active = [
                cid
                for cid, _sc in sorted(active_scores.items(), key=lambda kv: kv[1], reverse=True)
            ]
            contested = [
                cid
                for cid, _sc in sorted(contested_scores.items(), key=lambda kv: kv[1], reverse=True)
                if cid not in active_scores
            ]
            out[root] = {
                "active": active,
                "contested": contested,
                "had_edges": True,
                "truncated": truncated,
            }
        return out

    def _superseded_by_map_in_lock(self, ids: list[str]) -> dict[str, list[str]]:
        """Direct 1-hop supersession edges for lossless bundle export/import."""
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            f"SELECT target_id, replacement_id FROM trial_supersedes WHERE target_id IN ({placeholders}) ORDER BY created_at ASC, replacement_id ASC",
            ids,
        ).fetchall()
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(str(row["target_id"]), []).append(str(row["replacement_id"]))
        return out

    def search_shared_memory(self, arguments: dict[str, Any]) -> dict[str, Any]:
        full = _mode_is_full(arguments)
        raw_did = arguments.get("discovery_id")
        if raw_did is not None:
            discovery_id = str(raw_did).strip()
            if not discovery_id:
                return {"success": False, "error": "discovery_id cannot be empty"}
            with self._lock:
                row = self._conn.execute(
                    "SELECT * FROM trial_discoveries WHERE id = ?",
                    (discovery_id,),
                ).fetchone()
                if row is None:
                    return {"success": False, "error": f"Discovery '{discovery_id}' not found."}
                sup_resolved = self._resolve_supersession_in_lock([discovery_id])

            sup_info = sup_resolved.get(discovery_id) or {}
            sup_list = list(
                dict.fromkeys(
                    list(sup_info.get("active") or [])
                    + json.loads(row["unresolved_supersedes_json"])
                )
            )
            rec: dict[str, Any] = {
                "discovery_id": str(row["id"]),
                "agent_uuid": str(row["agent_uuid"]),
                "type": str(row["type"]),
                "summary": str(row["summary"]),
                "details": str(row["details"]),
                "status": str(row["status"]),
                "severity": str(row["severity"]),
                "tags": json.loads(row["tags_json"]),
                "created_at": str(row["created_at"]),
            }
            if row["updated_at"] != row["created_at"]:
                rec["updated_at"] = str(row["updated_at"])
            if row["resolved_at"]:
                rec["resolved_at"] = str(row["resolved_at"])
            if row["closure_class"]:
                rec["closure_class"] = str(row["closure_class"])
            elif row["status"] in _CLOSING_STATUSES or (
                row["status"] in ("archived", "cold") and row["resolved_at"]
            ):
                rec["closure_standard"] = "undeclared"
            contested_list = list(sup_info.get("contested") or [])
            if contested_list:
                rec["contested_replacements"] = contested_list
            if sup_list:
                rec["superseded_by"] = sup_list
                rec["replacement_state"] = (
                    "multiple" if (len(sup_list) > 1 or bool(contested_list)) else "single"
                )
            elif row["status"] == "superseded":
                if contested_list:
                    rec["replacement_state"] = "contested"
                elif sup_info.get("had_edges"):
                    rec["replacement_state"] = "no_active_successor"
                else:
                    rec["replacement_state"] = "unlinked"
            if sup_info.get("truncated"):
                rec["annotations_incomplete"] = True
            for k, v in json.loads(row["extra_json"] or "{}").items():
                if k != "timestamp" and k not in rec:
                    rec[k] = v
            return {"success": True, "discovery": rec}

        raw_limit = arguments.get("limit")
        try:
            limit = 10 if raw_limit is None else int(raw_limit)
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(limit, 50))

        status_filter = arguments.get("status")
        if status_filter is not None:
            status_filter = str(status_filter).strip().lower() or None
            if status_filter and status_filter not in VALID_DISCOVERY_STATUSES:
                return {"success": False, "error": f"Invalid status '{status_filter}'"}

        type_filter = arguments.get("discovery_type")
        if type_filter is not None:
            raw_t = str(type_filter).strip().lower()
            type_filter = _DISCOVERY_TYPE_ALIASES.get(raw_t, raw_t)
            if type_filter and type_filter not in VALID_DISCOVERY_TYPES:
                return {"success": False, "error": f"Invalid discovery_type '{type_filter}'"}

        tag_filters = normalize_tags(arguments.get("tags") or [])
        include_archived = bool(arguments.get("include_archived", False))
        query = str(arguments.get("query") or "").strip()
        explicit_op = arguments.get("operator")
        operator = str(explicit_op).strip().upper() if explicit_op is not None else None
        if operator not in (None, "AND", "OR"):
            return {"success": False, "error": "operator must be 'AND' or 'OR'"}

        def _row_matches_filters(r: sqlite3.Row) -> bool:
            st = str(r["status"])
            if status_filter is not None:
                if st != status_filter:
                    return False
            elif not include_archived and st in ("archived", "cold"):
                return False
            if type_filter is not None and str(r["type"]) != type_filter:
                return False
            if tag_filters:
                row_tags = set(json.loads(r["tags_json"]))
                if not any(t in row_tags for t in tag_filters):
                    return False
            return True

        with self._lock:
            scored_rows: list[tuple[float, sqlite3.Row]] = []
            if not query:
                rows = self._conn.execute(
                    "SELECT * FROM trial_discoveries ORDER BY created_at DESC, id DESC"
                ).fetchall()
                for row in rows:
                    if _row_matches_filters(row):
                        scored_rows.append((0.0, row))
                        if len(scored_rows) >= limit:
                            break
            else:
                terms = _compile_fts_terms(query)

                def _substring_scan(rows_to_scan: Sequence[sqlite3.Row]) -> list[tuple[float, sqlite3.Row]]:
                    op_order = [operator] if operator is not None else (["AND", "OR"] if len(terms) > 1 else ["AND"])
                    candidates: list[tuple[int, str, str, sqlite3.Row]] = []
                    for join_op in op_order:
                        candidates = []
                        for row in rows_to_scan:
                            if not _row_matches_filters(row):
                                continue
                            hay = _norm_search_text(f"{row['summary']} {row['details']} {row['tags_text']}")
                            counts = [hay.count(t) for t in terms]
                            hit = all(c > 0 for c in counts) if join_op == "AND" else any(c > 0 for c in counts)
                            if hit:
                                candidates.append((sum(counts), str(row["created_at"]), str(row["id"]), row))
                        if candidates:
                            break
                    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
                    return [(float(c[0]), c[3]) for c in candidates[:limit]]

                raw_tokens = _FTS_TOKEN_RE.findall(unicodedata.normalize("NFKC", query))
                needs_casefold_scan = any(tok.lower() != tok.casefold() for tok in raw_tokens)
                if not needs_casefold_scan and any("ss" in tok.casefold() for tok in raw_tokens):
                    needs_casefold_scan = (
                        self._conn.execute(
                            "SELECT 1 FROM trial_discoveries WHERE instr(summary || details || tags_text, 'ß') > 0 OR instr(summary || details || tags_text, 'ẞ') > 0 LIMIT 1"
                        ).fetchone()
                        is not None
                    )
                if not terms:
                    scored_rows = []
                elif self.fts5_enabled and not needs_casefold_scan:
                    op_order = [operator] if operator is not None else (["AND", "OR"] if len(terms) > 1 else ["AND"])
                    for join_op in op_order:
                        match_expr = f" {join_op} ".join(f'"{t}"' for t in terms)
                        rows = self._conn.execute(
                            """
                            SELECT d.*, bm25(trial_discoveries_fts) AS rank_score
                            FROM trial_discoveries_fts f
                            JOIN trial_discoveries d ON d.rowid = f.rowid
                            WHERE trial_discoveries_fts MATCH ?
                            ORDER BY rank_score ASC, d.created_at DESC, d.id DESC
                            """,
                            (match_expr,),
                        ).fetchall()
                        matched = [(-float(r["rank_score"]), r) for r in rows if _row_matches_filters(r)]
                        if matched:
                            scored_rows = matched[:limit]
                            break
                if terms and not scored_rows:
                    all_rows = self._conn.execute(
                        "SELECT * FROM trial_discoveries ORDER BY created_at DESC, id DESC"
                    ).fetchall()
                    scored_rows = _substring_scan(all_rows)

            ids = [str(r["id"]) for _, r in scored_rows]
            sup_resolved = self._resolve_supersession_in_lock(ids)

        results: list[dict[str, Any]] = []
        for _, row in scored_rows:
            did = str(row["id"])
            item: dict[str, Any] = {
                "discovery_id": did,
                "summary": str(row["summary"]),
                "type": str(row["type"]),
                "status": str(row["status"]),
                "severity": str(row["severity"]),
                "tags": json.loads(row["tags_json"]),
            }
            sup_info = sup_resolved.get(did) or {}
            sup_list = list(
                dict.fromkeys(
                    list(sup_info.get("active") or [])
                    + json.loads(row["unresolved_supersedes_json"])
                )
            )
            contested_list = list(sup_info.get("contested") or [])
            if contested_list:
                item["contested_replacements"] = contested_list
            if sup_list:
                item["superseded_by"] = sup_list
                item["replacement_state"] = (
                    "multiple" if (len(sup_list) > 1 or bool(contested_list)) else "single"
                )
            elif row["status"] == "superseded":
                if contested_list:
                    item["replacement_state"] = "contested"
                elif sup_info.get("had_edges"):
                    item["replacement_state"] = "no_active_successor"
                else:
                    item["replacement_state"] = "unlinked"
            if sup_info.get("truncated"):
                item["annotations_incomplete"] = True
            if row["closure_class"]:
                item["closure_class"] = str(row["closure_class"])
            elif row["status"] in _CLOSING_STATUSES or (
                row["status"] in ("archived", "cold") and row["resolved_at"]
            ):
                item["closure_standard"] = "undeclared"
            if full:
                item["agent_uuid"] = str(row["agent_uuid"])
                item["created_at"] = str(row["created_at"])
                details_str = str(row["details"] or "")
                if details_str:
                    item["details_preview"] = (
                        details_str[:240] + "..." if len(details_str) > 240 else details_str
                    )
            results.append(item)
        return {"success": True, "count": len(results), "results": results}

    def sync_state(self, session_state: TrialSessionState, arguments: dict[str, Any]) -> dict[str, Any]:
        complexity, err = _validate_unit_interval(arguments.get("complexity", 0.5), "complexity")
        if err or complexity is None:
            return {"success": False, "error": err}

        confidence, err = _validate_unit_interval(arguments.get("confidence"), "confidence", allow_none=True)
        if err:
            return {"success": False, "error": err}

        raw_rt = arguments.get("response_text")
        response_text: str | None = None
        if raw_rt is not None:
            if not isinstance(raw_rt, str):
                return {"success": False, "error": "response_text must be a string"}
            if len(raw_rt) > MAX_DETAILS_LEN:
                return {"success": False, "error": f"response_text exceeds {MAX_DETAILS_LEN} characters"}
            stripped_rt = raw_rt.strip()
            response_text = stripped_rt if stripped_rt else None

        raw_tt = arguments.get("task_type")
        if raw_tt is None:
            task_type = "mixed"
        elif isinstance(raw_tt, str):
            stripped_tt = raw_tt.strip()
            if len(stripped_tt) > 120:
                return {"success": False, "error": "task_type exceeds 120 characters"}
            task_type = stripped_tt or "mixed"
        else:
            return {"success": False, "error": "task_type must be a string"}

        full = _mode_is_full(arguments)
        explicit_csid = arguments.get("client_session_id")
        now_dt = _utc_now()
        now_iso = now_dt.isoformat()

        with self._lock:
            self._begin_immediate()
            try:
                agent_uuid, csid, first_implicit, err = self._resolve_writer_in_tx(session_state, explicit_csid)
                if err or not agent_uuid or not csid:
                    self._conn.execute("ROLLBACK")
                    return {"success": False, "error": err or "Session resolution failed"}

                last_seq = self._conn.execute(
                    "SELECT MAX(seq) FROM trial_states WHERE agent_uuid = ?", (agent_uuid,)
                ).fetchone()[0]
                seq = int(last_seq or 0) + 1
                estimate: _TrialEstimate | None = None
                if self.assessor == ASSESSOR_EISV:
                    estimate = self._estimate_in_tx(agent_uuid, complexity, now_dt)
                    if estimate is None:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": "Non-finite EISV state computed"}
                checkpoint_id = str(uuid.uuid4())

                self._conn.execute(
                    f"INSERT INTO trial_states ({_TRIAL_STATES_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        checkpoint_id,
                        agent_uuid,
                        seq,
                        estimate.E if estimate else None,
                        estimate.I if estimate else None,
                        estimate.S if estimate else None,
                        estimate.V if estimate else None,
                        estimate.control_feedback if estimate else None,
                        estimate.phi if estimate else None,
                        estimate.risk_score if estimate else None,
                        estimate.advisory_verdict if estimate else None,
                        complexity,
                        task_type,
                        response_text,
                        gc.__version__ if estimate else None,
                        now_iso,
                    ),
                )

                prediction_id: str | None = None
                if confidence is not None:
                    prediction_id = str(uuid.uuid4())
                    self._conn.execute(
                        """
                        INSERT INTO trial_predictions
                            (prediction_id, checkpoint_id, agent_uuid, confidence, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (prediction_id, checkpoint_id, agent_uuid, confidence, now_iso),
                    )

                self._conn.execute("COMMIT")
                if first_implicit:
                    session_state.bind(agent_uuid, csid, implicit=True)
            except Exception:
                self._rollback_quietly()
                raise

        out: dict[str, Any] = {"success": True}
        if estimate is None:
            out["assessor"] = ASSESSOR_NONE
        else:
            out["posture"] = "observe"
            out["action"] = "proceed"
            out["advisory_verdict"] = estimate.advisory_verdict
            out["risk_score"] = estimate.risk_score
        out["checkpoint_id"] = checkpoint_id
        out["seq"] = seq
        out["agent_uuid"] = agent_uuid
        if first_implicit:
            out["implicit_session"] = True
            out["client_session_id"] = csid
        if prediction_id is not None:
            out["prediction_id"] = prediction_id
        if full:
            out["task_type"] = task_type
            if estimate is not None:
                out["eisv"] = {
                    "E": round(estimate.E, 6),
                    "I": round(estimate.I, 6),
                    "S": round(estimate.S, 6),
                    "V": round(estimate.V, 6),
                }
                out["ode_control_feedback"] = round(estimate.control_feedback, 6)
                out["estimator"] = "ode_trial_advisory"
        return out

    def _estimate_in_tx(
        self, agent_uuid: str, complexity: float, now_dt: datetime
    ) -> "_TrialEstimate | None":
        """Step the EISV estimate from this agent's last scored check-in.

        None when the result is not finite. Check-ins recorded without an
        assessor carry no estimate and are passed over.
        """
        prev_row = self._conn.execute(
            """
            SELECT E, I, S, V, core_version, created_at
            FROM trial_states
            WHERE agent_uuid = ? AND E IS NOT NULL
            ORDER BY seq DESC
            LIMIT 1
            """,
            (agent_uuid,),
        ).fetchone()

        if prev_row is not None and str(prev_row["core_version"]) == gc.__version__:
            prev_state = gc.State(
                E=float(prev_row["E"]),
                I=float(prev_row["I"]),
                S=float(prev_row["S"]),
                V=float(prev_row["V"]),
            )
            try:
                prev_ts = datetime.fromisoformat(str(prev_row["created_at"]))
                elapsed_s = max(0.0, (now_dt - prev_ts).total_seconds())
            except ValueError:
                elapsed_s = 15.0
            # Match GovernanceConfig (DT=0.1, DT_EXPECTED_INTERVAL=15.0, DT_MAX=1.0).
            dt = max(0.1, min(elapsed_s * (0.1 / 15.0), 1.0))
        else:
            prev_state = gc.DEFAULT_STATE
            dt = 0.1

        delta_eta = [0.0, 0.0, complexity * 0.1]
        next_state = gc.step_state(
            prev_state,
            gc.DEFAULT_THETA,
            delta_eta,
            dt=dt,
            params=gc.DEFAULT_PARAMS,
            complexity=complexity,
        )
        phi = float(gc.phi_objective(next_state, delta_eta))
        control_feedback = float(gc.coherence(next_state.V, gc.DEFAULT_THETA, gc.DEFAULT_PARAMS))
        nums = (next_state.E, next_state.I, next_state.S, next_state.V, phi, control_feedback)
        if not all(math.isfinite(x) for x in nums):
            return None
        return _TrialEstimate(
            E=float(next_state.E),
            I=float(next_state.I),
            S=float(next_state.S),
            V=float(next_state.V),
            phi=phi,
            control_feedback=control_feedback,
            risk_score=round(min(max(0.5 - phi, 0.0), 1.0), 4),
            advisory_verdict=str(gc.verdict_from_phi(phi)),
        )

    def record_result(self, session_state: TrialSessionState, arguments: dict[str, Any]) -> dict[str, Any]:
        raw_type = arguments.get("outcome_type")
        if not isinstance(raw_type, str) or raw_type.strip() not in VALID_OUTCOME_TYPES:
            return {"success": False, "error": f"outcome_type must be one of {sorted(VALID_OUTCOME_TYPES)}"}
        outcome_type = raw_type.strip()

        outcome_score, err = _validate_unit_interval(arguments.get("outcome_score"), "outcome_score", allow_none=True)
        if err:
            return {"success": False, "error": err}

        raw_bad = arguments.get("is_bad")
        if raw_bad is None:
            is_bad = outcome_type in _BAD_OUTCOME_TYPES
        elif isinstance(raw_bad, bool):
            is_bad = raw_bad
        else:
            return {"success": False, "error": "is_bad must be a boolean"}

        raw_detail = arguments.get("detail")
        if raw_detail is None:
            detail_obj: dict[str, Any] = {}
        elif isinstance(raw_detail, dict):
            detail_obj = raw_detail
        else:
            return {"success": False, "error": "detail must be an object"}

        prediction_id = arguments.get("prediction_id")
        if prediction_id is not None:
            prediction_id = str(prediction_id).strip()
            if not prediction_id:
                return {"success": False, "error": "prediction_id cannot be empty"}

        full = _mode_is_full(arguments)
        explicit_csid = arguments.get("client_session_id")
        now_dt = _utc_now()
        now_iso = now_dt.isoformat()

        with self._lock:
            self._begin_immediate()
            try:
                agent_uuid, csid, first_implicit, err = self._resolve_writer_in_tx(session_state, explicit_csid)
                if err or not agent_uuid or not csid:
                    self._conn.execute("ROLLBACK")
                    return {"success": False, "error": err or "Session resolution failed"}

                paired_checkpoint_id: str | None = None
                prediction_bound = False
                if prediction_id is not None:
                    pred = self._conn.execute(
                        "SELECT prediction_id, checkpoint_id, agent_uuid, created_at, consumed_at FROM trial_predictions WHERE prediction_id = ?",
                        (prediction_id,),
                    ).fetchone()
                    if pred is None:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"Unknown prediction_id '{prediction_id}'."}
                    if str(pred["agent_uuid"]) != agent_uuid:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": "prediction_id belongs to a different agent."}
                    if pred["consumed_at"] is not None:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"prediction_id '{prediction_id}' was already consumed."}
                    pred_ts = datetime.fromisoformat(str(pred["created_at"]))
                    if (now_dt - pred_ts).total_seconds() > PREDICTION_TTL_SECONDS:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"prediction_id '{prediction_id}' has expired."}

                    consumed = self._conn.execute(
                        "UPDATE trial_predictions SET consumed_at = ? WHERE prediction_id = ? AND agent_uuid = ? AND consumed_at IS NULL",
                        (now_iso, prediction_id, agent_uuid),
                    )
                    if consumed.rowcount != 1:
                        self._conn.execute("ROLLBACK")
                        return {"success": False, "error": f"prediction_id '{prediction_id}' could not be consumed."}
                    paired_checkpoint_id = str(pred["checkpoint_id"])
                    prediction_bound = True
                else:
                    latest = self._conn.execute(
                        "SELECT checkpoint_id FROM trial_states WHERE agent_uuid = ? ORDER BY seq DESC LIMIT 1",
                        (agent_uuid,),
                    ).fetchone()
                    if latest is not None:
                        paired_checkpoint_id = str(latest["checkpoint_id"])

                outcome_id = str(uuid.uuid4())
                self._conn.execute(
                    """
                    INSERT INTO trial_outcomes
                        (outcome_id, agent_uuid, paired_checkpoint_id, prediction_id, outcome_type, outcome_score, is_bad, detail_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        outcome_id,
                        agent_uuid,
                        paired_checkpoint_id,
                        prediction_id,
                        outcome_type,
                        outcome_score,
                        1 if is_bad else 0,
                        json.dumps(detail_obj, ensure_ascii=False),
                        now_iso,
                    ),
                )
                self._conn.execute("COMMIT")
                if first_implicit:
                    session_state.bind(agent_uuid, csid, implicit=True)
            except Exception:
                self._rollback_quietly()
                raise

        out: dict[str, Any] = {
            "success": True,
            "outcome_id": outcome_id,
            "outcome_type": outcome_type,
            "prediction_bound": prediction_bound,
            "agent_uuid": agent_uuid,
        }
        if first_implicit:
            out["implicit_session"] = True
            out["client_session_id"] = csid
        if paired_checkpoint_id is not None:
            out["paired_checkpoint_id"] = paired_checkpoint_id
        if full:
            out["is_bad"] = is_bad
            out["created_at"] = now_iso
        return out

    def _row_to_bundle_record(self, row: sqlite3.Row, superseded_by: list[str]) -> dict[str, Any]:
        extra: dict[str, Any] = json.loads(row["extra_json"] or "{}")
        rec: dict[str, Any] = dict(extra)
        rec.update({
            "id": str(row["id"]),
            "agent_id": str(row["agent_uuid"]),
            "type": str(row["type"]),
            "summary": str(row["summary"]),
            "details": str(row["details"]),
            "tags": json.loads(row["tags_json"]),
            "severity": str(row["severity"]),
            "status": str(row["status"]),
            "timestamp": str(extra.get("timestamp", row["created_at"])),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "resolved_at": row["resolved_at"],
        })
        if row["closure_class"]:
            rec["closure_class"] = str(row["closure_class"])
        else:
            rec.pop("closure_class", None)
        all_sup = sorted(set(superseded_by) | set(json.loads(row["unresolved_supersedes_json"])))
        if all_sup:
            rec["superseded_by"] = all_sup
        else:
            rec.pop("superseded_by", None)
        return rec

    def export_bundle(self, output_dir: str | Path) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM trial_discoveries ORDER BY id ASC").fetchall()
            sup_map = self._superseded_by_map_in_lock([str(r["id"]) for r in rows])
            records = [
                self._row_to_bundle_record(row, sup_map.get(str(row["id"]), []))
                for row in rows
            ]
        return create_bundle(records, output_dir, source="unitares-trial-sqlite")

    def import_bundle(self, bundle_dir: str | Path) -> dict[str, Any]:
        manifest, records = validate_bundle(bundle_dir)
        now_iso = _utc_now().isoformat()
        inserted = 0
        skipped_identical = 0

        with self._lock:
            self._begin_immediate()
            try:
                existing_rows = {
                    str(r["id"]): r
                    for r in self._conn.execute("SELECT * FROM trial_discoveries").fetchall()
                }
                existing_sup = self._superseded_by_map_in_lock(list(existing_rows.keys()))
                bundle_ids = {str(rec["id"]).strip() for rec in records}
                known_ids = set(existing_rows) | bundle_ids

                for rec in records:
                    did = str(rec["id"]).strip()
                    agent_uuid = str(rec["agent_id"]).strip()
                    rtype = _DISCOVERY_TYPE_ALIASES.get(str(rec["type"]).strip().lower(), str(rec["type"]).strip().lower())
                    if rtype not in VALID_DISCOVERY_TYPES:
                        raise ValueError(f"Unsupported discovery type in bundle: {rtype!r}")
                    summary = str(rec["summary"])
                    details = str(rec.get("details") or "")
                    tags = normalize_tags(rec.get("tags") or [])
                    severity = str(rec.get("severity") or "low").strip().lower()
                    if severity not in VALID_SEVERITIES:
                        raise ValueError(f"Unsupported severity in bundle: {severity!r}")
                    status = str(rec.get("status") or "open").strip().lower()
                    if status not in VALID_DISCOVERY_STATUSES:
                        raise ValueError(f"Unsupported status in bundle: {status!r}")
                    closure_class = rec.get("closure_class")
                    if closure_class is not None:
                        closure_class = str(closure_class).strip().lower()
                        if closure_class not in CLOSURE_CLASSES:
                            raise ValueError(f"Unsupported closure_class in bundle: {closure_class!r}")
                        if status not in CLOSURE_CLASS_ADMITTING_STATUSES:
                            raise ValueError(
                                f"Bundle record '{did}' cannot set closure_class '{closure_class}' while status is '{status}'"
                            )
                    created_at = str(rec.get("created_at") or rec.get("timestamp") or now_iso)
                    updated_at = str(rec.get("updated_at") or created_at)
                    resolved_at = rec.get("resolved_at")
                    raw_sup = rec.get("superseded_by") or []
                    sup_list = list(
                        dict.fromkeys(
                            str(s).strip()
                            for s in ([raw_sup] if isinstance(raw_sup, str) else raw_sup)
                            if str(s).strip()
                        )
                    )
                    extra = {k: v for k, v in rec.items() if k not in _CORE_BUNDLE_KEYS}
                    if rec.get("timestamp") and str(rec["timestamp"]) != created_at:
                        extra["timestamp"] = str(rec["timestamp"])

                    if did in existing_rows:
                        has_created = bool(rec.get("created_at") or rec.get("timestamp"))
                        has_updated = bool(rec.get("updated_at"))
                        existing_row = existing_rows[did]
                        cmp_created = created_at if has_created else str(existing_row["created_at"])
                        cmp_updated = (
                            updated_at
                            if has_updated
                            else (cmp_created if has_created else str(existing_row["updated_at"]))
                        )
                        existing_norm = self._row_to_bundle_record(
                            existing_row, existing_sup.get(did, [])
                        )
                        cmp_timestamp = str(rec["timestamp"]) if rec.get("timestamp") else str(existing_norm["timestamp"])
                        incoming_norm = dict(extra)
                        incoming_norm.update({
                            "id": did,
                            "agent_id": agent_uuid,
                            "type": rtype,
                            "summary": summary,
                            "details": details,
                            "tags": tags,
                            "severity": severity,
                            "status": status,
                            "timestamp": cmp_timestamp,
                            "created_at": cmp_created,
                            "updated_at": cmp_updated,
                            "resolved_at": resolved_at,
                        })
                        if closure_class:
                            incoming_norm["closure_class"] = closure_class
                        else:
                            incoming_norm.pop("closure_class", None)
                        if sup_list:
                            incoming_norm["superseded_by"] = sorted(sup_list)
                        else:
                            incoming_norm.pop("superseded_by", None)
                        if canonical_json(existing_norm) != canonical_json(incoming_norm):
                            raise ValueError(f"Conflicting content for existing discovery id '{did}'")
                        skipped_identical += 1
                        continue

                    unresolved = [s for s in sup_list if s not in known_ids]
                    self._conn.execute(
                        """
                        INSERT INTO trial_discoveries
                            (id, agent_uuid, type, summary, details, tags_json, tags_text, severity, status,
                             closure_class, created_at, updated_at, resolved_at, unresolved_supersedes_json, extra_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            did,
                            agent_uuid,
                            rtype,
                            summary,
                            details,
                            json.dumps(tags, ensure_ascii=False),
                            " ".join(tags),
                            severity,
                            status,
                            closure_class,
                            created_at,
                            updated_at,
                            resolved_at,
                            json.dumps(unresolved, ensure_ascii=False),
                            canonical_json(extra),
                        ),
                    )
                    inserted += 1

                for rec in records:
                    did = str(rec["id"]).strip()
                    raw_sup = rec.get("superseded_by") or []
                    sup_list = list(
                        dict.fromkeys(
                            str(s).strip()
                            for s in ([raw_sup] if isinstance(raw_sup, str) else raw_sup)
                            if str(s).strip()
                        )
                    )
                    for rep in sup_list:
                        if rep in known_ids:
                            if self._supersession_creates_cycle(did, rep):
                                raise ValueError(f"Supersession cycle rejected in bundle for '{did}' -> '{rep}'.")
                            self._conn.execute(
                                """
                                INSERT OR IGNORE INTO trial_supersedes (target_id, replacement_id, created_at)
                                VALUES (?, ?, ?)
                                """,
                                (did, rep, now_iso),
                            )

                # Promote any previously unresolved supersession targets that exist now
                # so unresolved_supersedes_json never duplicates trial_supersedes.
                for target_id, row in existing_rows.items():
                    old_unresolved = json.loads(row["unresolved_supersedes_json"])
                    if not old_unresolved:
                        continue
                    still_unresolved: list[str] = []
                    changed = False
                    for rep in old_unresolved:
                        if rep in known_ids:
                            if self._supersession_creates_cycle(target_id, rep):
                                raise ValueError(
                                    f"Supersession cycle rejected while promoting '{target_id}' -> '{rep}'."
                                )
                            self._conn.execute(
                                """
                                INSERT OR IGNORE INTO trial_supersedes (target_id, replacement_id, created_at)
                                VALUES (?, ?, ?)
                                """,
                                (target_id, rep, now_iso),
                            )
                            changed = True
                        else:
                            still_unresolved.append(rep)
                    if changed:
                        self._conn.execute(
                            "UPDATE trial_discoveries SET unresolved_supersedes_json = ? WHERE id = ?",
                            (json.dumps(still_unresolved, ensure_ascii=False), target_id),
                        )

                self._conn.execute("COMMIT")
            except Exception:
                self._rollback_quietly()
                raise

        return {
            "imported": inserted,
            "skipped_identical": skipped_identical,
            "bundle_records": manifest["files"]["discoveries.jsonl"]["records"],
        }


@_register_trial_tool(
    name="start_session",
    description="Create, adopt, or resume a local trial agent identity/session.",
    input_schema={
        "type": "object",
        "properties": {
            "force_new": {"type": "boolean", "description": "Mint a fresh identity instead of reusing connection binding."},
            "client_session_id": {"type": "string", "description": "Resume an existing session by token."},
            "parent_agent_id": {"type": "string", "description": "Predecessor agent UUID when inheriting work."},
            "spawn_reason": {"type": "string", "description": "Optional reason for succession."},
            "client_hint": {"type": "string", "description": "Optional harness/client name."},
            "response_mode": {"type": "string", "enum": ["bare", "full"], "default": "bare"},
        },
        "additionalProperties": False,
    },
)
async def _tool_start_session(
    store: TrialStore, session: TrialSessionState, arguments: dict[str, Any]
) -> Sequence[TextContent]:
    return _json_response(await asyncio.to_thread(store.start_session, session, arguments))


@_register_trial_tool(
    name="search_shared_memory",
    description="Search findings or open one discovery by discovery_id (returns details inline).",
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search text."},
            "discovery_id": {"type": "string", "description": "Open one finding with full details."},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "Any-of tag filter."},
            "status": {"type": "string", "description": "Filter by status (open, resolved, superseded, archived)."},
            "discovery_type": {"type": "string", "description": "Filter by type."},
            "include_archived": {"type": "boolean", "default": False},
            "operator": {"type": "string", "enum": ["AND", "OR"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            "response_mode": {"type": "string", "enum": ["bare", "full"], "default": "bare"},
        },
        "additionalProperties": False,
    },
)
async def _tool_search_shared_memory(
    store: TrialStore, _session: TrialSessionState, arguments: dict[str, Any]
) -> Sequence[TextContent]:
    return _json_response(await asyncio.to_thread(store.search_shared_memory, arguments))


@_register_trial_tool(
    name="store_finding",
    description="Record a finding, insight, or bug; pass supersedes to mark an older ID superseded.",
    writes_session=True,
    input_schema={
        "type": "object",
        "required": ["summary"],
        "properties": {
            "summary": {"type": "string", "description": "Concise finding title/summary."},
            "details": {"type": "string", "description": "Evidence, steps, or full context."},
            "discovery_type": {"type": "string", "default": "note"},
            "severity": {"type": "string", "enum": ["low", "medium", "high", "critical"], "default": "low"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "supersedes": {"type": "string", "description": "Existing discovery_id this finding replaces."},
            "client_session_id": {"type": "string"},
            "response_mode": {"type": "string", "enum": ["bare", "full"], "default": "bare"},
        },
        "additionalProperties": False,
    },
)
async def _tool_store_finding(
    store: TrialStore, session: TrialSessionState, arguments: dict[str, Any]
) -> Sequence[TextContent]:
    return _json_response(await asyncio.to_thread(store.store_finding, session, arguments))


@_register_trial_tool(
    name="update_finding",
    description="Update finding status (resolved/open/wont_fix/archived) or append resolution_notes.",
    writes_session=True,
    input_schema={
        "type": "object",
        "required": ["discovery_id"],
        "properties": {
            "discovery_id": {"type": "string"},
            "status": {"type": "string", "enum": ["open", "resolved", "closed", "wont_fix", "archived"]},
            "resolution_notes": {"type": "string", "description": "Appended dated note."},
            "closure_class": {
                "type": "string",
                "enum": ["fix_verified", "duplicate", "obsolete", "not_reproducible", "unobserved"],
            },
            "client_session_id": {"type": "string"},
            "response_mode": {"type": "string", "enum": ["bare", "full"], "default": "bare"},
        },
        "additionalProperties": False,
    },
)
async def _tool_update_finding(
    store: TrialStore, session: TrialSessionState, arguments: dict[str, Any]
) -> Sequence[TextContent]:
    return _json_response(await asyncio.to_thread(store.update_finding, session, arguments))


@_register_trial_tool(
    name="sync_state",
    description="Record a check-in at a milestone; pass confidence to mint a prediction_id.",
    writes_session=True,
    input_schema={
        "type": "object",
        "properties": {
            "response_text": {"type": "string", "description": "Optional milestone summary."},
            "complexity": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "task_type": {"type": "string", "default": "mixed"},
            "client_session_id": {"type": "string"},
            "response_mode": {"type": "string", "enum": ["bare", "full"], "default": "bare"},
        },
        "additionalProperties": False,
    },
)
async def _tool_sync_state(
    store: TrialStore, session: TrialSessionState, arguments: dict[str, Any]
) -> Sequence[TextContent]:
    return _json_response(await asyncio.to_thread(store.sync_state, session, arguments))


@_register_trial_tool(
    name="record_result",
    description="Record a test/task outcome paired with a check-in or prediction_id.",
    writes_session=True,
    input_schema={
        "type": "object",
        "required": ["outcome_type"],
        "properties": {
            "outcome_type": {
                "type": "string",
                "enum": [
                    "test_passed",
                    "test_failed",
                    "task_completed",
                    "task_failed",
                    "tool_rejected",
                    "dialectic_resolved",
                ],
            },
            "outcome_score": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "is_bad": {"type": "boolean"},
            "prediction_id": {"type": "string"},
            "detail": {"type": "object"},
            "client_session_id": {"type": "string"},
            "response_mode": {"type": "string", "enum": ["bare", "full"], "default": "bare"},
        },
        "additionalProperties": False,
    },
)
async def _tool_record_result(
    store: TrialStore, session: TrialSessionState, arguments: dict[str, Any]
) -> Sequence[TextContent]:
    return _json_response(await asyncio.to_thread(store.record_result, session, arguments))


def trial_tool_definitions() -> list[Tool]:
    """Return the advertised MCP Tool objects for the 6-tool trial surface."""
    return [
        Tool(
            name=spec.name,
            description=spec.description,
            inputSchema=spec.input_schema,
        )
        for spec in _TRIAL_SPECS
    ]


def build_trial_server(store: TrialStore) -> tuple[Any, TrialSessionState]:
    """Construct the low-level MCP Server and per-connection session state."""
    session = TrialSessionState()
    instructions = trial_instructions(store.assessor)
    handlers = {spec.name: spec for spec in _TRIAL_SPECS}

    async def list_tools() -> list[Tool]:
        return trial_tool_definitions()

    async def call_tool(name: str, arguments: dict[str, Any]) -> Sequence[TextContent]:
        spec = handlers.get(name)
        if spec is None:
            return _error_response(f"Unknown trial tool '{name}'.")
        if not isinstance(arguments, dict):
            return _error_response("Tool arguments must be a JSON object.")
        return await spec.handler(store, session, arguments)

    async def list_resources() -> list[Resource]:
        return [
            Resource(
                uri="unitares://trial",
                name="UNITARES Trial Mode Guide",
                description="Overview and boundaries of the single-process SQLite trial server",
                mimeType="text/markdown",
            )
        ]

    async def read_resource(uri: Any) -> str:
        if str(uri) == "unitares://trial":
            return f"# UNITARES Trial Mode\n\n{instructions}\n"
        raise ValueError(f"Unknown resource: {uri}")

    server = make_lowlevel_server(
        "unitares-governance-trial",
        list_tools=list_tools,
        call_tool=call_tool,
        list_resources=list_resources,
        read_resource=read_resource,
        instructions=instructions,
        version=_trial_version(),
    )
    return server, session


async def serve_stdio(db_path: str | Path | None = None) -> None:
    store = TrialStore(db_path)
    server, _ = build_trial_server(store)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        store.close()


def cli_main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint (`unitares-trial` / `python -m src.trial_mcp`)."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # The bare command is what agents were set up with. It now runs the whole
    # server, which brings the findings in the trial's file across. A file named
    # on purpose keeps the trial, and so does Windows, where only it runs.
    if not raw_argv and not os.getenv("UNITARES_TRIAL_DB", "").strip() and sys.platform != "win32":
        from src.local_install import cli_main as whole_server

        return whole_server([])
    # Allow `unitares-trial --db path` without typing the `serve` subcommand,
    # while keeping `unitares-trial --help` / `-h` showing all subcommands.
    if not raw_argv or (raw_argv[0].startswith("-") and raw_argv[0] not in {"-h", "--help"}):
        raw_argv = ["serve", *raw_argv]

    parser = argparse.ArgumentParser(
        prog="unitares-trial",
        description="Zero-dependency single-process SQLite UNITARES MCP trial server.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Run the 6-tool MCP stdio server.")
    serve_p.add_argument("--db", default=None, help="SQLite DB file path (default XDG data dir).")

    exp_p = sub.add_parser("export-bundle", help="Export findings to a portable v1 bundle directory.")
    exp_p.add_argument("output_dir", type=Path)
    exp_p.add_argument("--db", default=None, help="SQLite DB file path.")

    imp_p = sub.add_parser("import-bundle", help="Import a validated v1 bundle directory into trial DB.")
    imp_p.add_argument("bundle_dir", type=Path)
    imp_p.add_argument("--db", default=None, help="SQLite DB file path.")

    args = parser.parse_args(raw_argv)
    try:
        trial_assessor()
    except CheckinAssessorConfigError as exc:
        print(f"unitares-trial: {exc}", file=sys.stderr)
        return 2
    if args.command == "serve":
        try:
            asyncio.run(serve_stdio(args.db))
        except (BrokenPipeError, KeyboardInterrupt):
            return 0
        return 0

    store = TrialStore(args.db)
    try:
        if args.command == "export-bundle":
            receipt = store.export_bundle(args.output_dir)
        else:
            receipt = store.import_bundle(args.bundle_dir)
    finally:
        store.close()
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
