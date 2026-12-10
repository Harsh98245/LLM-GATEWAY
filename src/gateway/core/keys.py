"""API key generation/hashing and JWT issue/verify."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
import uuid
from typing import Any

import jwt

KEY_PATTERN = re.compile(r"^(lgw_[0-9a-f]{8})_[A-Za-z0-9_-]{20,64}$")
VALID_SCOPES = ("chat", "embed", "eval", "admin")


def generate_api_key() -> tuple[str, str]:
    """Create a new key. Returns (full_key, prefix), e.g. ("lgw_1a2b3c4d_...", "lgw_1a2b3c4d")."""
    prefix = f"lgw_{secrets.token_hex(4)}"
    return f"{prefix}_{secrets.token_urlsafe(24)}", prefix


def key_prefix(key: str) -> str | None:
    """Return the visible prefix of a well-formed key, or None if the format is wrong."""
    match = KEY_PATTERN.match(key)
    return match.group(1) if match else None


def hash_api_key(key: str) -> str:
    """SHA-256 hex digest of the key. Keys are 192-bit random, so a fast hash is sufficient."""
    return hashlib.sha256(key.encode()).hexdigest()


def verify_api_key(key: str, stored_hash: str) -> bool:
    """Constant-time comparison of a presented key against a stored hash."""
    return hmac.compare_digest(hash_api_key(key), stored_hash)


def issue_jwt(
    *,
    secret: str,
    issuer: str,
    audience: str,
    ttl_seconds: int,
    team_id: str,
    team_name: str,
    scopes: list[str],
    kid: str,
) -> tuple[str, int]:
    """Sign a short-lived HS256 access token. Returns (token, expires_in_seconds)."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "sub": team_id,
        "team": team_name,
        "scope": " ".join(sorted(scopes)),
        "kid": kid,
        "iat": now,
        "nbf": now,
        "exp": now + ttl_seconds,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, secret, algorithm="HS256"), ttl_seconds


def decode_jwt(token: str, *, secret: str, issuer: str, audience: str) -> dict[str, Any]:
    """Verify signature, expiry, issuer and audience. Raises jwt.PyJWTError on any failure."""
    claims: dict[str, Any] = jwt.decode(
        token,
        secret,
        algorithms=["HS256"],
        issuer=issuer,
        audience=audience,
        options={"require": ["exp", "iat", "sub", "scope", "kid"]},
    )
    return claims
