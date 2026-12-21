"""Isolated data recovery drill: backup, restore, and verify critical business tables.

This service deliberately does not start the web app, workers, SMTP or model
gateway. A drill copies the database into an isolated backup file (SQLite
online backup API or PostgreSQL ``pg_dump``) and restores it into a separate
location before comparing canonical digests of customers, approvals, delivery
state, unsubscribe suppression, knowledge, feedback, snapshots and audit log.
It is a repeatable local recovery drill, not a claim of production WAL RPO/RTO.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sqlite3
import subprocess
import time
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import MetaData, create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from ai_sales.db import bypass_rls
from ai_sales.db.tables import metadata as app_metadata

CRITICAL_TABLES: tuple[str, ...] = (
    "workspace",
    "member",
    "customer",
    "task",
    "message",
    "delivery",
    "unsubscribe",
    "audit_log",
    "article",
    "flow",
    "branch_rule",
    "agent_run",
    "agent_feedback",
    "draft_snapshot",
    "outbound_policy",
    "outbound_quota",
)


def _canonical(value: Any) -> Any:
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value


def _table_digest(conn: Any, metadata: MetaData) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name in CRITICAL_TABLES:
        table = metadata.tables.get(name)
        if table is None:
            result[name] = {"rows": 0, "sha256": hashlib.sha256(b"").hexdigest()}
            continue
        pk = list(table.primary_key.columns)
        stmt = select(table).order_by(*pk) if pk else select(table)
        digest = hashlib.sha256()
        count = 0
        for row in conn.execute(stmt).mappings():
            digest.update(
                json.dumps(
                    {col.name: _canonical(row[col]) for col in table.columns},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            digest.update(b"\n")
            count += 1
        result[name] = {"rows": count, "sha256": digest.hexdigest()}
    return result


def _sqlite_path(url: str) -> Path | None:
    parsed = make_url(url)
    if not parsed.drivername.startswith("sqlite"):
        return None
    database = parsed.database or ""
    if not database or database == ":memory:":
        raise ValueError("恢复演练需要文件型 SQLite 数据库")
    return Path(database)


def _digest_url(url: str) -> dict[str, dict[str, Any]]:
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as conn:
            if engine.dialect.name == "postgresql":
                with bypass_rls(conn):
                    return _table_digest(conn, app_metadata)
            return _table_digest(conn, app_metadata)
    finally:
        engine.dispose()


def backup_sqlite(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    src = sqlite3.connect(str(source))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def restore_sqlite(backup: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    src = sqlite3.connect(str(backup))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    with sqlite3.connect(str(target)) as verify:
        row = verify.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise RuntimeError("恢复后的数据库完整性校验失败")


def _postgres_backup(source_url: str, backup_file: Path) -> None:
    pg_dump = shutil.which("pg_dump")
    if not pg_dump:
        raise RuntimeError("PostgreSQL 恢复演练需要 pg_dump 可用")
    subprocess.run(
        [
            pg_dump,
            "--format=custom",
            "--no-owner",
            "--no-acl",
            f"--file={backup_file}",
            f"--dbname={source_url}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _postgres_restore(source_url: str, backup_file: Path, restore_url: str) -> None:
    pg_restore = shutil.which("pg_restore")
    if not pg_restore:
        raise RuntimeError("PostgreSQL 恢复演练需要 pg_restore 可用")
    if make_url(restore_url) == make_url(source_url):
        raise ValueError("恢复目标必须与源库隔离")
    subprocess.run(
        [
            pg_restore,
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-acl",
            f"--dbname={restore_url}",
            str(backup_file),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )


def run_recovery_drill(
    database_url: str,
    workdir: str | Path,
    *,
    restore_url: str | None = None,
    backup_name: str = "recovery-backup.sqlite3",
    restore_name: str = "recovery-restored.sqlite3",
) -> dict[str, Any]:
    """Back up, restore into isolation, and verify critical table digests."""
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    workdir_path = Path(workdir)
    workdir_path.mkdir(parents=True, exist_ok=True)
    source = _sqlite_path(database_url)
    dialect = "sqlite" if source is not None else make_url(database_url).get_backend_name()

    if source is not None:
        if not source.exists():
            raise FileNotFoundError(f"源数据库不存在: {source}")
        before = _digest_url(database_url)
        backup_file = workdir_path / backup_name
        restore_file = workdir_path / restore_name
        t0 = time.perf_counter()
        backup_sqlite(source, backup_file)
        backup_ms = round((time.perf_counter() - t0) * 1000, 2)
        t1 = time.perf_counter()
        restore_sqlite(backup_file, restore_file)
        restore_ms = round((time.perf_counter() - t1) * 1000, 2)
        after = _digest_url(f"sqlite:///{restore_file}")
        restored_flow_live = _sqlite_live_tenants(restore_file)
        scope = "isolated_sqlite_file_restore"
        backup_bytes = backup_file.stat().st_size
    else:
        if dialect != "postgresql":
            raise ValueError(f"不支持的数据库类型: {dialect}")
        if not restore_url:
            raise ValueError("PostgreSQL 恢复演练需要提供隔离的恢复目标 restore_url")
        before = _digest_url(database_url)
        backup_file = workdir_path / "recovery-backup.dump"
        t0 = time.perf_counter()
        _postgres_backup(database_url, backup_file)
        backup_ms = round((time.perf_counter() - t0) * 1000, 2)
        t1 = time.perf_counter()
        _postgres_restore(database_url, backup_file, restore_url)
        restore_ms = round((time.perf_counter() - t1) * 1000, 2)
        after = _digest_url(restore_url)
        restored_flow_live = _postgres_live_tenants(restore_url)
        scope = "isolated_postgres_logical_restore"
        backup_bytes = backup_file.stat().st_size

    mismatched = [
        name for name in CRITICAL_TABLES if before[name] != after[name]
    ]
    counts = {name: before[name]["rows"] for name in CRITICAL_TABLES}
    ok = not mismatched
    return {
        "ok": ok,
        "started_at": started_at,
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": scope,
        "dialect": dialect,
        "backup_file": str(backup_file),
        "backup_bytes": backup_bytes,
        "backup_ms": backup_ms,
        "restore_ms": restore_ms,
        "tables_verified": list(CRITICAL_TABLES),
        "table_counts": counts,
        "digests": before,
        "mismatched_tables": mismatched,
        "integrity": "ok" if ok else "mismatch",
        "outbound_actions": 0,
        "network_used": False,
        "restored_live_tenants": restored_flow_live,
        "outbound_safety_note": (
            "演练进程未启动 Web/Worker/SMTP/模型网关，未产生任何网络外发；"
            "正式恢复前仍须关闭扫描与真实发件开关并逐笔核对渠道回执。"
        ),
        "production_targets": {
            "rpo_goal_minutes": 15,
            "rto_goal_minutes": 60,
            "status": "local_drill_only_not_production_wal_claim",
        },
    }


def _sqlite_live_tenants(path: Path) -> list[int]:
    with sqlite3.connect(str(path)) as conn:
        try:
            rows = conn.execute("SELECT tenant_id FROM flow WHERE live = 1").fetchall()
        except sqlite3.Error:
            return []
    return [int(r[0]) for r in rows]


def _postgres_live_tenants(url: str) -> list[int]:
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as conn, bypass_rls(conn):
            try:
                rows = conn.execute(select(app_metadata.tables["flow"].c.tenant_id).where(
                    app_metadata.tables["flow"].c.live == 1
                )).scalars()
            except SQLAlchemyError:
                return []
            return [int(r) for r in rows]
    finally:
        engine.dispose()
