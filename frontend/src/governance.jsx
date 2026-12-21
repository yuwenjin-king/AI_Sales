import React, { useEffect, useState } from "react";
import { useApp, Field, Table, fetchJson } from "./common";

const EVENT_LABELS = {
  "task.approved": "任务审批完成 (task.approved)",
  "deal.updated": "商机状态变更 (deal.updated)",
  "customer.unsubscribed": "客户退订 (customer.unsubscribed)",
};

export function Governance() {
  const { data, run, busy, admin } = useApp();
  const [unresolved, setUnresolved] = useState([]);
  const [usage, setUsage] = useState(null);
  const [audit, setAudit] = useState({ items: [], pagination: { page: 1, pages: 1, total: 0 } });
  const [actionFilter, setActionFilter] = useState("");
  const [auditPage, setAuditPage] = useState(1);
  const [err, setErr] = useState("");

  async function refresh(page = auditPage, action = actionFilter) {
    try {
      setErr("");
      const qs = new URLSearchParams({ page: String(page), page_size: "20" });
      if (action.trim()) qs.set("action", action.trim());
      const [u, a, pending] = await Promise.all([
        fetchJson("usage"),
        fetchJson("audit?" + qs),
        admin ? fetchJson("usage/unresolved") : null,
      ]);
      setUnresolved(pending?.items || []);
      setUsage(u);
      setAudit(a);
    } catch (e) {
      setErr(e.message || "加载治理数据失败");
    }
  }

  useEffect(() => {
    refresh(auditPage, actionFilter);
  }, [auditPage, data.tenant]);

  async function saveBudget(e) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    await run("usage/budget", form, true);
    refresh();
  }

  return (
    <>
      {err && <p className="notice">{err}</p>}

      {usage && (
        <>
          <section className="stats">
            <div>
              本月模型调用 ({usage.month})<strong>{usage.calls}</strong>
            </div>
            <div>
              调用异常<strong>{usage.errors}</strong>
            </div>
            <div>
              本月 Token（含预留）<strong>{usage.total_tokens.toLocaleString()}</strong>
            </div>
            <div>
              平均响应延迟<strong>{usage.avg_latency_ms} ms</strong>
            </div>
            <div>
              月度剩余额度
              <strong>
                {usage.monthly_limit > 0
                  ? usage.remaining_tokens.toLocaleString()
                  : "不限"}
              </strong>
            </div>
          </section>

          <div className="cols">
            <section>
              <h2>分模型调用统计</h2>
              <Table
                headers={["模型", "调用次数", "异常", "Token 总计", "平均延迟"]}
                rows={usage.by_model.map((m) => [
                  m.model,
                  m.calls,
                  m.errors,
                  m.total_tokens.toLocaleString(),
                  m.avg_latency_ms + " ms",
                ])}
              />
            </section>
            {admin && (
              <section>
                <h2>月度 Token 预算控制</h2>
                <p>达到月度上限后，外部模型调用将自动拦截并回退本地规则，防止超支。</p>
                <form onSubmit={saveBudget}>
                  <Field
                    name="monthly_token_limit"
                    type="number"
                    min={0}
                    max={100000000}
                    label="月度 Token 上限（0 表示不限额）"
                    value={usage.monthly_limit}
                  />
                  <button disabled={busy}>保存预算上限</button>
                </form>
              </section>
            )}
          </div>
        </>
      )}

      {admin && unresolved.length > 0 && (
        <section>
          <h2>模型用量待核账（{usage?.unknown_reservations}）</h2>
          <p>按最早未核对记录显示，最多 50 条。请先核实供应商账单，确认未计费才填写两个 0。</p>
          {unresolved.map((row) => (
            <details key={row.id}>
              <summary>
                {new Date(row.created_at).toLocaleString()} · {row.model} · {row.purpose} · 预留 {row.total_tokens} Token
              </summary>
              <p>调用编号 {row.call_id}</p>
              <form onSubmit={async (e) => {
                e.preventDefault();
                if (!confirm("已核对供应商账单？本次核账将写入审计日志，提交后不能重复修改。")) return;
                await run("usage/" + row.id + "/reconcile", new FormData(e.currentTarget), true);
                await refresh();
              }}>
                <label>输入 Token<input name="prompt_tokens" type="number" min="0" required /></label>
                <label>输出 Token<input name="completion_tokens" type="number" min="0" required /></label>
                <button disabled={busy}>确认核账</button>
              </form>
            </details>
          ))}
        </section>
      )}

      <section>
        <div className="line">
          <h2>企业安全审计日志</h2>
          <div className="filter-bar">
            <input
              placeholder="按动作过滤，如 login_success / task_approve"
              value={actionFilter}
              onChange={(e) => setActionFilter(e.target.value)}
            />
            <button
              className="soft"
              disabled={busy}
              onClick={() => {
                setAuditPage(1);
                refresh(1, actionFilter);
              }}
            >
              筛选
            </button>
          </div>
        </div>
        <Table
          headers={["时间", "操作人", "动作", "资源对象", "变更详情", "来源 IP / Request-ID"]}
          rows={(audit.items || []).map((row) => [
            (row.created_at || "").replace("T", " ").slice(0, 19),
            `${row.actor} (${row.role})`,
            <code>{row.action}</code>,
            row.resource || "—",
            row.detail || "—",
            <small>{`${row.ip || "-"} · ${row.request_id || "-"}`}</small>,
          ])}
        />
        <div className="line pager">
          <small>
            第 {audit.pagination?.page || 1} / {audit.pagination?.pages || 1} 页 · 共{" "}
            {audit.pagination?.total || 0} 条记录
          </small>
          <div className="btn-group">
            <button
              className="soft"
              disabled={busy || (audit.pagination?.page || 1) <= 1}
              onClick={() => setAuditPage((p) => Math.max(1, p - 1))}
            >
              上一页
            </button>
            <button
              className="soft"
              disabled={busy || (audit.pagination?.page || 1) >= (audit.pagination?.pages || 1)}
              onClick={() => setAuditPage((p) => p + 1)}
            >
              下一页
            </button>
          </div>
        </div>
      </section>
    </>
  );
}

