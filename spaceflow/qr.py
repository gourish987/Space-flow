"""Signed, expiring, booking-specific QR check-in tokens (report section 4.5).

Token = base64url(payload) + "." + base64url(HMAC-SHA256(secret, payload)).
The payload binds the reservation, tenant, resource and validity window.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timezone


class InvalidToken(Exception):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class CheckinClaims:
    reservation_id: str
    tenant_id: str
    resource_id: str
    not_before: datetime
    expires_at: datetime


def issue(secret: str, claims: CheckinClaims) -> str:
    payload = json.dumps({
        "rid": claims.reservation_id,
        "tid": claims.tenant_id,
        "res": claims.resource_id,
        "nbf": int(claims.not_before.timestamp()),
        "exp": int(claims.expires_at.timestamp()),
    }, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(sig)}"


def verify(secret: str, token: str, now: datetime) -> CheckinClaims:
    try:
        p64, s64 = token.split(".", 1)
        payload, sig = _unb64(p64), _unb64(s64)
    except Exception as exc:  # malformed token
        raise InvalidToken("malformed token") from exc
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise InvalidToken("bad signature")
    data = json.loads(payload)
    claims = CheckinClaims(
        reservation_id=data["rid"],
        tenant_id=data["tid"],
        resource_id=data["res"],
        not_before=datetime.fromtimestamp(data["nbf"], tz=timezone.utc),
        expires_at=datetime.fromtimestamp(data["exp"], tz=timezone.utc),
    )
    if now < claims.not_before:
        raise InvalidToken("check-in window has not opened")
    if now > claims.expires_at:
        raise InvalidToken("check-in window has closed")
    return claims
