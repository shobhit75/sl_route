"""Reproducible, resumable ingestion pipeline (JSONL -> validate -> normalize -> dedupe -> chunk -> embed -> index).

    python -m engine.pipeline domains/enterprisex/data/synthetic.jsonl --domain enterprisex --db app.db --state .pipeline_state.json

Guarantees
  * Typed validation (pydantic); malformed JSON / invalid rows go to a dead-letter file with a reason.
  * Empty content is rejected; exact duplicate events are dropped (content hash) before embedding.
  * Idempotent: document ids are deterministic, so re-running or retrying never duplicates records.
  * Provider throttling -> bounded retry with capped backoff; a batch that still fails is recorded as partial
    failure and the run continues.
  * Resumable: progress (line offset) is checkpointed after each batch; `--state` lets a crashed run continue.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from .config import Settings
from .rag import RagIndex, normalize
from .store import Store


class ThrottledError(Exception):
    """Raised by an embedding provider wrapper on HTTP 429-style throttling."""


class RecordIn(BaseModel):
    tenant_id: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    kind: str = "doc"
    title: str = Field(min_length=1)
    text: str
    access_roles: list[str] = Field(min_length=1)
    attrs: dict = Field(default_factory=dict)
    state: str = "active"


def run_pipeline(path: str | Path, rag: RagIndex, *, state_path: str | Path | None = None, batch_size: int = 25,
                 max_retries: int = 3, backoff_base_s: float = 0.2, sleep=time.sleep,
                 dead_letter_path: str | Path | None = None) -> dict:
    path = Path(path)
    state_file = Path(state_path) if state_path else None
    state = {"offset": 0, "seen_hashes": []}
    if state_file and state_file.exists():
        state = json.loads(state_file.read_text())
    seen = set(state["seen_hashes"])
    dead_path = Path(dead_letter_path) if dead_letter_path else path.with_suffix(".deadletter.jsonl")
    stats = {"read": 0, "ingested": 0, "unchanged": 0, "invalid": 0, "empty": 0, "duplicates": 0, "failed": 0,
             "retries": 0, "resumed_from": state["offset"]}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    dead = []

    def dead_letter(lineno: int, raw: str, reason: str):
        dead.append({"line": lineno, "reason": reason, "raw": raw[:500]})

    batch: list[tuple[int, RecordIn]] = []

    def flush():
        for lineno, rec in batch:
            for attempt in range(max_retries + 1):
                try:
                    out = rag.ingest(tenant_id=rec.tenant_id, source_ref=rec.source_ref, title=rec.title, text=rec.text,
                                     kind=rec.kind, access_roles=rec.access_roles, attrs=rec.attrs)
                    break
                except ThrottledError:
                    stats["retries"] += 1
                    if attempt == max_retries:
                        stats["failed"] += 1
                        dead_letter(lineno, rec.model_dump_json(), "provider_throttled_gave_up")
                        out = None
                        break
                    sleep(min(2.0, backoff_base_s * 2 ** attempt))
                except Exception as e:  # partial failure: record and continue
                    stats["failed"] += 1
                    dead_letter(lineno, rec.model_dump_json(), f"ingest_error:{type(e).__name__}")
                    out = None
                    break
            if out is None:
                continue
            if out["status"] == "rejected":
                stats["empty" if out.get("reason") == "empty_content" else "invalid"] += 1
                dead_letter(lineno, rec.model_dump_json(), out.get("reason", "rejected"))
                continue
            stats["unchanged" if out["status"] == "unchanged" else "ingested"] += 1
            if rec.state == "deleted":
                rag.delete(rec.tenant_id, out["doc_id"])
            elif rec.state == "revoked":
                rag.revoke(rec.tenant_id, out["doc_id"])
        batch.clear()

    for i, raw in enumerate(lines):
        if i < state["offset"]:
            continue
        stats["read"] += 1
        if not raw.strip():
            continue
        try:
            rec = RecordIn.model_validate_json(raw)
        except (ValidationError, ValueError) as e:
            stats["invalid"] += 1
            dead_letter(i + 1, raw, "malformed:" + type(e).__name__)
            continue
        if not normalize(rec.text):
            stats["empty"] += 1
            dead_letter(i + 1, raw, "empty_content")
            continue
        h = hashlib.sha256(json.dumps([rec.tenant_id, rec.source_ref, normalize(rec.text), sorted(rec.access_roles)]).encode()).hexdigest()
        if h in seen:
            stats["duplicates"] += 1
            continue
        seen.add(h)
        batch.append((i + 1, rec))
        if len(batch) >= batch_size:
            flush()
            if state_file:
                state_file.write_text(json.dumps({"offset": i + 1, "seen_hashes": sorted(seen)}))
    flush()
    if state_file:
        state_file.write_text(json.dumps({"offset": len(lines), "seen_hashes": sorted(seen)}))
    if dead:
        with open(dead_path, "a", encoding="utf-8") as f:
            for d in dead:
                f.write(json.dumps(d) + "\n")
    stats["dead_lettered"] = len(dead)
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--domain", default=None)
    ap.add_argument("--db", default=":memory:")
    ap.add_argument("--state", default=None)
    ap.add_argument("--batch-size", type=int, default=25)
    a = ap.parse_args(argv)
    from .embeddings import get_embedder

    s = Settings.from_env(**({"domain": a.domain} if a.domain else {}), db_path=a.db)
    rag = RagIndex(Store(s.db_path), get_embedder(s))
    print(json.dumps(run_pipeline(a.input, rag, state_path=a.state, batch_size=a.batch_size), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
