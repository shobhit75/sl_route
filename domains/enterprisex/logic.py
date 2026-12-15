"""EnterpriseX domain pack logic: AI logic function + ledger-backed tools.

The ledger is the domain-specific part of the capstone: double-entry, idempotent, webhook-deduplicated.
All state changes happen inside a single `store.tx()` so concurrent callers serialize and retries are safe.
"""
from __future__ import annotations

import sqlite3

from domains.enterprisex.p2p import setup as setup_p2p
from engine.tools import ToolError

CLEARING = "SYS-CLEARING"


class LedgerError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def setup(store) -> None:
    setup_p2p(store)
    store.execute("""CREATE TABLE IF NOT EXISTS ledger_accounts (
        tenant_id TEXT NOT NULL, id TEXT NOT NULL, balance INTEGER NOT NULL, opening INTEGER NOT NULL DEFAULT 0,
        system INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (tenant_id, id),
        CHECK (system = 1 OR balance >= 0))""")
    store.execute("""CREATE TABLE IF NOT EXISTS ledger_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL, txn_id TEXT NOT NULL,
        account_id TEXT NOT NULL, amount INTEGER NOT NULL)""")
    store.execute("""CREATE TABLE IF NOT EXISTS ledger_transfers (
        tenant_id TEXT NOT NULL, id TEXT NOT NULL, idem_key TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL,
        amount INTEGER NOT NULL, status TEXT NOT NULL, PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, idem_key))""")
    store.execute("""CREATE TABLE IF NOT EXISTS ledger_webhooks (
        tenant_id TEXT NOT NULL, event_id TEXT NOT NULL, PRIMARY KEY (tenant_id, event_id))""")
    with store.tx():  # synthetic demo accounts only
        for tenant in ("acme", "globex"):
            store.execute("INSERT OR IGNORE INTO ledger_accounts VALUES (?,?,?,?,1)", (tenant, CLEARING, 0, 0))
            for acc, bal in (("ACC-1001", 100_000), ("ACC-1002", 50_000), ("ACC-1003", 0)):
                store.execute("INSERT OR IGNORE INTO ledger_accounts VALUES (?,?,?,?,0)", (tenant, acc, bal, bal))


def _post(store, tenant: str, txn_id: str, legs: list[tuple[str, int]]) -> None:
    if sum(a for _, a in legs) != 0:
        raise LedgerError("unbalanced_transaction")
    for acc, amount in legs:
        try:
            n = store.execute("UPDATE ledger_accounts SET balance = balance + ? WHERE tenant_id=? AND id=?", (amount, tenant, acc))
        except sqlite3.IntegrityError:  # CHECK (balance >= 0) is the last line of defence against overdraft
            raise LedgerError("insufficient_funds") from None
        if n == 0:
            raise LedgerError("unknown_account")
        store.execute("INSERT INTO ledger_entries (tenant_id, txn_id, account_id, amount) VALUES (?,?,?,?)",
                      (tenant, txn_id, acc, amount))


def create_transfer(store, tenant: str, idem_key: str, src: str, dst: str, amount: int) -> dict:
    if amount <= 0 or src == dst:
        raise LedgerError("invalid_transfer")
    with store.tx():
        prior = store.one("SELECT * FROM ledger_transfers WHERE tenant_id=? AND idem_key=?", (tenant, idem_key))
        if prior:  # retry of the same request: return the original outcome, move no money
            return {"transfer_id": prior["id"], "status": prior["status"], "replayed": True}
        if not store.one("SELECT 1 AS x FROM ledger_accounts WHERE tenant_id=? AND id=? AND system=0", (tenant, dst)):
            raise LedgerError("unknown_account")  # reject up front rather than failing at settlement
        tid = f"TR-{idem_key}"
        _post(store, tenant, f"{tid}:hold", [(src, -amount), (CLEARING, amount)])  # rolls back whole tx on error
        store.execute("INSERT INTO ledger_transfers VALUES (?,?,?,?,?,?, 'pending')", (tenant, tid, idem_key, src, dst, amount))
        return {"transfer_id": tid, "status": "pending", "replayed": False}


def handle_webhook(store, tenant: str, event_id: str, transfer_id: str, event_type: str) -> dict:
    """Settlement provider callback. Duplicate deliveries are acknowledged but never re-applied."""
    with store.tx():
        if store.execute("INSERT OR IGNORE INTO ledger_webhooks VALUES (?,?)", (tenant, event_id)) == 0:
            return {"outcome": "duplicate_ignored"}
        t = store.one("SELECT * FROM ledger_transfers WHERE tenant_id=? AND id=?", (tenant, transfer_id))
        if t is None:
            return {"outcome": "unknown_transfer"}
        if t["status"] != "pending":
            return {"outcome": "ignored_invalid_state", "status": t["status"]}
        if event_type == "settlement.succeeded":
            _post(store, tenant, f"{transfer_id}:settle", [(CLEARING, -t["amount"]), (t["dst"], t["amount"])])
            new = "settled"
        elif event_type == "settlement.failed":
            _post(store, tenant, f"{transfer_id}:release", [(CLEARING, -t["amount"]), (t["src"], t["amount"])])
            new = "failed"
        else:
            return {"outcome": "unsupported_event"}
        store.execute("UPDATE ledger_transfers SET status=? WHERE tenant_id=? AND id=?", (new, tenant, transfer_id))
        return {"outcome": "applied", "status": new}


