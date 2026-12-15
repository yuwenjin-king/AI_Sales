"""Security primitives: password hashing, CSP headers, brute-force throttle, and HMAC tokens."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import threading
from collections.abc import Sequence
from time import time
from typing import Any

import redis

log = logging.getLogger("sales.security")

# --- Password hashing (pure stdlib, 100% compatible with Werkzeug scrypt & pbkdf2 hashes) ---

_SALT_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def hash_password(password: str) -> str:
    """Hash a password using scrypt in the portable ``scrypt:N:r:p$salt$hex`` format."""
    salt = "".join(secrets.choice(_SALT_CHARS) for _ in range(16))
    n, r, p = 32768, 8, 1
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt.encode("utf-8"), n=n, r=r, p=p, maxmem=132 * n * r
    )
    return f"scrypt:{n}:{r}:{p}${salt}${digest.hex()}"


def verify_password(stored_hash: str, password: str) -> bool:
    """Verify a password against a stored scrypt or pbkdf2 hash in constant time."""
    if not stored_hash or stored_hash.count("$") < 2:
        return False
    method, salt, expected = stored_hash.split("$", 2)
    parts = method.split(":")
    try:
        if parts[0] == "scrypt" and len(parts) == 4:
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            actual = hashlib.scrypt(
                password.encode("utf-8"),
                salt=salt.encode("utf-8"),
                n=n,
                r=r,
                p=p,
                maxmem=max(132 * n * r, 32 * 1024 * 1024),
            ).hex()
            return hmac.compare_digest(actual, expected)
        if parts[0] == "pbkdf2" and len(parts) == 3:
            algo = parts[1]
            iterations = int(parts[2])
            actual = hashlib.pbkdf2_hmac(
                algo, password.encode("utf-8"), salt.encode("utf-8"), iterations
            ).hex()
            return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False
    return False


# Computed once at import time so unknown-email login checks equalize timing.
DUMMY_HASH = hash_password("timing-equaliser-not-a-password")


# --- HTTP Security Headers ---------------------------------------------------

CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        # Templates and React still use a few style attributes.
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "connect-src 'self'",
        "font-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)

DOCS_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
        "img-src 'self' data: https://fastapi.tiangolo.com",
        "frame-ancestors 'none'",
    ]
)


def security_headers(
    *, is_secure: bool, is_docs: bool = False, cache_static: bool = False
) -> list[tuple[bytes, bytes]]:
    headers: list[tuple[bytes, bytes]] = [
        (b"content-security-policy", (DOCS_CSP if is_docs else CSP).encode("ascii")),
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"same-origin"),
        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
        (b"cross-origin-opener-policy", b"same-origin"),
    ]
    if not cache_static:
        headers.append((b"cache-control", b"no-store"))
    if is_secure:
        headers.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
    return headers


# --- Brute-force Throttling --------------------------------------------------

LOGIN_WINDOW = 15 * 60


class Throttle:
    """Fixed-window failure counter shared through Redis, with an in-process fallback."""

    def __init__(self, cache: Any) -> None:
        self.cache = cache
        self.local: dict[str, tuple[int, float]] = {}
        self.lock = threading.Lock()

    @staticmethod
    def _key(bucket: str, subject: str, window: int) -> str:
        digest = hashlib.sha256(subject.encode("utf-8")).hexdigest()[:32]
        return f"sales:throttle:{bucket}:{digest}:{int(time() // window)}"

    def _get(self, key: str) -> int:
        if self.cache is not None:
            try:
                return int(self.cache.get(key) or 0)
            except redis.RedisError:
                log.warning("Redis 不可用，限流退回到进程内计数")
        with self.lock:
            return self.local.get(key, (0, 0.0))[0]

    def _incr(self, key: str, window: int) -> None:
        if self.cache is not None:
            try:
                self.cache.pipeline().incr(key).expire(key, window * 2).execute()
                return
            except redis.RedisError:
                log.warning("Redis 不可用，限流退回到进程内计数")
        with self.lock:
            now_ts = time()
            if len(self.local) > 10_000:
                self.local = {k: v for k, v in self.local.items() if v[1] > now_ts}
            count, _ = self.local.get(key, (0, 0.0))
            self.local[key] = (count + 1, now_ts + window * 2)

    def _delete(self, key: str) -> None:
        if self.cache is not None:
            with contextlib.suppress(redis.RedisError):
                self.cache.delete(key)
        with self.lock:
            self.local.pop(key, None)

    def blocked(self, rules: list[tuple[str, str, int, int]]) -> bool:
        return any(self._get(self._key(b, s, w)) >= limit for b, s, limit, w in rules)

    def hit(self, rules: list[tuple[str, str, int, int]]) -> None:
        for bucket, subject, _, window in rules:
            self._incr(self._key(bucket, subject, window), window)

    def reset(self, rules: list[tuple[str, str, int, int]]) -> None:
        for bucket, subject, _, window in rules:
            self._delete(self._key(bucket, subject, window))


def login_rules(email: str, ip: str) -> list[tuple[str, str, int, int]]:
    return [("login-email", email, 5, LOGIN_WINDOW), ("login-ip", ip or "unknown", 30, LOGIN_WINDOW)]


def register_rules(ip: str) -> list[tuple[str, str, int, int]]:
    return [("register-ip", ip or "unknown", 10, 60 * 60)]


# --- Signed Unsubscribe Tokens & Bounce Webhook Signatures -------------------


def _as_key_list(secret: bytes | str | Sequence[bytes | str]) -> list[bytes]:
    if isinstance(secret, (bytes, str)):
        secret = [secret]
    return [s.encode("utf-8") if isinstance(s, str) else s for s in secret]


def _unsub_key(secret: bytes | str) -> bytes:
    raw = secret.encode("utf-8") if isinstance(secret, str) else secret
    return hmac.digest(raw, b"sales-unsubscribe-v1", "sha256")


def make_unsubscribe_token(secret: bytes | str | Sequence[bytes | str], tenant_id: int, email: str) -> str:
    payload = json.dumps({"t": int(tenant_id), "e": email.strip().lower()}, separators=(",", ":")).encode(
        "utf-8"
    )
    encoded = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    signing = _as_key_list(secret)
    sig = (
        base64.urlsafe_b64encode(hmac.digest(_unsub_key(signing[0]), encoded.encode("ascii"), "sha256"))
        .rstrip(b"=")
        .decode("ascii")
    )
    return f"{encoded}.{sig}"


def verify_unsubscribe_token(
    secret: bytes | str | Sequence[bytes | str], token: str
) -> tuple[int, str] | None:
    if "." not in token or len(token) > 1024:
        return None
    encoded, provided_sig = token.split(".", 1)
    for key in _as_key_list(secret):
        expected_sig = (
            base64.urlsafe_b64encode(hmac.digest(_unsub_key(key), encoded.encode("ascii"), "sha256"))
            .rstrip(b"=")
            .decode("ascii")
        )
        if hmac.compare_digest(provided_sig, expected_sig):
            break
    else:
        return None
    try:
        pad = "=" * (-len(encoded) % 4)
        data = json.loads(base64.urlsafe_b64decode(encoded + pad).decode("utf-8"))
        tenant_id = int(data["t"])
        email = str(data["e"]).strip().lower()
        if tenant_id <= 0 or "@" not in email:
            return None
        return tenant_id, email
    except (ValueError, KeyError, TypeError):
        return None


def sign_webhook(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify_webhook_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not secret or not signature:
        return False
    cleaned = signature.strip()
    if cleaned.startswith("sha256="):
        cleaned = cleaned[7:]
    expected = sign_webhook(secret, body)
    return hmac.compare_digest(cleaned.lower(), expected.lower())
