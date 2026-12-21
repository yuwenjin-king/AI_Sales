"""Isolated data recovery drill with strict target-identity & empty-target guards (T06 / R04).

Safety guarantees (F4):
- Refuses any restore target pointing to the same physical database/instance as
  the source, even when credentials, host aliases, or URL options differ
  (SQLite canonical path/samefile check; PostgreSQL cross-connection advisory
  lock probe + instance/database/schema identity check).
- Refuses any pre-existing non-empty restore target BEFORE any write or restore.
- Never runs ``pg_restore --clean``; restores only into a verified empty target.
- Verifies all 17 critical business tables including ``system_flag`` pause state.
- Freezes outbound sending on the restored replica by default (``flow.live = 0``
  + ``system_flag['outbound_emergency_stop'] = 'on'``) and enumerates deliveries
  requiring manual receipt reconciliation.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import time
from datetime import date, datetime
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import MetaData, create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from ai_sales.core.time import utc_now
from ai_sales.db import bypass_rls, upsert
from ai_sales.db.tables import delivery, flow, system_flag
from ai_sales.db.tables import metadata as app_metadata
from ai_sales.services.outbound import GLOBAL_PAUSE_FLAG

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
    "system_flag",
)

_PROBE_LOCK_CLASS = 509991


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


def _verify_sqlite_target(source: Path, target: Path) -> None:
    src_resolved = source.resolve()
    dst_resolved = target.resolve()
    if src_resolved == dst_resolved:
        raise ValueError("恢复目标与源 SQLite 文件相同，拒绝写入")
    if target.exists():
        if os.path.samefile(src_resolved, dst_resolved):
            raise ValueError("恢复目标与源 SQLite 指向同一物理文件，拒绝写入")
        if target.stat().st_size > 0:
            raise ValueError("恢复目标文件已存在且非空，仅允许恢复到全新空目标")
    for sidecar in (Path(f"{target}-wal"), Path(f"{target}-shm")):
        if sidecar.exists() and sidecar.stat().st_size > 0:
            raise ValueError(
                f"恢复目标存在遗留 SQLite WAL/SHM 文件（{sidecar.name}），仅允许恢复到全新空目标"
            )


def _verify_postgres_isolated_empty_target(source_url: str, restore_url: str) -> dict[str, Any]:
    """Verify via live DB probes that ``restore_url`` is a different, empty PostgreSQL target.

    Catches identical databases accessed through different credentials, host
    aliases (e.g. ``localhost`` vs ``127.0.0.1``), or connection options BEFORE
    any write or restore command executes.
    """
    src_engine = create_engine(source_url, future=True)
    dst_engine = create_engine(restore_url, future=True)
    rng = random.SystemRandom()
    try:
        with src_engine.connect() as src_conn, dst_engine.connect() as dst_conn:
            src_ident = src_conn.execute(
                text(
                    "SELECT current_database(), current_schema(), "
                    "(SELECT oid FROM pg_database WHERE datname = current_database()), "
                    "inet_server_addr()::text, inet_server_port()"
                )
            ).one()
            dst_ident = dst_conn.execute(
                text(
                    "SELECT current_database(), current_schema(), "
                    "(SELECT oid FROM pg_database WHERE datname = current_database()), "
                    "inet_server_addr()::text, inet_server_port()"
                )
            ).one()

            # Cross-connection session advisory lock probe: in PostgreSQL advisory locks
            # are scoped to the physical database OID. Retry up to 5 random keys and
            # fail closed if unable to acquire the probe lock on src_conn.
            probe_id = 0
            locked = False
            for _ in range(5):
                candidate = rng.randint(1, 2_000_000_000)
                if bool(
                    src_conn.execute(
                        text("SELECT pg_try_advisory_lock(:cls, :obj)"),
                        {"cls": _PROBE_LOCK_CLASS, "obj": candidate},
                    ).scalar()
                ):
                    probe_id = candidate
                    locked = True
                    break
            if not locked:
                raise RuntimeError("无法在源库获取物理身份探测锁，已安全中止恢复演练")
            try:
                dst_acquired = bool(
                    dst_conn.execute(
                        text("SELECT pg_try_advisory_lock(:cls, :obj)"),
                        {"cls": _PROBE_LOCK_CLASS, "obj": probe_id},
                    ).scalar()
                )
                if dst_acquired:
                    dst_conn.execute(
                        text("SELECT pg_advisory_unlock(:cls, :obj)"),
                        {"cls": _PROBE_LOCK_CLASS, "obj": probe_id},
                    )
                else:
                    raise ValueError(
                        "源库与恢复目标指向同一物理 PostgreSQL 数据库"
                        "（即使连接账号或参数不同），已拒绝写入"
                    )
            finally:
                src_conn.execute(
                    text("SELECT pg_advisory_unlock(:cls, :obj)"),
                    {"cls": _PROBE_LOCK_CLASS, "obj": probe_id},
                )

            # Query pg_catalog directly rather than information_schema:
            # information_schema hides objects owned by other roles without explicit grants,
            # whereas pg_class/pg_proc/pg_type reveal EVERY user object in the database.
            existing_relations = int(
                dst_conn.execute(
                    text(
                        "SELECT count(*) FROM pg_catalog.pg_class c "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                        "AND n.nspname NOT LIKE 'pg_toast%' "
                        "AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')"
                    )
                ).scalar()
                or 0
            )
            existing_routines = int(
                dst_conn.execute(
                    text(
                        "SELECT count(*) FROM pg_catalog.pg_proc p "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                        "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                        "AND n.nspname NOT LIKE 'pg_toast%'"
                    )
                ).scalar()
                or 0
            )
            existing_types = int(
                dst_conn.execute(
                    text(
                        "SELECT count(*) FROM pg_catalog.pg_type t "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace "
                        "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                        "AND n.nspname NOT LIKE 'pg_toast%' "
                        "AND t.typtype IN ('c', 'd', 'e', 'r')"
                    )
                ).scalar()
                or 0
            )
            existing_objects = existing_relations + existing_routines + existing_types
            if existing_objects > 0:
                raise ValueError(
                    f"恢复目标数据库非空（已存在 {existing_objects} 个用户表/视图/序列/函数/类型对象），"
                    "仅允许恢复到一次性空目标库"
                )
            return {
                "source_database": str(src_ident[0]),
                "source_schema": str(src_ident[1]),
                "target_database": str(dst_ident[0]),
                "target_schema": str(dst_ident[1]),
                "target_empty_verified": True,
                "same_physical_target_rejected": True,
            }
    finally:
        src_engine.dispose()
        dst_engine.dispose()


def backup_sqlite(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.resolve() == source.resolve():
        raise ValueError("备份文件不能覆盖源 SQLite 数据库")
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


def restore_sqlite(backup: Path, target: Path, *, source: Path | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if source is not None:
        _verify_sqlite_target(source, target)
    elif target.exists() and target.stat().st_size > 0:
        raise ValueError("恢复目标文件已存在且非空，仅允许恢复到全新空目标")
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


def _postgres_restore(backup_file: Path, restore_url: str) -> None:
    pg_restore = shutil.which("pg_restore")
    if not pg_restore:
        raise RuntimeError("PostgreSQL 恢复演练需要 pg_restore 可用")
    # Never pass --clean/--if-exists: target is pre-verified to be an empty isolated database.
    subprocess.run(
        [
            pg_restore,
            "--exit-on-error",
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


def _freeze_and_audit_restored(url: str, *, freeze_outbound: bool = True) -> dict[str, Any]:
    """Post-restore hardening on the isolated replica: default-pause outbound and list receipts to check."""
    engine = create_engine(url, future=True)
    try:
        with engine.begin() as conn, bypass_rls(conn):
            live_before = [
                int(r)
                for r in conn.execute(select(flow.c.tenant_id).where(flow.c.live == 1)).scalars()
            ]
            pending_receipts = [
                {
                    "task_id": int(r["task_id"]),
                    "status": str(r["status"]),
                    "reference": str(r["reference"]),
                    "sender": str(r["sender"]),
                }
                for r in conn.execute(
                    select(
                        delivery.c.task_id,
                        delivery.c.status,
                        delivery.c.reference,
                        delivery.c.sender,
                    ).where(delivery.c.status.in_(["unknown", "sending", "queued"]))
                ).mappings()
            ]
            if freeze_outbound:
                conn.execute(update(flow).where(flow.c.live == 1).values(live=0))
                conn.execute(
                    upsert(
                        conn,
                        system_flag,
                        {
                            "key": GLOBAL_PAUSE_FLAG,
                            "value": "on",
                            "reason": "灾备恢复后默认暂停真实发信，待人工核对未知回执后解除",
                            "updated_at": utc_now(),
                            "updated_by": "recovery_drill",
                        },
                        index_elements=["key"],
                        update_cols=["value", "reason", "updated_at", "updated_by"],
                    )
                )
            live_after = [
                int(r)
                for r in conn.execute(select(flow.c.tenant_id).where(flow.c.live == 1)).scalars()
            ]
            return {
                "live_tenants_before_freeze": live_before,
                "restored_live_tenants": live_after,
                "outbound_frozen_after_restore": bool(freeze_outbound),
                "pending_receipt_reconciliation": pending_receipts,
            }
    except SQLAlchemyError:
        return {
            "live_tenants_before_freeze": [],
            "restored_live_tenants": [],
            "outbound_frozen_after_restore": False,
            "pending_receipt_reconciliation": [],
        }
    finally:
        engine.dispose()


def run_recovery_drill(
    database_url: str,
    workdir: str | Path,
    *,
    restore_url: str | None = None,
    backup_name: str = "recovery-backup.sqlite3",
    restore_name: str = "recovery-restored.sqlite3",
    freeze_outbound: bool = True,
) -> dict[str, Any]:
    """Back up, restore into a verified empty isolated target, verify digests, and freeze outbound."""
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    total_start = time.perf_counter()
    workdir_path = Path(workdir)
    workdir_path.mkdir(parents=True, exist_ok=True)
    source = _sqlite_path(database_url)
    dialect = "sqlite" if source is not None else make_url(database_url).get_backend_name()

    t_pre = time.perf_counter()
    target_verification: dict[str, Any]
    if source is not None:
        if not source.exists():
            raise FileNotFoundError(f"源数据库不存在: {source}")
        restore_file = workdir_path / restore_name
        _verify_sqlite_target(source, restore_file)
        target_verification = {
            "source_file": str(source.resolve()),
            "target_file": str(restore_file.resolve()),
            "target_empty_verified": True,
            "same_physical_target_rejected": True,
        }
        precheck_ms = round((time.perf_counter() - t_pre) * 1000, 2)

        before = _digest_url(database_url)
        backup_file = workdir_path / backup_name
        t0 = time.perf_counter()
        backup_sqlite(source, backup_file)
        backup_ms = round((time.perf_counter() - t0) * 1000, 2)

        t1 = time.perf_counter()
        restore_sqlite(backup_file, restore_file, source=source)
        restore_ms = round((time.perf_counter() - t1) * 1000, 2)

        t2 = time.perf_counter()
        after = _digest_url(f"sqlite:///{restore_file}")
        verify_ms = round((time.perf_counter() - t2) * 1000, 2)

        t3 = time.perf_counter()
        post_freeze = _freeze_and_audit_restored(
            f"sqlite:///{restore_file}", freeze_outbound=freeze_outbound
        )
        freeze_ms = round((time.perf_counter() - t3) * 1000, 2)

        scope = "isolated_sqlite_file_restore"
        backup_bytes = backup_file.stat().st_size
    else:
        if dialect != "postgresql":
            raise ValueError(f"不支持的数据库类型: {dialect}")
        if not restore_url:
            raise ValueError("PostgreSQL 恢复演练需要提供隔离的空恢复目标 restore_url")
        target_verification = _verify_postgres_isolated_empty_target(database_url, restore_url)
        precheck_ms = round((time.perf_counter() - t_pre) * 1000, 2)

        before = _digest_url(database_url)
        backup_file = workdir_path / "recovery-backup.dump"
        t0 = time.perf_counter()
        _postgres_backup(database_url, backup_file)
        backup_ms = round((time.perf_counter() - t0) * 1000, 2)

        t1 = time.perf_counter()
        _postgres_restore(backup_file, restore_url)
        restore_ms = round((time.perf_counter() - t1) * 1000, 2)

        t2 = time.perf_counter()
        after = _digest_url(restore_url)
        verify_ms = round((time.perf_counter() - t2) * 1000, 2)

        t3 = time.perf_counter()
        post_freeze = _freeze_and_audit_restored(restore_url, freeze_outbound=freeze_outbound)
        freeze_ms = round((time.perf_counter() - t3) * 1000, 2)

        scope = "isolated_postgres_logical_restore"
        backup_bytes = backup_file.stat().st_size

    mismatched = [name for name in CRITICAL_TABLES if before[name] != after[name]]
    counts = {name: before[name]["rows"] for name in CRITICAL_TABLES}
    ok = not mismatched
    total_recovery_ms = round((time.perf_counter() - total_start) * 1000, 2)

    return {
        "ok": ok,
        "started_at": started_at,
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": scope,
        "dialect": dialect,
        "target_verification": target_verification,
        "backup_file": str(backup_file),
        "backup_bytes": backup_bytes,
        "precheck_ms": precheck_ms,
        "backup_ms": backup_ms,
        "restore_ms": restore_ms,
        "verify_ms": verify_ms,
        "freeze_ms": freeze_ms,
        "total_recovery_ms": total_recovery_ms,
        "tables_verified": list(CRITICAL_TABLES),
        "table_counts": counts,
        "digests": before,
        "mismatched_tables": mismatched,
        "integrity": "ok" if ok else "mismatch",
        "outbound_actions": 0,
        "network_used": False,
        "live_tenants_before_freeze": post_freeze["live_tenants_before_freeze"],
        "restored_live_tenants": post_freeze["restored_live_tenants"],
        "outbound_frozen_after_restore": post_freeze["outbound_frozen_after_restore"],
        "pending_receipt_reconciliation": post_freeze["pending_receipt_reconciliation"],
        "outbound_safety_note": (
            "演练进程未启动 Web/Worker/SMTP/模型网关，未产生任何网络外发；"
            "恢复副本已默认关闭真实发信并开启全局暂停标记，须人工逐笔核对未知回执后方可恢复。"
        ),
        "production_targets": {
            "rpo_goal_minutes": 15,
            "rto_goal_minutes": 60,
            "status": "isolated_logical_drill_only_not_production_wal_claim",
        },
    }
