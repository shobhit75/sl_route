"""HMAC-signed bearer tokens. Tenant/user/role come from the signed token; *scopes are derived
server-side from the domain pack's role table*, so a client can never mint its own scopes."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    user_id: str
    role: str
    scopes: frozenset[str]

    def has(self, scope: str) -> bool:
        return scope in self.scopes


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_token(secret: str, tenant_id: str, user_id: str, role: str, ttl_s: int = 3600, now: float | None = None) -> str:
    payload = _b64(json.dumps({"t": tenant_id, "u": user_id, "r": role, "exp": int((now or time.time()) + ttl_s)}).encode())
    sig = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def verify_token(secret: str, token: str, role_scopes: dict[str, list[str]], now: float | None = None) -> Principal:
    try:
        payload, sig = token.split(".", 1)
        expected = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise AuthError("bad_signature")
        d = json.loads(_unb64(payload))
    except AuthError:
        raise
    except Exception:
        raise AuthError("malformed_token") from None
    if d["exp"] < (now or time.time()):
        raise AuthError("expired")
    if d["r"] not in role_scopes:
        raise AuthError("unknown_role")
    return Principal(d["t"], d["u"], d["r"], frozenset(role_scopes[d["r"]]))
