"""Thin API client used by the Streamlit shell. In-process mode (APP_UI_INPROC=1) mounts the FastAPI app
via ASGI so the demo needs no separate server; otherwise it talks to APP_API_URL over HTTP."""
from __future__ import annotations

import json
import os
from typing import Iterator

import httpx


def make_client() -> httpx.Client:
    if (os.environ.get("APP_USE_EXTERNAL_API") != "1"
            or os.environ.get("APP_UI_INPROC", "0") == "1"):
        from fastapi.testclient import TestClient

        from engine.api import app_factory
        return TestClient(app_factory())  # type: ignore[return-value]
    return httpx.Client(base_url=os.environ.get("APP_API_URL", "http://localhost:8000"), timeout=30)


def login(c, tenant: str, user: str, role: str) -> dict:
    r = c.post("/v1/dev/token", json={"tenant_id": tenant, "user_id": user, "role": role})
    r.raise_for_status()
    return {"Authorization": "Bearer " + r.json()["token"]}


def parse_sse(lines: Iterator[str]) -> Iterator[tuple[str, dict]]:
    event = None
    for line in lines:
        if line.startswith("event: "):
            event = line[7:].strip()
        elif line.startswith("data: ") and event:
            yield event, json.loads(line[6:])
            event = None


def stream_ask(c, headers: dict, question: str) -> Iterator[tuple[str, dict]]:
    with c.stream("POST", "/v1/ask/stream", json={"question": question}, headers=headers) as r:
        if r.status_code != 200:
            yield "error", {"status": r.status_code, "body": r.read().decode()[:300]}
            return
        yield from parse_sse(r.iter_lines())
