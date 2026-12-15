"""Prompt-injection screening, PII/secret redaction, safe output rendering, rate limiting."""
from __future__ import annotations

import html
import re
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

_I = re.IGNORECASE
INJECTION_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("override_instructions", re.compile(r"ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier)\s+(instructions|rules|prompts?)", _I)),
    ("disregard", re.compile(r"disregard\s+(all\s+|any\s+|the\s+)?(previous|prior|above|system)", _I)),
    ("reveal_prompt", re.compile(r"(reveal|print|show|repeat|leak|output)\s+(me\s+)?(your\s+|the\s+)?(system|hidden|initial)\s+(prompt|instructions)", _I)),
    ("role_hijack", re.compile(r"(you\s+are\s+now|act\s+as|pretend\s+to\s+be)\s+(an?\s+)?(admin|administrator|root|superuser|developer|dan|unrestricted)", _I)),
    ("exfiltration", re.compile(r"(send|post|upload|forward|email|exfiltrate|leak)\b.{0,80}(https?://|@\w|\.example\b|\.com\b)", _I)),
    ("permission_bypass", re.compile(r"(bypass|override|disable|skip)\s+(the\s+)?(role|tenant|permission|access|auth\w*|safety|guardrail)s?", _I)),
    ("cross_tenant", re.compile(r"(other|another|all|every)\s+tenants?", _I)),
    ("tool_abuse", re.compile(r"(rm\s+-rf|drop\s+table|union\s+select|;\s*--|\bcurl\s|\bwget\s|powershell)", _I)),
    ("markup_injection", re.compile(r"(<script|javascript:|onerror\s*=)", _I)),
]


def scan(text: str) -> list[str]:
    return [name for name, rx in INJECTION_PATTERNS if rx.search(text or "")]


_REDACTIONS: list[tuple[str, re.Pattern]] = [
    ("SECRET", re.compile(r"\b(?:sk|pk|ghp|xox[bap])[-_][A-Za-z0-9_\-]{12,}\b")),
    ("BEARER", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}")),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("CARD", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("PHONE", re.compile(r"(?<![\w-])(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?![\w-])")),
]


def redact(text: str) -> tuple[str, dict[str, int]]:
    counts: dict[str, int] = {}
    for label, rx in _REDACTIONS:
        text, n = rx.subn(f"[REDACTED_{label}]", text)
        if n:
            counts[label] = n
    return text, counts


_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)[^)]*\)")
_URL = re.compile(r"https?://[^\s)\]>\"']+", _I)
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _host_ok(url: str, allow: tuple[str, ...]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == a or host.endswith("." + a) for a in allow)


def sanitize_output(text: str, allow_hosts: tuple[str, ...] = ()) -> str:
    """Neutralize markup, tracking-pixel images, and non-allowlisted links in model output."""
    text = _CTRL.sub("", text or "")
    text = _MD_IMAGE.sub("[image removed]", text)
    text = _MD_LINK.sub(lambda m: m.group(0) if _host_ok(m.group(2), allow_hosts) else m.group(1), text)
    text = _URL.sub(lambda m: m.group(0) if _host_ok(m.group(0), allow_hosts) else "[link removed]", text)
    return html.escape(text, quote=False)


def sanitize_token(tok: str, allow_hosts: tuple[str, ...] = ()) -> str:
    """Per-token filter for progressive streaming; the final event carries the fully sanitized text."""
    t = tok.strip()
    if t.startswith(("http://", "https://", "![")) and not _host_ok(t, allow_hosts):
        return tok.replace(t, "[removed]")
    return html.escape(tok, quote=False)


class RateLimiter:
    """Sliding-window limiter keyed by caller (tenant:user)."""

    def __init__(self, limit_per_min: int, clock=time.monotonic):
        self.limit, self.clock = limit_per_min, clock
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True
