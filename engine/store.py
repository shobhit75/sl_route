"""SQLite store (runtime default) with the same logical schema as migrations/pg (pgvector).

Single connection guarded by a re-entrant lock; `tx()` gives serialized, nestable
BEGIN IMMEDIATE transactions, which is what the idempotency and ledger guarantees rely on.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, source_ref TEXT NOT NULL, title TEXT NOT NULL,
  kind TEXT NOT NULL, content_hash TEXT NOT NULL, access_roles TEXT NOT NULL,
  attrs TEXT NOT NULL DEFAULT '{}', retention_until TEXT, revoked INTEGER NOT NULL DEFAULT 0,
  deleted_at TEXT, version INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
  UNIQUE (tenant_id, source_ref)
);
CREATE TABLE IF NOT EXISTS chunks (
  id TEXT PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  tenant_id TEXT NOT NULL, ord INTEGER NOT NULL, text TEXT NOT NULL, embedding TEXT NOT NULL,
  embed_version TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunks_tenant ON chunks (tenant_id, embed_version);
CREATE TABLE IF NOT EXISTS ai_requests (
  correlation_id TEXT NOT NULL, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
  route TEXT NOT NULL, prompt_id TEXT, prompt_version TEXT, prompt_hash TEXT, provider TEXT, model TEXT,
  status TEXT NOT NULL, degraded INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 1,
  latency_ms REAL, prompt_tokens INTEGER, completion_tokens INTEGER, error_code TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_corr ON ai_requests (correlation_id);
CREATE TABLE IF NOT EXISTS audit_events (
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, correlation_id TEXT, tenant_id TEXT, actor TEXT,
  event TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit_events (tenant_id, ts);
CREATE TABLE IF NOT EXISTS feedback (
  id TEXT PRIMARY KEY, correlation_id TEXT NOT NULL, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
  rating INTEGER NOT NULL, correction TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
  tenant_id TEXT NOT NULL, key TEXT NOT NULL, request_hash TEXT NOT NULL, response TEXT NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY (tenant_id, key)
);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, correlation_id TEXT, run_id TEXT, tool TEXT NOT NULL,
  args TEXT NOT NULL, proposed_by TEXT NOT NULL, proposed_at TEXT NOT NULL, status TEXT NOT NULL,
  approver TEXT, decided_at TEXT, rationale TEXT, result TEXT, compensated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS checkpoints (
  run_id TEXT NOT NULL, tenant_id TEXT NOT NULL, step INTEGER NOT NULL, node TEXT NOT NULL,
  state TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (run_id, step)
);
CREATE TABLE IF NOT EXISTS domain_entities (
  tenant_id TEXT NOT NULL, etype TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY (tenant_id, etype, id)
);
CREATE TABLE IF NOT EXISTS domain_actions (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL,
  result TEXT NOT NULL, created_by TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL
);
"""


class IdempotencyConflict(Exception):
    """Same idempotency key re-used with a different request body."""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id() -> str:
    return uuid.uuid4().hex


