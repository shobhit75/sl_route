"""Capstone: ledger stays balanced and retries never double-apply.

EnterpriseX ledger scenarios + a cross-domain concurrency test (same approval decided by many threads)."""
import importlib.util
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import ROOT, make_rt, principal, role_with, run


@pytest.fixture
def ledger():
    rt = make_rt("enterprisex")
    spec = importlib.util.spec_from_file_location("enterprisex_logic", ROOT / "domains/enterprisex/logic.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return rt.store, m


def bal(store, acc, tenant="acme"):
    return store.one("SELECT balance FROM ledger_accounts WHERE tenant_id=? AND id=?", (tenant, acc))["balance"]


def test_concurrent_transfers_never_overdraw_and_stay_balanced(ledger):
    store, m = ledger
    start_total = m.total_money(store, "acme")

    def go(i):
        try:
            return m.create_transfer(store, "acme", f"key-{i}", "ACC-1001", "ACC-1002", 15_000)["status"]
        except m.LedgerError as e:
            return e.code
    with ThreadPoolExecutor(16) as ex:
        results = list(ex.map(go, range(20)))
    assert results.count("pending") == 6 and results.count("insufficient_funds") == 14  # 100000 // 15000 = 6
    assert bal(store, "ACC-1001") == 100_000 - 6 * 15_000 >= 0
    assert m.total_money(store, "acme") == start_total and m.trial_balance(store, "acme")["balanced"]


def test_duplicate_idempotency_key_moves_money_once(ledger):
    store, m = ledger
    outs = [m.create_transfer(store, "acme", "same-key", "ACC-1001", "ACC-1002", 10_000) for _ in range(5)]
    assert sum(1 for o in outs if not o["replayed"]) == 1 and bal(store, "ACC-1001") == 90_000
    assert m.trial_balance(store, "acme")["balanced"]


def test_duplicate_webhooks_credit_once_even_concurrently(ledger):
    store, m = ledger
    tid = m.create_transfer(store, "acme", "w1", "ACC-1001", "ACC-1003", 20_000)["transfer_id"]
    with ThreadPoolExecutor(10) as ex:
        outs = list(ex.map(lambda _: m.handle_webhook(store, "acme", "evt-1", tid, "settlement.succeeded")["outcome"], range(10)))
    assert outs.count("applied") == 1 and outs.count("duplicate_ignored") == 9
    assert bal(store, "ACC-1003") == 20_000 and bal(store, "ACC-1001") == 80_000
    # same transfer, DIFFERENT event id (provider retry with new id): state machine still blocks double credit
    assert m.handle_webhook(store, "acme", "evt-2", tid, "settlement.succeeded")["outcome"] == "ignored_invalid_state"
    assert bal(store, "ACC-1003") == 20_000 and m.trial_balance(store, "acme")["balanced"]


def test_failed_settlement_releases_hold(ledger):
    store, m = ledger
    tid = m.create_transfer(store, "acme", "f1", "ACC-1001", "ACC-1002", 30_000)["transfer_id"]
    assert bal(store, "ACC-1001") == 70_000
    assert m.handle_webhook(store, "acme", "evt-f", tid, "settlement.failed")["status"] == "failed"
    assert bal(store, "ACC-1001") == 100_000 and bal(store, "ACC-1002") == 50_000 and bal(store, m.CLEARING) == 0
    assert m.handle_webhook(store, "acme", "evt-f2", tid, "settlement.succeeded")["outcome"] == "ignored_invalid_state"
    assert m.trial_balance(store, "acme")["balanced"]


def test_reversal_after_settlement_is_exactly_once(ledger):
    store, m = ledger
    tid = m.create_transfer(store, "acme", "r1", "ACC-1001", "ACC-1002", 25_000)["transfer_id"]
    m.handle_webhook(store, "acme", "evt-r", tid, "settlement.succeeded")
    with ThreadPoolExecutor(8) as ex:
        outs = list(ex.map(lambda _: m.reverse_transfer(store, "acme", tid), range(8)))
    assert sum(1 for o in outs if not o["replayed"]) == 1
    assert bal(store, "ACC-1001") == 100_000 and bal(store, "ACC-1002") == 50_000
    assert m.trial_balance(store, "acme")["balanced"]


def test_unknown_destination_and_unbalanced_posting_leave_no_trace(ledger):
    store, m = ledger
    with pytest.raises(m.LedgerError) as e:
        m.create_transfer(store, "acme", "bad", "ACC-1001", "NOPE", 1_000)
    assert e.value.code == "unknown_account" and bal(store, "ACC-1001") == 100_000
    with pytest.raises(m.LedgerError):
        with store.tx():
            m._post(store, "acme", "x", [("ACC-1001", -5), ("ACC-1002", 4)])  # unbalanced
    assert bal(store, "ACC-1001") == 100_000 and m.trial_balance(store, "acme")["balanced"]


def test_tenants_are_isolated_in_ledger(ledger):
    store, m = ledger
    m.create_transfer(store, "acme", "iso", "ACC-1001", "ACC-1002", 10_000)
    assert bal(store, "ACC-1001", "globex") == 100_000


# --------------------------------------------------------------- cross-domain concurrency
def test_concurrent_approvals_execute_once(domain):
    rt = make_rt(domain)
    write = next(t for t in rt.pack.spec.tools if t.kind == "write")
    proposer = role_with(rt, "tools:write")
    approver = next(r.name for r in rt.pack.spec.roles if "tools:approve" in r.scopes and r.name != proposer)
    p = principal(rt, proposer, user="alice")
    st = run(rt.agent.run(p, rt.agent.start(p, write.example, "cid-c")))
    outs = []
    barrier = threading.Barrier(8)

    def decide(i):
        barrier.wait()
        outs.append(rt.tools.decide(principal(rt, approver, user=f"approver-{i}"), st.approval_id, True))
    ts = [threading.Thread(target=decide, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for o in outs if not o.get("replayed")) == 1
    assert len(rt.store.list_actions("acme")) == 1
    approvers = {e["actor"] for e in rt.store.audit_log("acme", event_prefix="approval.approved")}
    assert len(approvers) == 1  # exactly one approver is on record
