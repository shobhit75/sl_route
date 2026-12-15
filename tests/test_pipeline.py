import json

from conftest import make_rt
from engine.pipeline import ThrottledError, run_pipeline
from engine.rag import RagIndex


def _rec(i, **kw):
    r = {"tenant_id": "acme", "source_ref": f"p/{i}", "kind": "doc", "title": f"T{i}", "text": f"Sentence number {i} about widgets.",
         "access_roles": ["*"], "attrs": {}}
    r.update(kw)
    return json.dumps(r)


def _file(tmp_path, lines):
    p = tmp_path / "in.jsonl"
    p.write_text("\n".join(lines) + "\n")
    return p


def test_malformed_empty_duplicate_and_dead_letter(domain, tmp_path):
    rt = make_rt(domain)
    p = _file(tmp_path, [_rec(1), _rec(1), "{not json", _rec(2, text="   "), _rec(3, access_roles=[]), json.dumps({"x": 1}), _rec(4)])
    st = run_pipeline(p, rt.rag)
    assert st["ingested"] == 2 and st["duplicates"] == 1 and st["empty"] == 1 and st["invalid"] >= 3
    dead = [json.loads(l) for l in (tmp_path / "in.deadletter.jsonl").read_text().splitlines()]
    assert len(dead) == st["dead_lettered"] and all(d["reason"] for d in dead)


def test_rerun_is_idempotent(domain, tmp_path):
    rt = make_rt(domain)
    p = _file(tmp_path, [_rec(i) for i in range(5)])
    run_pipeline(p, rt.rag)
    n = rt.store.one("SELECT COUNT(*) AS n FROM chunks WHERE source_ref IS NULL OR 1=1".replace("source_ref IS NULL OR ", ""))["n"]
    st2 = run_pipeline(p, rt.rag)
    assert st2["ingested"] == 0 and st2["unchanged"] == 5
    assert rt.store.one("SELECT COUNT(*) AS n FROM chunks WHERE 1=1")["n"] == n


def test_throttling_retries_with_bounded_backoff_then_partial_failure(domain, tmp_path):
    rt = make_rt(domain)
    real, calls, sleeps = rt.rag.ingest, {"n": 0}, []

    def flaky(**kw):
        if kw["source_ref"] == "p/1":
            calls["n"] += 1
            if calls["n"] <= 2:
                raise ThrottledError()
        if kw["source_ref"] == "p/2":
            raise ThrottledError()  # never recovers
        return real(**kw)
    rt.rag.ingest = flaky
    st = run_pipeline(_file(tmp_path, [_rec(0), _rec(1), _rec(2), _rec(3)]), rt.rag, sleep=sleeps.append, max_retries=3)
    assert st["ingested"] == 3 and st["failed"] == 1 and st["retries"] >= 4 and max(sleeps) <= 2.0  # run continued past the failure


def test_resume_from_checkpoint(domain, tmp_path):
    rt = make_rt(domain)
    p = _file(tmp_path, [_rec(i) for i in range(6)])
    state = tmp_path / "state.json"
    run_pipeline(p, rt.rag, state_path=state, batch_size=2)
    assert json.loads(state.read_text())["offset"] == 6
    more = p.read_text() + _rec(99) + "\n"
    p.write_text(more)
    st = run_pipeline(p, rt.rag, state_path=state, batch_size=2)
    assert st["resumed_from"] == 6 and st["read"] == 1 and st["ingested"] == 1