def stable_hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    # -- low level -------------------------------------------------------
    @contextlib.contextmanager
    def tx(self) -> Iterator["Store"]:
        with self._lock:
            if self._depth > 0:
                self._depth += 1
                try:
                    yield self
                finally:
                    self._depth -= 1
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            finally:
                self._depth = 0

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, params).rowcount

    def query(self, sql: str, params: tuple | list = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple | list = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def ping(self) -> bool:
        try:
            return self.one("SELECT 1 AS ok")["ok"] == 1
        except Exception:
            return False

    # -- audit -----------------------------------------------------------
    def audit(self, event: str, *, tenant_id: str | None = None, actor: str | None = None,
              correlation_id: str | None = None, **detail) -> None:
        self.execute(
            "INSERT INTO audit_events (id, ts, correlation_id, tenant_id, actor, event, detail) VALUES (?,?,?,?,?,?,?)",
            (new_id(), utcnow(), correlation_id, tenant_id, actor, event, json.dumps(detail, default=str)),
        )

    def audit_log(self, tenant_id: str, limit: int = 100, event_prefix: str | None = None) -> list[dict]:
        sql = "SELECT * FROM audit_events WHERE tenant_id=?"
        params: list = [tenant_id]
        if event_prefix:
            sql += " AND event LIKE ?"
            params.append(event_prefix + "%")
        sql += " ORDER BY ts DESC, rowid DESC LIMIT ?"
        params.append(limit)
        rows = self.query(sql, params)
        for r in rows:
            r["detail"] = json.loads(r["detail"])
        return rows

    # -- AI request metadata (no prompt/response content, no secrets) ------
    def record_ai_request(self, **f) -> None:
        cols = ["correlation_id", "tenant_id", "user_id", "role", "route", "prompt_id", "prompt_version",
                "prompt_hash", "provider", "model", "status", "degraded", "attempts", "latency_ms",
                "prompt_tokens", "completion_tokens", "error_code"]
        vals = [f.get(c) for c in cols]
        self.execute(
            f"INSERT INTO ai_requests ({','.join(cols)}, created_at) VALUES ({','.join('?' * len(cols))}, ?)",  # nosec B608 - cols is a constant list
            (*vals, utcnow()),
        )

    def tokens_used_today(self, tenant_id: str) -> int:
        day = utcnow()[:10]
        row = self.one(
            "SELECT COALESCE(SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)),0) AS t "
            "FROM ai_requests WHERE tenant_id=? AND created_at>=?",
            (tenant_id, day),
        )
        return int(row["t"])

    # -- idempotency -----------------------------------------------------
    def run_idempotent(self, tenant_id: str, key: str, request: Any, fn: Callable[[], dict]) -> tuple[dict, bool]:
        """Run `fn` at most once per (tenant, key). Returns (response, replayed)."""
        rh = stable_hash(request)
        with self.tx():
            row = self.one("SELECT request_hash, response FROM idempotency WHERE tenant_id=? AND key=?", (tenant_id, key))
            if row:
                if row["request_hash"] != rh:
                    raise IdempotencyConflict(key)
                return json.loads(row["response"]), True
            response = fn()
            self.execute(
                "INSERT INTO idempotency (tenant_id, key, request_hash, response, created_at) VALUES (?,?,?,?,?)",
                (tenant_id, key, rh, json.dumps(response, default=str), utcnow()),
            )
            return response, False

    # -- generic domain actions (used by write tools) -----------------------
    def entity_put(self, tenant_id: str, etype: str, eid: str, data: dict) -> None:
        self.execute("INSERT OR REPLACE INTO domain_entities (tenant_id, etype, id, data, updated_at) VALUES (?,?,?,?,?)",
                     (tenant_id, etype, eid, json.dumps(data, default=str), utcnow()))

    def entity_get(self, tenant_id: str, etype: str, eid: str) -> dict | None:
        row = self.one("SELECT data FROM domain_entities WHERE tenant_id=? AND etype=? AND id=?", (tenant_id, etype, eid))
        return json.loads(row["data"]) if row else None

    def entity_seed(self, tenants: list[str], etype: str, items: dict[str, dict]) -> None:
        """Insert synthetic demo entities without overwriting existing state (safe to call on every start)."""
        with self.tx():
            for t in tenants:
                for eid, data in items.items():
                    self.execute("INSERT OR IGNORE INTO domain_entities (tenant_id, etype, id, data, updated_at) VALUES (?,?,?,?,?)",
                                 (t, etype, eid, json.dumps(data), utcnow()))

    def record_action(self, tenant_id: str, tool: str, args: dict, result: dict, created_by: str,
                      action_id: str | None = None) -> str:
        aid = action_id or new_id()
        if action_id and self.one("SELECT 1 AS x FROM domain_actions WHERE id=? AND tenant_id=?", (aid, tenant_id)):
            return aid  # idempotent: the same action id is recorded once
        self.execute(
            "INSERT INTO domain_actions (id, tenant_id, tool, args, result, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
            (aid, tenant_id, tool, json.dumps(args, default=str), json.dumps(result, default=str), created_by, utcnow()),
        )
        return aid

    def cancel_action(self, tenant_id: str, action_id: str) -> bool:
        return self.execute(
            "UPDATE domain_actions SET status='cancelled' WHERE id=? AND tenant_id=? AND status='active'",
            (action_id, tenant_id),
        ) > 0

    def list_actions(self, tenant_id: str, tool: str | None = None) -> list[dict]:
        sql, p = "SELECT * FROM domain_actions WHERE tenant_id=?", [tenant_id]
        if tool:
            sql += " AND tool=?"
            p.append(tool)
        rows = self.query(sql + " ORDER BY created_at", p)
        for r in rows:
            r["args"], r["result"] = json.loads(r["args"]), json.loads(r["result"])
        return rows

    # -- checkpoints -----------------------------------------------------
    def save_checkpoint(self, run_id: str, tenant_id: str, step: int, node: str, state: dict) -> None:
        self.execute(
            "INSERT OR REPLACE INTO checkpoints (run_id, tenant_id, step, node, state, updated_at) VALUES (?,?,?,?,?,?)",
            (run_id, tenant_id, step, node, json.dumps(state, default=str), utcnow()),
        )

    def load_checkpoint(self, run_id: str, tenant_id: str) -> dict | None:
        row = self.one(
            "SELECT * FROM checkpoints WHERE run_id=? AND tenant_id=? ORDER BY step DESC LIMIT 1", (run_id, tenant_id)
        )
        if not row:
            return None
        row["state"] = json.loads(row["state"])
        return row

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def now_epoch() -> float:
    return time.time()
