"""Tenant-owned Chat Completions connection with MultiFernet encryption & key rotation.

Keys are bound via HMAC derivation to ``(tenant_id, base_url, model_ids)`` and
never leave the server on reads.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import re
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import select, update
from sqlalchemy.engine import Connection

from ai_sales.config import Settings, load_settings
from ai_sales.db import bypass_rls, upsert
from ai_sales.db.tables import model_connection

_BASE_RE = re.compile(
    r"https://(?:(?:[a-z0-9-]{1,63}\.cn-beijing\.maas|dashscope)\.aliyuncs\.com/compatible-mode|api\.openai\.com)/v1"
)
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_KEY_RE = re.compile(r"[!-~]{1,512}")


def normalize_base(value: str) -> str:
    base = value.strip().rstrip("/").removesuffix("/chat/completions")
    if not _BASE_RE.fullmatch(base):
        raise ValueError("请填写阿里云北京 MaaS、百炼或 OpenAI 的 HTTPS Base URL，地址以 /v1 结尾。")
    return base


def validate_models(values: list[str]) -> list[str]:
    names = list(dict.fromkeys(name.strip() for name in values if name.strip()))
    if not 1 <= len(names) <= 10 or any(not _MODEL_RE.fullmatch(name) for name in names):
        raise ValueError("请填写 1 至 10 个有效的模型 ID，每行一个。")
    return names


def validate_key(key: str) -> str:
    if not _KEY_RE.fullmatch(key):
        raise ValueError("请重新输入有效的 API Key。")
    return key


def get_connection(conn: Connection, tenant_id: int) -> dict[str, Any] | None:
    if tenant_id <= 0:
        return None
    row = (
        conn.execute(select(model_connection).where(model_connection.c.tenant_id == tenant_id))
        .mappings()
        .first()
    )
    return dict(row) if row else None


def saved_ids(conn: Connection, tenant_id: int) -> list[str]:
    row = get_connection(conn, tenant_id)
    return json.loads(row["model_ids"]) if row else []


def _sqlite_path(db_url: str) -> Path | None:
    if db_url.startswith("sqlite:///"):
        raw = db_url[len("sqlite:///") :]
        if raw and raw != ":memory:":
            return Path(raw)
    return None


def _local_key(db_url: str, *, create: bool) -> bytes | None:
    db_path = _sqlite_path(db_url)
    if db_path is None:
        return None
    path = db_path.with_suffix(".model.key")
    if not create:
        return path.read_bytes() if path.exists() else None
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        key = path.read_bytes()
        if len(key) != 32:
            raise ValueError("本机模型加密密钥不可用。") from None
        return key
    with os.fdopen(fd, "wb") as handle:
        key = os.urandom(32)
        handle.write(key)
        return key


def _master_keys(
    *,
    db_url: str,
    settings: Settings | None = None,
    testing: bool = False,
    test_key: bytes | None = None,
) -> list[bytes]:
    """Current encryption key first, followed by retired keys accepted for decryption.

    Reads ``SALES_ENC_KEY`` / ``SALES_ENC_KEYS_PREVIOUS`` / ``SALES_SECRET`` fresh
    from environment so key rotation and test monkeypatching take effect immediately.
    """
    env = load_settings() if settings is None else load_settings()
    configured = [k.encode("utf-8") for k in env.encryption_keys]
    if testing and not configured and test_key is not None:
        return [test_key]

    keys: list[bytes] = list(configured)
    legacy = env.secret.encode("utf-8")
    if legacy and legacy not in keys:
        keys.append(legacy)

    if not db_url.startswith(("postgresql://", "postgres://")):
        local = _local_key(db_url, create=not keys)
        if local and local not in keys:
            keys.append(local)

    if not keys:
        raise ValueError("请先在部署环境设置固定的 SALES_ENC_KEY。")
    if env.is_production and not configured:
        raise ValueError("生产环境必须设置 SALES_ENC_KEY。")
    return keys


def _cipher(
    tenant_id: int,
    base: str,
    ids: list[str],
    *,
    db_url: str,
    settings: Settings | None = None,
    testing: bool = False,
    test_key: bytes | None = None,
) -> MultiFernet:
    scope = json.dumps(["sales-model-v1", tenant_id, base, ids]).encode("utf-8")
    keys = _master_keys(db_url=db_url, settings=settings, testing=testing, test_key=test_key)
    return MultiFernet([Fernet(base64.urlsafe_b64encode(hmac.digest(k, scope, "sha256"))) for k in keys])


def save_connection(
    conn: Connection,
    tenant_id: int,
    base: str,
    ids: list[str],
    key: str,
    *,
    db_url: str,
    settings: Settings | None = None,
    testing: bool = False,
    test_key: bytes | None = None,
) -> None:
    token = (
        _cipher(tenant_id, base, ids, db_url=db_url, settings=settings, testing=testing, test_key=test_key)
        .encrypt(key.encode("utf-8"))
        .decode("ascii")
    )
    conn.execute(
        upsert(
            conn,
            model_connection,
            {
                "tenant_id": tenant_id,
                "base_url": base,
                "model_ids": json.dumps(ids),
                "encrypted_key": token,
            },
            index_elements=["tenant_id"],
            update_cols=["base_url", "model_ids", "encrypted_key"],
        )
    )


def credentials(
    conn: Connection,
    tenant_id: int,
    name: str,
    *,
    db_url: str,
    settings: Settings | None = None,
    testing: bool = False,
    test_key: bytes | None = None,
) -> tuple[str, str, str]:
    row = get_connection(conn, tenant_id)
    ids = json.loads(row["model_ids"]) if row else []
    if not row or name not in ids:
        raise ValueError("该模型未配置。")
    base = normalize_base(row["base_url"])
    try:
        key = (
            _cipher(
                tenant_id, base, ids, db_url=db_url, settings=settings, testing=testing, test_key=test_key
            )
            .decrypt(row["encrypted_key"].encode("ascii"))
            .decode("utf-8")
        )
    except (InvalidToken, OSError) as exc:
        raise ValueError("无法解密，请管理员重新保存 API Key。") from exc
    return base + "/chat/completions", name, key


def rotate_all(
    conn: Connection,
    *,
    db_url: str,
    settings: Settings | None = None,
    testing: bool = False,
    test_key: bytes | None = None,
) -> tuple[list[int], list[int]]:
    """Re-encrypt every stored credential with the active ``SALES_ENC_KEY``."""
    rotated: list[int] = []
    failed: list[int] = []
    with bypass_rls(conn):
        rows = conn.execute(select(model_connection).order_by(model_connection.c.tenant_id)).mappings().all()
        for row in rows:
            tid = int(row["tenant_id"])
            try:
                cipher = _cipher(
                    tid,
                    normalize_base(row["base_url"]),
                    json.loads(row["model_ids"]),
                    db_url=db_url,
                    settings=settings,
                    testing=testing,
                    test_key=test_key,
                )
                token = cipher.rotate(row["encrypted_key"].encode("ascii")).decode("ascii")
            except (InvalidToken, ValueError):
                failed.append(tid)
                continue
            conn.execute(
                update(model_connection)
                .where(model_connection.c.tenant_id == tid)
                .values(encrypted_key=token)
            )
            rotated.append(tid)
    return rotated, failed
