"""Enterprise integrations: Bearer API tokens and SSRF-safe HMAC-signed outbound webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import secrets
import socket
import ssl
import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import Engine, delete, func, insert, select, update
from sqlalchemy.engine import Connection

from ai_sales.config import Settings
from ai_sales.core.errors import BadRequestError, ConflictError, NotFoundError
from ai_sales.core.security import sign_webhook
from ai_sales.core.time import format_local, utc_now
from ai_sales.db import apply_for_update, bypass_rls, set_rls_tenant
from ai_sales.db.tables import api_token, webhook_attempt, webhook_delivery, webhook_endpoint

log = logging.getLogger("sales.integrations")

ALLOWED_SCOPES = ("read", "write")
WEBHOOK_EVENTS = ("task.approved", "deal.updated", "customer.unsubscribed")
_BLOCKED_HOST_SUFFIXES = ("localhost", ".localhost", ".local", ".internal", ".home.arpa")

# Exponential retry backoff for webhook deliveries claimed by the background worker.
RETRY_DELAYS_SECONDS = (60, 300, 1800, 7200, 21600)
MAX_PAYLOAD_CHARS = 16_000


# --- API Tokens --------------------------------------------------------------


def list_api_tokens(conn: Connection, tenant_id: int, tz_name: str | None = None) -> list[dict[str, Any]]:
    rows = (
        conn.execute(
            select(
                api_token.c.id,
                api_token.c.name,
                api_token.c.prefix,
                api_token.c.scopes,
                api_token.c.last_used_at,
                api_token.c.revoked_at,
                api_token.c.created_at,
            )
            .where(api_token.c.tenant_id == tenant_id)
            .order_by(api_token.c.id.desc())
        )
        .mappings()
        .all()
    )
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "prefix": r["prefix"],
            "scopes": [s for s in str(r["scopes"]).split(",") if s],
            "active": r["revoked_at"] is None,
            "last_used_at": format_local(r["last_used_at"], tz_name),
            "revoked_at": format_local(r["revoked_at"], tz_name),
            "created_at": format_local(r["created_at"], tz_name),
        }
        for r in rows
    ]


def create_api_token(
    conn: Connection,
    tenant_id: int,
    member_id: int,
    name: str,
    scopes: list[str],
    tz_name: str | None = None,
) -> tuple[dict[str, Any], str]:
    clean_name = name.strip()
    if not 1 <= len(clean_name) <= 80:
        raise BadRequestError("Token 名称长度需在 1 至 80 个字符之间")
    clean_scopes = [s for s in dict.fromkeys(s.strip() for s in scopes) if s in ALLOWED_SCOPES]
    if not clean_scopes:
        raise BadRequestError("至少需要选择 read 或 write 权限范围")

    active_count = int(
        conn.execute(
            select(func.count())
            .select_from(api_token)
            .where(api_token.c.tenant_id == tenant_id, api_token.c.revoked_at.is_(None))
        ).scalar()
        or 0
    )
    if active_count >= 20:
        raise ConflictError("单个企业最多保留 20 个有效 API Token，请先吊销不再使用的凭据")

    plaintext = "ais_" + secrets.token_hex(24)
    prefix = plaintext[:12]
    token_hash = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
    now = utc_now()
    tid = int(
        conn.execute(
            insert(api_token)
            .values(
                tenant_id=tenant_id,
                member_id=member_id,
                name=clean_name,
                prefix=prefix,
                token_hash=token_hash,
                scopes=",".join(clean_scopes),
                created_at=now,
            )
            .returning(api_token.c.id)
        ).scalar_one()
    )
    meta = {
        "id": tid,
        "name": clean_name,
        "prefix": prefix,
        "scopes": clean_scopes,
        "active": True,
        "last_used_at": None,
        "revoked_at": None,
        "created_at": format_local(now, tz_name),
    }
    return meta, plaintext


def revoke_api_token(conn: Connection, tenant_id: int, token_id: int) -> None:
    result = conn.execute(
        update(api_token)
        .where(
            api_token.c.tenant_id == tenant_id,
            api_token.c.id == token_id,
            api_token.c.revoked_at.is_(None),
        )
        .values(revoked_at=utc_now())
    )
    if not result.rowcount:
        raise NotFoundError("API Token 不存在或已吊销")


# --- SSRF-Safe Outbound Webhooks ---------------------------------------------


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_webhook_url(raw_url: str, *, check_dns: bool = False) -> str:
    url = raw_url.strip()
    if not url or len(url) > 512:
        raise BadRequestError("请输入有效的 HTTPS Webhook 地址（最多 512 字符）")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise BadRequestError("Webhook 仅支持不含认证信息的 HTTPS 地址")
    host = parsed.hostname.lower()
    if any(host == suffix.lstrip(".") or host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES):
        raise BadRequestError("禁止指向本机或内网域名")
    if _is_forbidden_ip(host):
        raise BadRequestError("禁止指向私有、回环或云元数据 IP 地址")
    if check_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, proto=socket.IPPROTO_TCP)
            for info in infos:
                if _is_forbidden_ip(str(info[4][0])):
                    raise BadRequestError("Webhook 目标地址解析为受限内网 IP")
        except socket.gaierror:
            pass
    return url


def _webhook_ciphers(tenant_id: int, url: str, keys: list[bytes]) -> MultiFernet:
    """Scope-bound MultiFernet over the master key hierarchy (current key encrypts)."""
    scope = json.dumps(["sales-webhook-v1", tenant_id, url]).encode("utf-8")
    return MultiFernet([Fernet(base64.urlsafe_b64encode(hmac.digest(k, scope, "sha256"))) for k in keys])


def list_webhooks(conn: Connection, tenant_id: int, tz_name: str | None = None) -> list[dict[str, Any]]:
    rows = (
        conn.execute(
            select(webhook_endpoint)
            .where(webhook_endpoint.c.tenant_id == tenant_id)
            .order_by(webhook_endpoint.c.id.desc())
        )
        .mappings()
        .all()
    )
    return [
        {
            "id": r["id"],
            "url": r["url"],
            "events": [e for e in str(r["events"]).split(",") if e],
            "enabled": bool(r["enabled"]),
            "last_status": r["last_status"],
            "last_error": r["last_error"],
            "created_at": format_local(r["created_at"], tz_name),
        }
        for r in rows
    ]


def create_webhook(
    conn: Connection,
    tenant_id: int,
    url: str,
    events: list[str],
    keys: list[bytes],
    tz_name: str | None = None,
) -> tuple[dict[str, Any], str]:
    clean_url = validate_webhook_url(url)
    clean_events = [e for e in dict.fromkeys(e.strip() for e in events) if e in WEBHOOK_EVENTS]
    if not clean_events:
        raise BadRequestError("请至少选择一个订阅事件")

    count = int(
        conn.execute(
            select(func.count())
            .select_from(webhook_endpoint)
            .where(webhook_endpoint.c.tenant_id == tenant_id)
        ).scalar()
        or 0
    )
    if count >= 10:
        raise ConflictError("单个企业最多配置 10 个 Webhook 端点")

    signing_secret = "whsec_" + secrets.token_hex(24)
    encrypted = (
        _webhook_ciphers(tenant_id, clean_url, keys).encrypt(signing_secret.encode("utf-8")).decode("ascii")
    )
    secret_hash = hashlib.sha256(signing_secret.encode("utf-8")).hexdigest()
    now = utc_now()
    wid = int(
        conn.execute(
            insert(webhook_endpoint)
            .values(
                tenant_id=tenant_id,
                url=clean_url,
                events=",".join(clean_events),
                secret_hash=secret_hash,
                signing_secret=encrypted,
                enabled=1,
                created_at=now,
            )
            .returning(webhook_endpoint.c.id)
        ).scalar_one()
    )
    item = {
        "id": wid,
        "url": clean_url,
        "events": clean_events,
        "enabled": True,
        "last_status": None,
        "last_error": "",
        "created_at": format_local(now, tz_name),
    }
    return item, signing_secret


def toggle_webhook(conn: Connection, tenant_id: int, wid: int) -> bool:
    row = (
        conn.execute(
            select(webhook_endpoint.c.enabled).where(
                webhook_endpoint.c.tenant_id == tenant_id,
                webhook_endpoint.c.id == wid,
            )
        )
        .mappings()
        .first()
    )
    if not row:
        raise NotFoundError()
    new_val = 1 - int(row["enabled"])
    conn.execute(
        update(webhook_endpoint)
        .where(webhook_endpoint.c.tenant_id == tenant_id, webhook_endpoint.c.id == wid)
        .values(enabled=new_val)
    )
    return bool(new_val)


def delete_webhook(conn: Connection, tenant_id: int, wid: int) -> None:
    res = conn.execute(
        delete(webhook_endpoint).where(
            webhook_endpoint.c.tenant_id == tenant_id,
            webhook_endpoint.c.id == wid,
        )
    )
    if not res.rowcount:
        raise NotFoundError()


def _post_webhook_pinned(url: str, body: bytes, headers: dict[str, str]) -> int:
    """POST over TLS to a single pre-resolved public IP (anti DNS-rebinding).

    DNS is resolved exactly once; the connection targets that IP while the TLS
    handshake still verifies the certificate against the original hostname, so
    the address cannot be swapped between validation and send.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        raise BadRequestError("Webhook 地址无效")
    port = parsed.port or 443
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    candidates = list(dict.fromkeys(str(info[4][0]) for info in infos))
    for ip in candidates:
        if _is_forbidden_ip(ip):
            raise BadRequestError("Webhook 目标地址解析为受限内网 IP")
    target = candidates[0]
    raw = socket.create_connection((target, port), timeout=3)
    try:
        raw.settimeout(8)
        context = ssl.create_default_context()
        with context.wrap_socket(raw, server_hostname=host) as tls_sock:
            conn = http.client.HTTPSConnection(host, port)
            conn.sock = tls_sock
            try:
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                conn.request("POST", path, body=body, headers=headers)
                response = conn.getresponse()
                response.read()
                return int(response.status)
            finally:
                conn.close()
    finally:
        raw.close()


