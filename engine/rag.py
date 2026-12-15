"""Tenant- and role-aware ingestion, chunking, embedding, retrieval and re-indexing.

Isolation is enforced in the SQL WHERE clause *before* any similarity scoring, so an
unauthorized chunk is never even loaded into memory for another tenant/role.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .embeddings import Embedder, cosine, tokenize
from .store import Store, new_id, utcnow

_SENT = re.compile(r"(?<=[.!?])\s+")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = _CTRL.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def chunk_text(text: str, max_chars: int = 400) -> list[str]:
    text = normalize(text)
    if not text:
        return []
    chunks, cur = [], ""
    for sent in _SENT.split(text):
        while len(sent) > max_chars:  # hard-split pathological sentences
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(sent[:max_chars])
            sent = sent[max_chars:]
        if cur and len(cur) + 1 + len(sent) > max_chars:
            chunks.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        chunks.append(cur)
    return chunks


@dataclass
class Hit:
    chunk_id: str
    doc_id: str
    source_ref: str
    title: str
    kind: str
    text: str
    score: float
    attrs: dict = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)

    def public(self, snippet_chars: int = 240) -> dict:
        return {"doc_id": self.doc_id, "source_ref": self.source_ref, "title": self.title, "kind": self.kind,
                "score": round(self.score, 4), "snippet": self.text[:snippet_chars]}


class RagIndex:
    def __init__(self, store: Store, embedder: Embedder):
        self.store, self.embedder = store, embedder

    @staticmethod
    def doc_id(tenant_id: str, source_ref: str) -> str:
        return hashlib.sha1(f"{tenant_id}|{source_ref}".encode(), usedforsecurity=False).hexdigest()[:20]

    # ------------------------------------------------------------------ ingest
    def ingest(self, *, tenant_id: str, source_ref: str, title: str, text: str, kind: str = "doc",
               access_roles: list[str] | None = None, attrs: dict | None = None,
               retention_days: int | None = None) -> dict:
        body = normalize(text)
        if not tenant_id or not source_ref:
            return {"status": "rejected", "reason": "missing_tenant_or_source"}
        if not body:
            return {"status": "rejected", "reason": "empty_content"}
        roles = sorted(set(access_roles or []))
        if not roles:
            return {"status": "rejected", "reason": "no_access_roles"}  # deny-by-default
        attrs = attrs or {}
        content_hash = hashlib.sha256(json.dumps([title, body, roles, attrs, kind], sort_keys=True).encode()).hexdigest()
        did = self.doc_id(tenant_id, source_ref)
        existing = self.store.one("SELECT * FROM documents WHERE id=?", (did,))
        if existing and existing["deleted_at"]:
            return {"status": "rejected", "reason": "tombstoned", "doc_id": did}
        if existing and existing["content_hash"] == content_hash:
            stale = self.store.one(
                "SELECT COUNT(*) AS n FROM chunks WHERE doc_id=? AND embed_version<>?", (did, self.embedder.version))
            if not stale["n"]:
                return {"status": "unchanged", "doc_id": did}
        chunks = chunk_text(body)
        vectors = self.embedder.embed(chunks)  # embed outside the transaction
        retention = None
        if retention_days:
            retention = (datetime.now(timezone.utc) + timedelta(days=retention_days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.store.tx():
            if existing:
                self.store.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
                self.store.execute(
                    "UPDATE documents SET title=?, kind=?, content_hash=?, access_roles=?, attrs=?, retention_until=?, "
                    "revoked=0, version=version+1, updated_at=? WHERE id=?",
                    (title, kind, content_hash, json.dumps(roles), json.dumps(attrs), retention, utcnow(), did))
                status = "updated"
            else:
                self.store.execute(
                    "INSERT INTO documents (id, tenant_id, source_ref, title, kind, content_hash, access_roles, attrs, "
                    "retention_until, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (did, tenant_id, source_ref, title, kind, content_hash, json.dumps(roles), json.dumps(attrs),
                     retention, utcnow()))
                status = "created"
            for i, (c, v) in enumerate(zip(chunks, vectors)):
                self.store.execute(
                    "INSERT INTO chunks (id, doc_id, tenant_id, ord, text, embedding, embed_version) VALUES (?,?,?,?,?,?,?)",
                    (new_id(), did, tenant_id, i, c, json.dumps(v), self.embedder.version))
        return {"status": status, "doc_id": did, "chunks": len(chunks)}

    # ------------------------------------------------------- delete / revoke
    def delete(self, tenant_id: str, doc_id: str) -> bool:
        with self.store.tx():
            n = self.store.execute("UPDATE documents SET deleted_at=? WHERE id=? AND tenant_id=? AND deleted_at IS NULL",
                                   (utcnow(), doc_id, tenant_id))
            self.store.execute("UPDATE chunks SET deleted_at=? WHERE doc_id=? AND tenant_id=?", (utcnow(), doc_id, tenant_id))
        return n > 0

    def revoke(self, tenant_id: str, doc_id: str) -> bool:
        with self.store.tx():
            n = self.store.execute("UPDATE documents SET revoked=1 WHERE id=? AND tenant_id=?", (doc_id, tenant_id))
            self.store.execute("UPDATE chunks SET revoked=1 WHERE doc_id=? AND tenant_id=?", (doc_id, tenant_id))
        return n > 0

    def purge(self) -> dict:
        """Retention enforcement: hard-delete tombstoned and expired documents (chunks cascade)."""
        with self.store.tx():
            n = self.store.execute("DELETE FROM documents WHERE deleted_at IS NOT NULL OR "
                                   "(retention_until IS NOT NULL AND retention_until <= ?)", (utcnow(),))
        return {"purged_documents": n}

    # --------------------------------------------------------------- reindex
    def reindex(self) -> dict:
        """Re-embed every live chunk whose embed_version differs from the active embedder."""
        rows = self.store.query(
            "SELECT id, text FROM chunks WHERE embed_version<>? AND deleted_at IS NULL", (self.embedder.version,))
        if not rows:
            return {"reindexed_chunks": 0}
        vecs = self.embedder.embed([r["text"] for r in rows])
        with self.store.tx():
            for r, v in zip(rows, vecs):
                self.store.execute("UPDATE chunks SET embedding=?, embed_version=? WHERE id=?",
                                   (json.dumps(v), self.embedder.version, r["id"]))
        return {"reindexed_chunks": len(rows)}

    # -------------------------------------------------------------- retrieve
    def retrieve(self, query: str, *, tenant_id: str, role: str, k: int = 4, min_score: float = 0.0) -> list[Hit]:
        qv = self.embedder.embed([query])[0]
        qtoks = set(tokenize(query)) if getattr(self.embedder, "lexical", False) else None
        rows = self.store.query(
            """
            SELECT c.id AS chunk_id, c.doc_id, c.text, c.embedding, d.source_ref, d.title, d.kind, d.attrs
            FROM chunks c JOIN documents d ON d.id = c.doc_id
            WHERE c.tenant_id = ? AND d.tenant_id = ?
              AND c.deleted_at IS NULL AND d.deleted_at IS NULL
              AND c.revoked = 0 AND d.revoked = 0
              AND (d.retention_until IS NULL OR d.retention_until > ?)
              AND c.embed_version = ?
              AND EXISTS (SELECT 1 FROM json_each(d.access_roles) WHERE value = ? OR value = '*')
            """,
            (tenant_id, tenant_id, utcnow(), self.embedder.version, role))
        best: dict[str, Hit] = {}
        for r in rows:
            if qtoks is not None and not (qtoks & set(tokenize(r["text"]))):
                continue
            score = cosine(qv, json.loads(r["embedding"]))
            if score < min_score:
                continue
            cur = best.get(r["doc_id"])
            if cur is None or score > cur.score:
                best[r["doc_id"]] = Hit(r["chunk_id"], r["doc_id"], r["source_ref"], r["title"], r["kind"], r["text"],
                                        score, json.loads(r["attrs"]))
        return sorted(best.values(), key=lambda h: (-h.score, h.doc_id))[:k]

    def list_documents(self, tenant_id: str, role: str, limit: int = 50) -> list[dict]:
        """Core non-AI workflow: role-filtered record listing (works with AI fully disabled)."""
        rows = self.store.query(
            """SELECT id, source_ref, title, kind, version, updated_at FROM documents d
               WHERE tenant_id=? AND deleted_at IS NULL AND revoked=0
                 AND (retention_until IS NULL OR retention_until > ?)
                 AND EXISTS (SELECT 1 FROM json_each(d.access_roles) WHERE value=? OR value='*')
               ORDER BY source_ref LIMIT ?""", (tenant_id, utcnow(), role, limit))
        return rows