def reverse_transfer(store, tenant: str, transfer_id: str) -> dict:
    with store.tx():
        t = store.one("SELECT * FROM ledger_transfers WHERE tenant_id=? AND id=?", (tenant, transfer_id))
        if t is None:
            raise LedgerError("unknown_transfer")
        if t["status"] == "reversed":
            return {"status": "reversed", "replayed": True}
        if t["status"] == "pending":  # nothing settled yet: release the hold
            _post(store, tenant, f"{transfer_id}:release", [(CLEARING, -t["amount"]), (t["src"], t["amount"])])
            store.execute("UPDATE ledger_transfers SET status='failed' WHERE tenant_id=? AND id=?", (tenant, transfer_id))
            return {"status": "failed", "replayed": False}
        if t["status"] != "settled":
            raise LedgerError("not_reversible")
        _post(store, tenant, f"{transfer_id}:reverse", [(t["dst"], -t["amount"]), (t["src"], t["amount"])])
        store.execute("UPDATE ledger_transfers SET status='reversed' WHERE tenant_id=? AND id=?", (tenant, transfer_id))
        return {"status": "reversed", "replayed": False}


def trial_balance(store, tenant: str) -> dict:
    """Invariants: (1) every transaction's entries sum to zero; (2) balance == opening + sum(entries) per account."""
    unbalanced = store.query(
        "SELECT txn_id, SUM(amount) AS s FROM ledger_entries WHERE tenant_id=? GROUP BY txn_id HAVING SUM(amount) <> 0", (tenant,))
    drift = store.query(
        """SELECT a.id, a.balance, a.opening, COALESCE(SUM(e.amount),0) AS s FROM ledger_accounts a
           LEFT JOIN ledger_entries e ON e.tenant_id=a.tenant_id AND e.account_id=a.id
           WHERE a.tenant_id=? GROUP BY a.id, a.balance, a.opening
           HAVING a.balance <> a.opening + COALESCE(SUM(e.amount),0)""", (tenant,))
    return {"balanced": not unbalanced and not drift, "unbalanced_txns": unbalanced, "drifted_accounts": drift}


def total_money(store, tenant: str) -> int:
    return store.one("SELECT COALESCE(SUM(balance),0) AS s FROM ledger_accounts WHERE tenant_id=?", (tenant,))["s"]


# ------------------------------------------------------------------ tools
def get_account_balance(ctx, args: dict) -> dict:
    row = ctx.store.one("SELECT id, balance FROM ledger_accounts WHERE tenant_id=? AND id=? AND system=0",
                        (ctx.tenant_id, args["account_id"]))
    if not row:
        raise ToolError("not_found", "account not found")
    return {"account_id": row["id"], "balance_cents": row["balance"], "currency": "USD"}


def initiate_transfer(ctx, args: dict) -> dict:
    try:
        out = create_transfer(ctx.store, ctx.tenant_id, ctx.idempotency_key or "adhoc", args["src"], args["dst"], args["amount_cents"])
    except LedgerError as e:
        raise ToolError(e.code, "ledger rejected the transfer") from None
    aid = ctx.store.record_action(ctx.tenant_id, "initiate_transfer", args, out, ctx.user_id, action_id=f"act-{out['transfer_id']}")
    return {"transfer_id": out["transfer_id"], "status": out["status"], "action_id": aid}


def compensate_transfer(ctx, args: dict, result: dict) -> dict:
    return reverse_transfer(ctx.store, ctx.tenant_id, result["transfer_id"])


TOOLS = {"get_account_balance": get_account_balance, "initiate_transfer": initiate_transfer}
COMPENSATORS = {"initiate_transfer": compensate_transfer}


# --------------------------------------------------------------- AI logic
def ai_logic(question: str, evidence: list[dict]) -> dict:
    """Deterministic, verifiable facts computed from the authorized evidence (never from model output)."""
    vals = [(e["attrs"]["subject"], e["attrs"]["n"], e["attrs"].get("metric", "")) for e in evidence
            if {"subject", "n"} <= set(e.get("attrs", {})) and e["attrs"].get("metric") not in {"canary", "injected", "contact", "retired", "revoked"}]
    verified = []
    units = {"payment credit period": "days", "stock reorder level": "units", "purchase approval limit": "USD"}
    for metric in sorted({v[2] for v in vals}):  # never compare values with different units
        top = max((v for v in vals if v[2] == metric), key=lambda v: v[1])
        verified.append(f"Highest {metric} among matched records: {top[0]} = {top[1]} {units.get(metric, '')}".rstrip())
    return {"verified": verified}
