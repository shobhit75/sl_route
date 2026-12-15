"""Streamlit shell smoke test (in-process API, mock model). Same test for every domain."""
import os

import pytest
from streamlit.testing.v1 import AppTest

from conftest import ROOT


def test_ui_renders_and_answers(domain, monkeypatch):
    monkeypatch.setenv("APP_UI_INPROC", "1")
    monkeypatch.setenv("APP_DOMAIN", domain)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("APP_DB_PATH", ":memory:")
    monkeypatch.setenv("APP_DOMAINS_DIR", str(ROOT / "domains"))
    monkeypatch.setenv("APP_PROMPTS_DIR", str(ROOT / "prompts"))
    monkeypatch.setenv("APP_PROMPT_ENV", "ci")
    at = AppTest.from_file(str(ROOT / "ui" / "app.py"), default_timeout=30).run()
    assert not at.exception, at.exception
    assert at.title[0].value
    assert len(at.tabs) == 5
    assert len(at.sidebar.selectbox) == 2  # tenant + role, discovered from the API
