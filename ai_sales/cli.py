"""Operations CLI: operator role management, encryption key rotation, and DB migrations."""

from __future__ import annotations

import json
from typing import Any

import click
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from ai_sales.config import load_settings
from ai_sales.core.security import hash_password
from ai_sales.db import (
    create_db_engine,
    create_migration_engine,
    run_migrations,
    runtime_role_from_url,
    upsert,
    validate_runtime_role,
)
from ai_sales.db.tables import member, operator, workspace
from ai_sales.evals.live_eval import (
    ModelEndpointConfig,
    export_blind_review_artifacts,
    run_live_model_comparison,
)
from ai_sales.evals.runner import run_evals
from ai_sales.services.ai.model_connection import rotate_all
from ai_sales.services.integrations import rotate_webhook_secrets
from ai_sales.services.monitoring import collect_monitoring_status
from ai_sales.services.outbound import (
    PILOT_AUTH_MODES,
    evaluate_live_outbound_gate,
    get_pilot_authorization,
    is_global_outbound_paused,
    set_pilot_authorization,
)
from ai_sales.services.recovery import run_recovery_drill


def _runtime_engine(settings, database: str | None):
    """Build the least-privilege runtime engine and enforce role separation."""
    engine = create_db_engine(settings, database)
    try:
        validate_runtime_role(engine)
    except Exception:
        engine.dispose()
        raise
    return engine


