"""
Signed session tokens: the server creates customer IDs; clients only carry them.

Token format:  v1.<customer_id>.<expires_at>.<signature>
signature   =  base64url(HMAC-SHA256(secret, "v1.<customer_id>.<expires_at>"))

Same idea as a JWT, without a library or a choice of algorithms: there is
exactly one version and one algorithm, so there is nothing to downgrade.
The secret is passed in explicitly (no hidden global), so tests and callers
always see which secret is used.
"""
import base64
import hashlib
import hmac
import re
import secrets
import time
from typing import Optional

VERSION = "v1"
_ID_PATTERN = re.compile(r"^c_[A-Za-z0-9_-]{20,64}$")


def new_customer_id() -> str:
    """16 random bytes: unguessable, unlike Math.random() in the browser."""
    return "c_" + secrets.token_urlsafe(16)


def _signature(payload: str, secret: str) -> str:
    digest = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def sign_token(customer_id: str, secret: str, ttl: int, now: Optional[int] = None) -> tuple[str, int]:
    """Return (token, expires_at). Refuses to sign without a secret."""
    if not secret:
        raise ValueError("SESSION_SECRET is not set")
    expires_at = int(now if now is not None else time.time()) + ttl
    payload = f"{VERSION}.{customer_id}.{expires_at}"
    return f"{payload}.{_signature(payload, secret)}", expires_at


def verify_token(token: str, secret: str, now: Optional[int] = None) -> Optional[str]:
    """Return the customer_id if the token is genuine and unexpired, else None."""
    if not secret or not token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    version, customer_id, expires_at, signature = parts
    if version != VERSION or not _ID_PATTERN.match(customer_id) or not expires_at.isdigit():
        return None
    expected = _signature(f"{version}.{customer_id}.{expires_at}", secret)
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        return None
    if int(expires_at) <= int(now if now is not None else time.time()):
        return None
    return customer_id