def _build_delivery_body(
    event_name: str,
    tenant_id: int,
    payload: dict[str, Any],
    *,
    event_id: str | None = None,
    timestamp: str | None = None,
) -> bytes:
    return json.dumps(
        {
            "id": event_id or uuid.uuid4().hex,
            "event": event_name,
            "tenant_id": tenant_id,
            "timestamp": timestamp or utc_now().isoformat(timespec="seconds"),
            "data": payload,
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _attempt_delivery(
    keys: list[bytes],
    row: dict[str, Any],
    event_name: str,
    payload: dict[str, Any],
    *,
    event_id: str | None = None,
    attempt_id: str | None = None,
) -> tuple[int | None, str]:
    """Send one signed webhook POST; returns ``(status_code, error)``.

    Retries reuse ``event_id`` (also the body ``id``) while each attempt gets an
    independent ``attempt_id`` so downstream receivers can deduplicate the event
    yet audit every delivery attempt.
    """
    tenant_id = int(row["tenant_id"])
    url = str(row["url"])
    resolved_event_id = event_id or str(row.get("event_id") or "") or uuid.uuid4().hex
    resolved_attempt_id = attempt_id or uuid.uuid4().hex
    try:
        signing_secret = (
            _webhook_ciphers(tenant_id, url, keys)
            .decrypt(str(row["signing_secret"]).encode("ascii"))
            .decode("utf-8")
        )
        body = _build_delivery_body(
            event_name, tenant_id, payload, event_id=resolved_event_id
        )
        headers = {
            "Content-Type": "application/json",
            "X-AISales-Event": event_name,
            "X-AISales-Event-Id": resolved_event_id,
            "X-AISales-Delivery": resolved_attempt_id,
            "X-AISales-Attempt-Id": resolved_attempt_id,
            "X-AISales-Signature": "sha256=" + sign_webhook(signing_secret, body),
        }
        status_code = _post_webhook_pinned(url, body, headers)
        if not 200 <= status_code < 300:
            return status_code, f"HTTP {status_code}"
        return status_code, ""
    except (InvalidToken, BadRequestError, OSError, http.client.HTTPException, ValueError) as exc:
        return None, str(exc)[:250]


def _record_endpoint_status(
    engine: Engine, tenant_id: int, wid: int, status_code: int | None, error_msg: str
) -> None:
    try:
        with engine.begin() as conn:
            set_rls_tenant(conn, tenant_id)
            conn.execute(
                update(webhook_endpoint)
                .where(webhook_endpoint.c.tenant_id == tenant_id, webhook_endpoint.c.id == wid)
                .values(last_status=status_code, last_error=error_msg)
            )
    except Exception:
        log.exception("更新 Webhook 投递状态失败 id=%s", wid)


def _finalize_queue_row(
    engine: Engine,
    delivery_row: dict[str, Any],
    status_code: int | None,
    error_msg: str,
    *,
    attempt_id: str | None = None,
) -> dict[str, Any]:
    """Persist the outcome of one attempt: delivered, retryable, or dead."""
    now = utc_now()
    attempts = int(delivery_row["attempts"]) + 1
    delivered = status_code is not None and 200 <= status_code < 300
    if delivered:
        new_status, next_attempt = "delivered", now
    elif attempts >= int(delivery_row["max_attempts"]):
        new_status, next_attempt = "dead", now
    else:
        delay = RETRY_DELAYS_SECONDS[min(attempts, len(RETRY_DELAYS_SECONDS)) - 1]
        new_status, next_attempt = "pending", now + timedelta(seconds=delay)
    resolved_attempt_id = attempt_id or uuid.uuid4().hex
    with engine.begin() as conn, bypass_rls(conn):
        conn.execute(
            update(webhook_delivery)
            .where(
                webhook_delivery.c.id == int(delivery_row["id"]),
                webhook_delivery.c.status == "sending",
            )
            .values(
                status=new_status,
                attempts=attempts,
                last_status=status_code,
                last_error=error_msg,
                last_attempt_id=resolved_attempt_id,
                next_attempt_at=next_attempt,
                updated_at=now,
            )
        )
        conn.execute(
            insert(webhook_attempt).values(
                tenant_id=int(delivery_row["tenant_id"]),
                delivery_id=int(delivery_row["id"]),
                attempt_id=resolved_attempt_id,
                status_code=status_code,
                error=error_msg[:255],
                attempted_at=now,
            )
        )
    _record_endpoint_status(
        engine, int(delivery_row["tenant_id"]), int(delivery_row["endpoint_id"]), status_code, error_msg
    )
    return {
        "ok": delivered,
        "status": status_code,
        "error": error_msg,
        "attempt_id": resolved_attempt_id,
        "event_id": str(delivery_row.get("event_id") or ""),
    }


def _claim_pending_webhook(engine: Engine) -> tuple[dict[str, Any] | None, bool]:
    """Claim one due webhook delivery row (``FOR UPDATE SKIP LOCKED`` on PostgreSQL)."""
    with engine.begin() as conn, bypass_rls(conn):
        now = utc_now()
        conn.execute(
            update(webhook_delivery)
            .where(
                webhook_delivery.c.status == "sending",
                webhook_delivery.c.updated_at < now - timedelta(minutes=5),
            )
            .values(status="pending", updated_at=now)
        )
        claim_stmt = (
            select(webhook_delivery.c.id)
            .where(webhook_delivery.c.status == "pending", webhook_delivery.c.next_attempt_at <= now)
            .order_by(webhook_delivery.c.id)
            .limit(1)
        )
        claim_stmt = apply_for_update(claim_stmt, conn, skip_locked=True)
        claimed = conn.execute(claim_stmt).scalar()
        if claimed is None:
            return None, False
        row = (
            conn.execute(
                select(
                    webhook_delivery,
                    webhook_endpoint.c.url,
                    webhook_endpoint.c.signing_secret,
                    webhook_endpoint.c.enabled,
                )
                .select_from(
                    webhook_delivery.join(
                        webhook_endpoint, webhook_endpoint.c.id == webhook_delivery.c.endpoint_id
                    )
                )
                .where(webhook_delivery.c.id == claimed)
            )
            .mappings()
            .first()
        )
        if not row or not row["enabled"]:
            conn.execute(
                update(webhook_delivery)
                .where(webhook_delivery.c.id == claimed, webhook_delivery.c.status == "pending")
                .values(status="cancelled", last_error="端点已删除或停用", updated_at=now)
            )
            return None, True
        conn.execute(
            update(webhook_delivery)
            .where(webhook_delivery.c.id == claimed, webhook_delivery.c.status == "pending")
            .values(status="sending", updated_at=now)
        )
    return dict(row), True


def deliver_pending_webhooks(engine: Engine, keys: list[bytes], *, limit: int = 20) -> bool:
    """Drain due webhook deliveries; returns True if any work was found."""
    did_work = False
    for _ in range(limit):
        row, claimed = _claim_pending_webhook(engine)
        if not claimed:
            break
        did_work = True
        if row is None:
            continue
        attempt_id = uuid.uuid4().hex
        event_id = str(row.get("event_id") or "") or f"legacy-{row['id']}"
        status_code, error_msg = _attempt_delivery(
            keys,
            row,
            str(row["event"]),
            json.loads(str(row["payload"])),
            event_id=event_id,
            attempt_id=attempt_id,
        )
        _finalize_queue_row(engine, row, status_code, error_msg, attempt_id=attempt_id)
    return did_work


def _enqueue_event_conn(
    conn: Connection,
    tenant_id: int,
    event_name: str,
    payload: dict[str, Any],
    *,
    event_id: str | None = None,
) -> tuple[list[tuple[int, dict[str, Any]]], str]:
    """Insert durable webhook deliveries in the caller's transaction/connection.

    Returns ``(inserted_rows, event_id)``. No network I/O is performed here, so
    an outer transaction rollback removes every outbound event atomically with
    the business state change.
    """
    set_rls_tenant(conn, tenant_id)
    rows = (
        conn.execute(
            select(webhook_endpoint).where(
                webhook_endpoint.c.tenant_id == tenant_id,
                webhook_endpoint.c.enabled == 1,
            )
        )
        .mappings()
        .all()
    )
    targets = [dict(r) for r in rows if event_name in {e.strip() for e in str(r["events"]).split(",")}]
    if not targets:
        return [], event_id or uuid.uuid4().hex

    serialized = json.dumps(payload, ensure_ascii=False)
    if len(serialized) > MAX_PAYLOAD_CHARS:
        log.warning("Webhook 载荷过长已截断拒绝 tenant=%s event=%s", tenant_id, event_name)
        return [], event_id or uuid.uuid4().hex
    resolved_event_id = event_id or uuid.uuid4().hex
    now = utc_now()
    inserted: list[tuple[int, dict[str, Any]]] = []
    for target in targets:
        delivery_id = int(
            conn.execute(
                insert(webhook_delivery)
                .values(
                    tenant_id=tenant_id,
                    endpoint_id=int(target["id"]),
                    event=event_name,
                    event_id=resolved_event_id,
                    payload=serialized,
                    status="pending",
                    next_attempt_at=now,
                    created_at=now,
                    updated_at=now,
                )
                .returning(webhook_delivery.c.id)
            ).scalar_one()
        )
        inserted.append((delivery_id, target))
    return inserted, resolved_event_id


def enqueue_event(
    conn: Connection,
    tenant_id: int,
    event_name: str,
    payload: dict[str, Any],
    *,
    event_id: str | None = None,
) -> list[int]:
    """Transactionally enqueue outbound webhook rows; caller commits/rolls back."""
    inserted, _ = _enqueue_event_conn(conn, tenant_id, event_name, payload, event_id=event_id)
    return [delivery_id for delivery_id, _ in inserted]


def dispatch_event(
    engine: Engine,
    keys: list[bytes],
    tenant_id: int,
    event_name: str,
    payload: dict[str, Any],
    *,
    sync: bool = False,
) -> list[dict[str, Any]]:
    """Enqueue durable webhook deliveries for all enabled endpoints subscribed to ``event_name``.

    The rows survive restarts and are drained by the background worker with
    bounded exponential retries. ``sync=True`` (test button / tests) also
    performs the HTTP attempt immediately and returns per-endpoint results.
    """
    with engine.begin() as conn:
        inserted, event_id = _enqueue_event_conn(conn, tenant_id, event_name, payload)
    if not inserted:
        return []

    if not sync:
        return []

    results: list[dict[str, Any]] = []
    for delivery_id, target in inserted:
        # Claim the fresh row (pending -> sending) so the finalize update applies
        # and a concurrently running worker cannot also pick it up.
        with engine.begin() as conn, bypass_rls(conn):
            claimed = conn.execute(
                update(webhook_delivery)
                .where(webhook_delivery.c.id == delivery_id, webhook_delivery.c.status == "pending")
                .values(status="sending", updated_at=utc_now())
            ).rowcount
        if not claimed:
            continue
        queue_row = {
            "id": delivery_id,
            "tenant_id": tenant_id,
            "endpoint_id": int(target["id"]),
            "attempts": 0,
            "max_attempts": 1,
            "event_id": event_id,
        }
        attempt_id = uuid.uuid4().hex
        status_code, error_msg = _attempt_delivery(
            keys, target, event_name, payload, event_id=event_id, attempt_id=attempt_id
        )
        results.append(
            _finalize_queue_row(engine, queue_row, status_code, error_msg, attempt_id=attempt_id)
        )
    return results


def test_webhook_endpoint(
    engine: Engine,
    keys: list[bytes],
    tenant_id: int,
    wid: int,
) -> dict[str, Any]:
    with engine.connect() as conn:
        set_rls_tenant(conn, tenant_id)
        row = (
            conn.execute(
                select(webhook_endpoint).where(
                    webhook_endpoint.c.tenant_id == tenant_id,
                    webhook_endpoint.c.id == wid,
                )
            )
            .mappings()
            .first()
        )
    if not row:
        raise NotFoundError()
    status_code, error_msg = _attempt_delivery(keys, dict(row), "webhook.ping", {"ping": True})
    _record_endpoint_status(engine, tenant_id, wid, status_code, error_msg)
    return {
        "ok": status_code is not None and 200 <= status_code < 300,
        "status": status_code,
        "error": error_msg,
    }


def rotate_webhook_secrets(
    conn: Connection,
    *,
    settings: Settings | None = None,
) -> tuple[list[int], list[int]]:
    """Re-encrypt every stored webhook signing secret with the active ``SALES_ENC_KEY``."""
    from ai_sales.core.keys import master_keys

    keys = master_keys(settings)
    if not keys:
        raise ValueError("请先在部署环境设置固定的 SALES_ENC_KEY。")
    rotated: list[int] = []
    failed: list[int] = []
    with bypass_rls(conn):
        rows = conn.execute(select(webhook_endpoint).order_by(webhook_endpoint.c.id)).mappings().all()
        for row in rows:
            wid = int(row["id"])
            try:
                cipher = _webhook_ciphers(int(row["tenant_id"]), str(row["url"]), keys)
                token = cipher.rotate(str(row["signing_secret"]).encode("ascii")).decode("ascii")
            except (InvalidToken, ValueError, TypeError):
                failed.append(wid)
                continue
            conn.execute(
                update(webhook_endpoint).where(webhook_endpoint.c.id == wid).values(signing_secret=token)
            )
            rotated.append(wid)
    return rotated, failed
