"""Encryption key hierarchy shared by model connections, webhooks, and unsubscribe tokens.

Resolution order for every derived key:
1. ``SALES_ENC_KEY`` (current)
2. ``SALES_ENC_KEYS_PREVIOUS`` (retired, still accepted for decrypt/verify)
3. ``SALES_SECRET`` (legacy fallback for data written before key separation)

New values are always written with the first key; older values decrypt/verify via
``MultiFernet`` / multi-key HMAC until a rotation CLI re-encrypts them. Session
cookie signing continues to use ``SALES_SECRET`` alone, so rotating the session
secret no longer invalidates stored webhook secrets or in-flight unsubscribe links.
"""

from __future__ import annotations

from ai_sales.config import Settings


def master_keys(settings: Settings | None = None) -> list[bytes]:
    """Return the ordered master key list (current first, legacy last).

    Returns an empty list when no key material is configured (local development
    without env vars); callers decide their own fallback in that case.
    """
    cfg = settings
    if cfg is None:
        from ai_sales.config import load_settings

        cfg = load_settings()
    keys = [k.encode("utf-8") for k in cfg.encryption_keys]
    legacy = cfg.secret.encode("utf-8") if cfg.secret else b""
    if legacy and legacy not in keys:
        keys.append(legacy)
    return keys


def unsubscribe_keys(settings: Settings, *, fallback: bytes | str = b"") -> list[bytes]:
    """Signing keys for RFC 8058 one-click unsubscribe tokens.

    ``fallback`` is the caller's session secret, used only when no env key is
    configured (development mode), preserving links signed by the same process.
    """
    keys = master_keys(settings)
    if keys:
        return keys
    if isinstance(fallback, str):
        fallback = fallback.encode("utf-8")
    if not fallback:
        return [b"dev-unsubscribe-key"]
    return [fallback]