export function Integrations() {
  const { data, run, busy, admin } = useApp();
  const [tokens, setTokens] = useState([]);
  const [webhooks, setWebhooks] = useState([]);
  const [newSecret, setNewSecret] = useState("");
  const [newWebhookSecret, setNewWebhookSecret] = useState("");
  const [err, setErr] = useState("");

  async function refresh() {
    if (!admin) return;
    try {
      setErr("");
      const [t, w] = await Promise.all([
        fetchJson("tokens"),
        fetchJson("webhooks"),
      ]);
      setTokens(t.items || []);
      setWebhooks(w.items || []);
    } catch (e) {
      setErr(e.message || "加载集成配置失败");
    }
  }

  useEffect(() => {
    refresh();
  }, [data.tenant]);

  if (!admin) {
    return <section>仅企业管理员可管理开放 API Token 与出站 Webhook。</section>;
  }

  async function createToken(e) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    const res = await run("tokens", form, true);
    if (res?.token) {
      setNewSecret(res.token);
      e.currentTarget.reset();
      refresh();
    }
  }

  async function revokeToken(id) {
    if (!confirm("确认吊销该 API Token？吊销后立即失效。")) return;
    await run("tokens/" + id + "/revoke", {}, true);
    refresh();
  }

  async function createWebhook(e) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    const res = await run("webhooks", form, true);
    if (res?.signing_secret) {
      setNewWebhookSecret(res.signing_secret);
      e.currentTarget.reset();
      refresh();
    }
  }

  async function webhookAction(id, verb, warn) {
    if (warn && !confirm(warn)) return;
    const res = await run("webhooks/" + id + "/" + verb, {}, true);
    if (verb === "test" && res) {
      alert(res.ok ? `连通成功（HTTP ${res.status}）` : `发送失败：${res.error || res.status}`);
    }
    refresh();
  }

  return (
    <>
      {err && <p className="notice">{err}</p>}

      <section>
        <div className="line">
          <div>
            <h2>开放 API Token（Bearer 鉴权）</h2>
            <p>
              外部 CRM 或脚本可通过 <code>Authorization: Bearer ais_...</code> 调用{" "}
              <code>/api/v1/*</code> 接口，明文仅创建时展示一次。
            </p>
          </div>
        </div>
        {newSecret && (
          <article className="toast">
            <b>新 API Token 已生成（仅展示一次，请立即复制保存）：</b>
            <pre>{newSecret}</pre>
          </article>
        )}
        <details>
          <summary>＋ 创建新 API Token</summary>
          <form onSubmit={createToken}>
            <Field name="name" label="凭据名称（例如：CRM 同步服务）" maxLength={80} />
            <div className="check-row">
              <label>
                <input type="checkbox" name="scopes" value="read" defaultChecked /> 只读权限 (read)
              </label>
              <label>
                <input type="checkbox" name="scopes" value="write" defaultChecked /> 写入权限 (write)
              </label>
            </div>
            <button disabled={busy}>生成 Token</button>
          </form>
        </details>
        <Table
          headers={["名称", "密钥前缀", "权限范围", "最近调用", "状态", "操作"]}
          rows={tokens.map((t) => [
            t.name,
            <code>{t.prefix}…</code>,
            t.scopes.join(", "),
            (t.last_used_at || "").replace("T", " ").slice(0, 19) || "尚未使用",
            t.active ? <span className="badge ok">有效</span> : <span className="badge muted">已吊销</span>,
            t.active ? (
              <button className="soft danger" disabled={busy} onClick={() => revokeToken(t.id)}>
                吊销
              </button>
            ) : null,
          ])}
        />
      </section>

      <section>
        <h2>出站事件 Webhook（HTTPS + HMAC-SHA256）</h2>
        <p>当业务事件发生时自动推送签名 JSON，接收端请校验 <code>X-AISales-Signature</code>。</p>
        {newWebhookSecret && (
          <article className="toast">
            <b>Webhook 签名密钥（仅展示一次）：</b>
            <pre>{newWebhookSecret}</pre>
          </article>
        )}
        <details>
          <summary>＋ 添加 Webhook 接收端点</summary>
          <form onSubmit={createWebhook}>
            <Field name="url" type="url" label="HTTPS 接收地址（禁止内网/回环 IP）" maxLength={512} />
            <div className="check-row">
              {Object.entries(EVENT_LABELS).map(([ev, label]) => (
                <label key={ev}>
                  <input type="checkbox" name="events" value={ev} defaultChecked={ev === "task.approved"} />{" "}
                  {label}
                </label>
              ))}
            </div>
            <button disabled={busy}>保存端点</button>
          </form>
        </details>
        <Table
          headers={["目标地址", "订阅事件", "状态", "最近投递结果", "操作"]}
          rows={webhooks.map((w) => [
            <code>{w.url}</code>,
            w.events.join(", "),
            w.enabled ? <span className="badge ok">已启用</span> : <span className="badge muted">已停用</span>,
            w.last_status ? `HTTP ${w.last_status}` : w.last_error || "尚未触发",
            <div className="btn-group">
              <button className="soft" disabled={busy} onClick={() => webhookAction(w.id, "test")}>
                连通测试
              </button>
              <button className="soft" disabled={busy} onClick={() => webhookAction(w.id, "toggle")}>
                {w.enabled ? "停用" : "启用"}
              </button>
              <button
                className="soft danger"
                disabled={busy}
                onClick={() => webhookAction(w.id, "delete", "确认删除该 Webhook？")}
              >
                删除
              </button>
            </div>,
          ])}
        />
      </section>
    </>
  );
}