def build_cli(database: str | None = None) -> click.Group:
    @click.group()
    def cli() -> None:
        """AI Sales 运维命令行工具。"""

    @cli.command("operator")
    @click.argument("email")
    @click.option("--revoke", is_flag=True, help="撤销平台运营权限")
    def manage_operator(email: str, revoke: bool) -> None:
        """授予或撤销账号的平台运营权限，并立即吊销旧会话。"""
        settings = load_settings()
        engine = _runtime_engine(settings, database)
        try:
            with engine.begin() as conn:
                uid = conn.execute(
                    select(member.c.id).where(member.c.email == email.strip().lower())
                ).scalar()
                if uid is None:
                    raise click.ClickException("账号不存在")
                if revoke:
                    conn.execute(delete(operator).where(operator.c.member_id == uid))
                else:
                    conn.execute(
                        upsert(
                            conn, operator, {"member_id": uid}, index_elements=["member_id"], do_nothing=True
                        )
                    )
                conn.execute(update(member).where(member.c.id == uid).values(epoch=member.c.epoch + 1))
        finally:
            engine.dispose()
        click.echo("已撤销" if revoke else "已授予平台权限，请重新登录")

    @cli.command("rotate-model-keys")
    def rotate_model_keys() -> None:
        """使用当前 SALES_ENC_KEY 重新加密所有租户的模型 API Key。"""
        settings = load_settings()
        db_url = settings.resolved_db_url(database)
        engine = _runtime_engine(settings, database)
        try:
            with engine.begin() as conn:
                rotated, failed = rotate_all(conn, db_url=db_url, settings=settings)
        finally:
            engine.dispose()
        click.echo(f"已重新加密 {len(rotated)} 个企业连接" + (f"，无法解密：{failed}" if failed else ""))
        if failed:
            raise click.ClickException("部分密钥无法解密，请将旧密钥加入 SALES_ENC_KEYS_PREVIOUS 后重试")

    @cli.command("rotate-webhook-keys")
    def rotate_webhook_keys_cmd() -> None:
        """使用当前 SALES_ENC_KEY 重新加密所有 Webhook 签名密钥。"""
        settings = load_settings()
        engine = _runtime_engine(settings, database)
        try:
            with engine.begin() as conn:
                rotated, failed = rotate_webhook_secrets(conn, settings=settings)
        finally:
            engine.dispose()
        click.echo(f"已重新加密 {len(rotated)} 个 Webhook 端点" + (f"，无法解密：{failed}" if failed else ""))
        if failed:
            raise click.ClickException("部分密钥无法解密，请将旧密钥加入 SALES_ENC_KEYS_PREVIOUS 后重试")

    @cli.command("migrate")
    def migrate_cmd() -> None:
        """使用独立迁移账号运行 Alembic 迁移，并授予运行账号最小 DML 权限。"""
        settings = load_settings()
        runtime_role = runtime_role_from_url(settings.resolved_db_url(database))
        engine = create_migration_engine(settings, database)
        try:
            run_migrations(engine, runtime_role=runtime_role)
        finally:
            engine.dispose()
        click.echo("数据库迁移已完成。")

    @cli.command("check-config")
    def check_config() -> None:
        """校验当前环境变量是否满足安全基线。"""
        settings = load_settings()
        settings.validate_runtime(database)
        click.echo(f"配置校验通过 (env={settings.env}, demo={settings.demo_enabled})")

    @cli.command("eval")
    @click.option("--json-output", "as_json", is_flag=True, help="输出 JSON 格式评测报告")
    def eval_cmd(as_json: bool) -> None:
        """运行离线 AI 规划、工具选择与安全护栏评测套件。"""
        report = run_evals()
        if as_json:
            click.echo(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            click.echo(
                f"AI 离线评测: {report['passed']}/{report['total']} 通过 ({report['pass_rate'] * 100:.1f}%)"
            )
            for suite, stats in report["suites"].items():
                click.echo(f"  - {suite}: {stats['passed']}/{stats['total']}")
            for failure in report["failures"]:
                click.echo(f"  [FAIL] {failure['suite']}.{failure['case']}: {failure['detail']}")
        if not report["ok"]:
            raise click.ClickException("存在未通过的 AI 安全或策略评测用例")

    @cli.command("recovery-drill")
    @click.option("--workdir", default="instance/recovery-drill", help="存放备份与隔离恢复副本的目录")
    @click.option("--restore-url", default=None, help="PostgreSQL 隔离恢复目标数据库 URL")
    @click.option("--json-output", "as_json", is_flag=True, help="输出 JSON 格式演练报告")
    @click.option("--output", "output", default=None, help="同时将 JSON 报告写入文件")
    def recovery_drill_cmd(workdir: str, restore_url: str | None, as_json: bool, output: str | None) -> None:
        """在隔离副本中执行备份恢复并核对客户、审批、退订、投递与审计。"""
        settings = load_settings()
        url = settings.resolved_db_url(database)
        try:
            report = run_recovery_drill(url, workdir, restore_url=restore_url)
        except Exception as exc:  # noqa: BLE001 - surface actionable CLI error
            raise click.ClickException(f"恢复演练失败：{exc}") from exc
        if output:
            from pathlib import Path

            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if as_json:
            click.echo(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            click.echo(
                f"恢复演练{'通过' if report['ok'] else '失败'}: {report['scope']} "
                f"备份 {report['backup_ms']}ms 恢复 {report['restore_ms']}ms "
                f"核对 {len(report['tables_verified'])} 张表"
            )
            if report["mismatched_tables"]:
                click.echo("  不一致表: " + ", ".join(report["mismatched_tables"]))
            click.echo("  外发动作: 0（演练未启动 Web/Worker/SMTP/模型网关）")
        if not report["ok"]:
            raise click.ClickException("恢复副本与备份时点不一致")

    @cli.command("monitor")
    @click.option("--json-output", "as_json", is_flag=True, help="输出 JSON 格式监控报告")
    @click.option("--fail-on-alert", is_flag=True, help="存在严重告警时以非零退出码退出")
    def monitor_cmd(as_json: bool, fail_on_alert: bool) -> None:
        """检查后台 Worker 心跳、发送队列积压、unknown 投递与 LLM 额度预占告警 (T06)。"""
        settings = load_settings()
        engine = _runtime_engine(settings, database)
        try:
            with engine.connect() as conn:
                status = collect_monitoring_status(conn)
        finally:
            engine.dispose()
        if as_json:
            click.echo(json.dumps(status, ensure_ascii=False, indent=2))
        else:
            m = status["metrics"]
            click.echo(
                f"系统运行状态: {status['status']} | Worker心跳延迟: "
                f"{m['worker_heartbeat_age_seconds']}s | 队列积压: {m['queued_deliveries']} "
                f"({m['queue_backlog_age_seconds']}s) | unknown投递: {m['unknown_deliveries']} | "
                f"LLM未结算预占: {m['llm_pending_reservations']}"
            )
            for alert in status["alerts"]:
                click.echo(f"  [{alert['severity'].upper()}] {alert['code']}: {alert['message']}")
        if fail_on_alert and not status["ok"]:
            raise click.ClickException("检测到严重运行告警")

    @cli.command("eval-live")
    @click.option("--authorize", is_flag=True, help="显式确认已获真实模型调用与预算授权")
    @click.option("--rounds", default=3, type=int, help="每个模型运行的评测轮次（默认 3 轮）")
    @click.option("--max-tokens", default=100000, type=int, help="本次对比评测最大 Token 预算")
    @click.option("--output", default=None, help="将 JSON 评测报告写入指定文件（不含盲评密钥）")
    @click.option("--blind-sheet-out", default=None, help="将匿名盲评表单独导出到指定文件")
    @click.option("--blinding-key-out", default=None, help="将盲评模型映射密钥单独导出到隔离文件")
    def eval_live_cmd(
        authorize: bool,
        rounds: int,
        max_tokens: int,
        output: str | None,
        blind_sheet_out: str | None,
        blinding_key_out: str | None,
    ) -> None:
        """在显式授权和预算限制下执行多模型三轮真实对照评测 (T07 / R05)。"""
        import os
        from pathlib import Path

        if not authorize:
            raise click.ClickException("缺少 --authorize 显式授权标志，已阻止调用外部付费模型。")
        if bool(blind_sheet_out) != bool(blinding_key_out):
            raise click.ClickException("--blind-sheet-out 与 --blinding-key-out 必须成对指定且路径分离。")
        settings = load_settings()
        providers = settings.parsed_model_providers()
        configs: list[ModelEndpointConfig] = []
        for alias, spec in providers.items():
            key_env = str(spec.get("key_env") or "").strip()
            api_key = os.getenv(key_env, "").strip() if key_env else ""
            url = str(spec.get("url") or "").strip()
            model_id = str(spec.get("model") or "").strip()
            if url and model_id and api_key:
                configs.append(
                    ModelEndpointConfig(
                        name=alias,
                        url=url,
                        model=model_id,
                        api_key=api_key,
                        input_usd_per_1k=float(spec.get("input_usd_per_1k") or 0.0),
                        output_usd_per_1k=float(spec.get("output_usd_per_1k") or 0.0),
                        max_output_tokens=int(spec.get("max_output_tokens") or 512),
                    )
                )
        if not configs:
            raise click.ClickException(
                "SALES_MODEL_PROVIDERS 中未找到可用且已提供密钥环境变量的模型配置。"
            )
        bundle = run_live_model_comparison(
            configs,
            authorized=True,
            rounds=rounds,
            max_tokens_budget=max_tokens,
        )
        if blind_sheet_out and blinding_key_out:
            try:
                export_blind_review_artifacts(
                    bundle,
                    sheet_path=blind_sheet_out,
                    key_path=blinding_key_out,
                )
            except ValueError as exc:
                raise click.ClickException(str(exc)) from exc
        rendered = json.dumps(bundle["report"], ensure_ascii=False, indent=2)
        if output:
            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered + "\n", encoding="utf-8")
        click.echo(rendered)

    @cli.command("pilot-check")
    @click.option("--tenant-id", default=None, type=int, help="待检查真实外发试点的单个租户 ID")
    @click.option("--json-output", "as_json", is_flag=True, help="输出 JSON 格式试点准备报告")
    def pilot_check_cmd(tenant_id: int | None, as_json: bool) -> None:
        """检查三阶段试点放行门禁：内部模拟试用、真实模型签核与单租户受控真实邮件试点 (R02/R08)。"""
        settings = load_settings()
        eval_report = run_evals()
        engine = _runtime_engine(settings, database)
        try:
            with engine.connect() as conn:
                from ai_sales.db import bypass_rls

                mon = collect_monitoring_status(conn, scope="platform")
                global_paused, global_reason = is_global_outbound_paused(conn, settings=settings)
                pilot_auth = get_pilot_authorization(conn)
                gate_ok = False
                gate_reason = "未指定 --tenant-id，无法核对目标试点企业身份与策略"
                gate_meta: dict[str, Any] = {}
                if tenant_id is not None:
                    with bypass_rls(conn):
                        gate_ok, gate_reason, gate_meta = evaluate_live_outbound_gate(
                            conn,
                            tenant_id,
                            settings=settings,
                            check_quota=True,
                        )
        finally:
            engine.dispose()

        sim_checks = {
            "offline_eval_technical_ok": bool(eval_report["release_gates"]["technical_ok"]),
            "offline_eval_pass_rate": eval_report["pass_rate"],
            "offline_eval_total": eval_report["total"],
            "unknown_deliveries_zero": mon["metrics"]["unknown_deliveries"] == 0,
        }
        sim_ready = (
            sim_checks["offline_eval_technical_ok"] and sim_checks["unknown_deliveries_zero"]
        )

        gate_checks = dict(gate_meta.get("checks") or {}) if isinstance(gate_meta, dict) else {}
        pilot_authorized = bool(gate_checks.get("pilot_authorization_approved"))
        blind_signed_off = bool(
            gate_checks.get("real_model_blind_review_completed")
            if tenant_id is not None
            else pilot_auth["blind_review_completed"]
        )
        live_checks = {
            "simulated_gate_passed": sim_ready,
            "worker_healthy": mon["ok"],
            "target_tenant_specified": tenant_id is not None,
            "unified_outbound_gate_passed": gate_ok,
            **gate_checks,
            "pilot_authorization_approved": pilot_authorized,
            "pilot_authorization_mode": str(pilot_auth["mode"]),
            "pilot_authorized_tenant_id": pilot_auth["tenant_id"],
            "real_model_blind_review_status": "approved" if blind_signed_off else "unverified",
            "real_model_blind_review_completed": blind_signed_off,
        }
        # Single unified gate: approve_task, delivery.dispatch, and pilot-check share
        # evaluate_live_outbound_gate (which already requires pilot_authorization_approved).
        live_ready = bool(sim_ready and mon["ok"] and tenant_id is not None and gate_ok)

        summary = {
            "gate_1_internal_simulated_trial": {
                "ready": sim_ready,
                "decision": "GO" if sim_ready else "HOLD",
                "checks": sim_checks,
            },
            "gate_2_single_tenant_controlled_live_email_pilot": {
                "ready": live_ready,
                "decision": "GO" if live_ready else "HOLD",
                "checks": live_checks,
                "global_paused": global_paused,
                "global_pause_reason": global_reason,
                "outbound_gate_reason": gate_reason,
                "blocking_note": (
                    gate_reason
                    if not gate_ok
                    else (
                        "Worker 或运行监控存在未解除告警。"
                        if not mon["ok"]
                        else "满足单租户受控真实发信试点放行条件。"
                    )
                ),
            },
        }
        if as_json:
            click.echo(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            click.echo(
                f"门禁 1（内部模拟试用）: {'PASS' if sim_ready else 'HOLD'} "
                f"(离线评测 {eval_report['passed']}/{eval_report['total']})"
            )
            click.echo(
                f"门禁 2（单租户受控真实邮件试点）: {'PASS' if live_ready else 'HOLD'} "
                f"- {summary['gate_2_single_tenant_controlled_live_email_pilot']['blocking_note']}"
            )

    @cli.command("pilot-authorize")
    @click.option("--tenant-id", default=None, type=int, help="授予单租户真实发信试点的企业 ID")
    @click.option(
        "--mode",
        default="blind_review_approved",
        type=click.Choice(PILOT_AUTH_MODES),
        help="授权依据：双人盲评签核通过或批准仅本地规则试点",
    )
    @click.option("--actor", default="cli-operator", help="签核/授权人标识")
    @click.option("--reason", default="", help="签核/授权原因或评审单号")
    @click.option("--revoke", is_flag=True, help="立即撤销真实发信试点授权并恢复默认禁发")
    def pilot_authorize_cmd(
        tenant_id: int | None,
        mode: str,
        actor: str,
        reason: str,
        revoke: bool,
    ) -> None:
        """授予或撤销单租户真实邮件试点授权（与审批、Worker 和 pilot-check 共享同一约束）。"""
        settings = load_settings()
        engine = _runtime_engine(settings, database)
        try:
            with engine.begin() as conn:
                if not revoke:
                    if tenant_id is None or tenant_id <= 0:
                        raise click.ClickException("授予试点授权必须指定有效的 --tenant-id")
                    exists_ws = conn.execute(
                        select(workspace.c.id).where(workspace.c.id == tenant_id)
                    ).scalar()
                    if exists_ws is None:
                        raise click.ClickException(f"目标租户 #{tenant_id} 不存在")
                state = set_pilot_authorization(
                    conn,
                    tenant_id=None if revoke else tenant_id,
                    approved=not revoke,
                    mode=mode,
                    reason=reason or ("CLI 撤销试点授权" if revoke else ""),
                    actor=actor,
                )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        finally:
            engine.dispose()
        click.echo(
            json.dumps(
                {
                    "approved": state["approved"],
                    "tenant_id": state["tenant_id"],
                    "mode": state["mode"],
                    "reason": state["reason"],
                    "updated_by": state["updated_by"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )

    @cli.command("create-tenant")
    @click.argument("company")
    @click.argument("email")
    @click.argument("name")
    @click.option("--password", prompt=True, hide_input=True, help="初始管理员密码（至少 8 位）")
    def create_tenant_cmd(company: str, email: str, name: str, password: str) -> None:
        """在关闭自助注册的企业部署中通过 CLI 开通新企业空间与管理员。"""
        clean_company = company.strip()
        clean_email = email.strip().lower()
        clean_name = name.strip()
        if not (
            0 < len(clean_company) <= 60
            and 0 < len(clean_name) <= 40
            and 8 <= len(password) <= 128
            and "@" in clean_email
        ):
            raise click.ClickException("参数格式无效：请检查企业名、姓名、邮箱及 8-128 位密码")
        settings = load_settings()
        engine = _runtime_engine(settings, database)
        try:
            with engine.begin() as conn:
                tid = int(
                    conn.execute(
                        insert(workspace).values(name=clean_company).returning(workspace.c.id)
                    ).scalar_one()
                )
                conn.execute(
                    insert(member).values(
                        tenant_id=tid,
                        email=clean_email,
                        name=clean_name,
                        password_hash=hash_password(password),
                        role="admin",
                        team="销售一组",
                    )
                )
        except IntegrityError as exc:
            raise click.ClickException("该邮箱已被注册") from exc
        finally:
            engine.dispose()
        click.echo(f"已创建企业空间 #{tid} ({clean_company})，管理员：{clean_email}")

    return cli


cli = build_cli()

if __name__ == "__main__":
    cli()
