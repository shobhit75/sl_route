"""Embedding providers. The default is a deterministic hashing embedder so tests, CI and demos
need no network or paid API. Swap `embed_provider` for a real model behind the same interface."""
from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

STOPWORDS = frozenset(
    "a an and are as at be by for from has have how i in is it its of on or that the this to was what when which who "
    "will with do does did my our your their about can could should would please tell me us".split()
)
_TOKEN = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS]


class Embedder(Protocol):
    version: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    lexical = True  # hashing is lexical: require >=1 shared content token so hash collisions never create evidence

    def __init__(self, dim: int = 256, version: str = "hash-256-v1"):
        self.dim, self.version = dim, version

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        toks = tokenize(text)
        feats = [(t, 1.0) for t in toks] + [(a + "_" + b, 0.5) for a, b in zip(toks, toks[1:])]
        for tok, w in feats:
            h = hashlib.md5(tok.encode(), usedforsecurity=False).digest()  # feature hashing, not security
            idx = int.from_bytes(h[:4], "big") % self.dim
            v[idx] += w if h[4] % 2 else -w
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def get_embedder(settings) -> Embedder:
    if settings.embed_provider == "hash":
        return HashEmbedder(settings.embed_dim, settings.embed_version)
    raise ValueError(f"unknown embed_provider {settings.embed_provider!r}; register it in engine/embeddings.py")
