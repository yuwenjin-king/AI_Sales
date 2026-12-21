import {Memory, FeedbackBox} from "./copilot";
import React, { useEffect, useState } from "react";
import {
  useApp,
  Field,
  Form,
  money,
  Table,
  Stats,
  labels,
  Empty,
  Pager,
  fetchJson,
} from "./common";
export function Dashboard() {
  const { page: p } = useApp();
  const [metrics, setMetrics] = useState(null);
  useEffect(() => {
    fetchJson("workbench/metrics").then(setMetrics).catch(() => {});
  }, []);
  const sums = (k) => p.summary.reduce((a, b) => a + b[k], 0);
  return (
    <>
      <div className="links">
        {[7, 14, 30].map((n) => (
          <a
            key={n}
            className={p.days === n ? "active" : ""}
            href={"#dashboard?days=" + n}
          >
            近 {n} 天
          </a>
        ))}
      </div>
      <Stats
        items={{
          当前客户: sums("total"),
          待审批: sums("pending"),
          已逾期: sums("overdue"),
          期间批准: Object.values(p.trend).reduce((a, b) => a + b, 0),
        }}
      />
      {p.cockpit && (
        <section>
          <div className="line">
            <h2>智能驾驶舱 · 风险与高优汇总</h2>
            <small>
              统计范围：
              {p.cockpit.scope === "team"
                ? `所属团队（${p.cockpit.team}）`
                : p.cockpit.scope === "tenant"
                  ? "全企业"
                  : "本人负责"}
              （仅聚合统计，不含客户邮件正文）
            </small>
          </div>
          <Stats
            items={{
              高优未处理: p.cockpit.high_priority_unhandled,
              超期预计签约商机: p.cockpit.overdue_expected_deals,
              等待复查客户: p.cockpit.waiting_review,
              "待核对 unknown 投递": p.cockpit.unknown_deliveries,
            }}
          />
        </section>
      )}
      <div className="cols">
        <section>
          <h2>每日审批量</h2>
          <div className="bars">
            {Object.entries(p.trend).map(([date, n]) => (
              <div key={date} title={date + " · " + n + " 条"}>
                {n || ""}
                <div style={{ height: (130 * n) / p.peak + 2 }} />
              </div>
            ))}
          </div>
          <div className="line">
            <small>{Object.keys(p.trend)[0]}</small>
            <small>{Object.keys(p.trend).at(-1)}</small>
          </div>
        </section>
        <section>
          <h2>审批后的状态</h2>
          <small>按批准日统计，受理不代表送达。</small>
          {Object.entries(p.statuses).map(([k, n]) => (
            <p key={k}>
              {labels[k]}　{n}
            </p>
          ))}
          <a href="#deals">查看销售漏斗 →</a>
        </section>
      </div>
      {metrics && (
        <section>
          <h2>试点反馈与采纳指标</h2>
          <p>
            已评审任务 {metrics.reviewed_tasks} · 保留主要草稿并提交审批 {metrics.adopted_tasks} · 采纳率{" "}
            {metrics.adoption_rate == null ? "—" : (metrics.adoption_rate * 100).toFixed(1) + "%"} ·
            重写率 {metrics.rewrite_rate == null ? "—" : (metrics.rewrite_rate * 100).toFixed(1) + "%"} ·
            退订 {metrics.unsubscribes} · 投诉 {metrics.complaints}
          </p>
          {!metrics.sample_sufficient && (
            <small>样本不足 50 条已评审任务，仅记录观察值，不据此声称采纳率达标。</small>
          )}
        </section>
      )}
      <section>
        <h2>跟进负荷</h2>
        <Table
          headers={["负责人", "客户", "待审批", "高优未处理", "逾期", "等待复查", "待核对投递"]}
          rows={p.summary.map((r) => [
            r.name,
            r.total,
            r.pending,
            r.high_priority ?? 0,
            r.overdue,
            r.waiting_review ?? 0,
            r.unknown_deliveries ?? 0,
          ])}
        />
      </section>
    </>
  );
}
export function Customers() {
  const { page: p, admin } = useApp();
  const initial = () =>
    new URLSearchParams(location.hash.split("?")[1] || "").get("q") || "";
  const [q, query] = useState(initial);
  useEffect(() => {
    const timer = setTimeout(() => {
      const params = new URLSearchParams(location.hash.split("?")[1] || "");
      if ((params.get("q") || "") === q) return;
      if (q) params.set("q", q);
      else params.delete("q");
      params.delete("page");
      const next = "customers" + (params.toString() ? "?" + params.toString() : "");
      if (location.hash.slice(1) !== next) location.hash = next;
    }, 250);
    return () => clearTimeout(timer);
  }, [q]);
  const rows = q
    ? p.customers.filter((c) =>
        [c.company, c.contact, c.email, c.note]
          .join(" ")
          .toLowerCase()
          .includes(q.toLowerCase()),
      )
    : p.customers;
  return (
    <>
      <details>
        <summary>＋ 批量导入客户</summary>
        <Form path="import">
          <p>
            按邮箱去重，支持 UTF-8 CSV、XLSX，最多 5000 行。
            <a href="/static/customers.csv" download>
              下载模板 ↓
            </a>
          </p>
          <input type="file" name="file" required accept=".csv,.xlsx" />
          <button>确认导入</button>
        </Form>
      </details>
      <input
        type="search"
        placeholder="搜索客户、联系人、邮箱"
        value={q}
        onChange={(e) => query(e.target.value)}
      />
      <div className="line">
        <p>共 {p.pagination?.total ?? rows.length} 位客户</p>
        <div>
          <a href="/api/v1/customers/export" download>
            导出我的客户 CSV ↓
          </a>
          {admin && (
            <>
              {"　"}
              <a href="/api/v1/customers/export?scope=tenant" download>
                导出全企业 CSV ↓
              </a>
            </>
          )}
        </div>
      </div>
      {rows.map((c) => (
        <details key={c.id}>
          <summary>
            {c.company}　{c.contact}　
            <small>
              {c.email}　·　{c.blocked ? "已禁联" : c.due}
            </small>
          </summary>
          <a href={"#profile/" + c.id}>客户画像、策略与商机 →</a>
          {c.blocked ? (
            <p>{c.note}</p>
          ) : (
            <Form
              path={"customers/" + c.id + "/update"}
              warning="更新会撤销旧草稿和排队邮件。标记禁联后无法在页面解除，确定继续？"
            >
              <Field name="email" type="email" label="收件邮箱" value={c.email} />
              <Field
                name="note"
                type="textarea"
                label="沟通摘要"
                value={c.note}
                optional
              />
              <Field name="due" label="下次跟进" value={c.due} type="date" />
              <label>
                <input type="checkbox" name="block" /> 标记拒收并停止联系
              </label>
              <button>更新档案</button>
            </Form>
          )}
          {admin && !c.email.endsWith("@deleted.invalid") && (
            <details>
              <summary>PIPL 合规擦除</summary>
              <Form
                path={"customers/" + c.id + "/erase"}
                warning="不可逆操作：将永久匿名擦除该客户个人信息、画像、记忆及历史邮件正文，并永久加入退订名单。确定继续？"
              >
                <label>
                  <input type="checkbox" name="confirm" value="yes" required /> 我确认执行 PIPL 个人数据擦除
                </label>
                <button>确认擦除</button>
              </Form>
            </details>
          )}
          {p.messages
            .filter((m) => m.customer_id === c.id)
            .map((m) => (
              <article key={m.id}>
                <small>
                  {m.approved_at} · {labels[m.status || "simulated"]}
                </small>
                <h3>{m.subject}</h3>
                <pre>{m.body}</pre>
              </article>
            ))}
        </details>
      ))}
      <Pager meta={p.pagination} base={"customers" + (q ? "?q=" + encodeURIComponent(q) : "")} />
    </>
  );
}
function DealForm({ c, latest, customers, stages }) {
  const d = latest?.stage < 4 ? latest : null;
  return (
    <Form
      path="deals"
      warning="保存会撤销旧待审和排队邮件。结单后停止扫描，不能修改结单记录。"
    >
      {c ? (
        <input type="hidden" name="customer_id" value={c.id} />
      ) : (
        <Field
          name="customer_id"
          label="客户"
          options={customers.map((o) => [o.id, o.company + " #" + o.id])}
        />
      )}
      {d ? (
        <>
          <input type="hidden" name="id" value={d.id} />
          <input type="hidden" name="version" value={d.version} />
          <Field
            name="stage"
            label={d.title + " · 更新阶段"}
            value={d.stage}
            options={[d.stage, d.stage + 1, 5].map((i) => [i, stages[i]])}
          />
        </>
      ) : (
        <Field name="title" label="商机名称" maxLength={80} />
      )}
      <Field
        name="amount"
        type="number"
        step="0.01"
        min="0"
        label="金额（元）"
        value={d ? d.cents / 100 : ""}
      />
      <Field name="expected" type="date" label="预计签约" value={d?.expected} />
      <Field
        name="note"
        type="textarea"
        label="进展记录（输单必填原因）"
        optional
        maxLength={300}
      />
      <button>{d ? "保存进展" : "创建商机"}</button>
    </Form>
  );
}
export function Deals() {
  const { page: p, data } = useApp();
  return (
    <>
      <Stats
        items={{
          进行中金额: money(p.open_cents),
          累计赢单: money(p.won),
          结单赢单率: p.closed
            ? ((100 * p.counts[4]) / p.closed).toFixed(1) + "%"
            : "—",
          超期: p.late,
        }}
      />
      <section>
        <h2>累计到达阶段</h2>
        <p>每笔商机只计一次，含后续输单。右侧为上一步转化率。</p>
        {p.counts.map((n, i) => (
          <div key={i} className="funnel">
            <b>{p.stages[i]}</b>
            <progress max={p.counts[0] || 1} value={n} />
            {n} 笔
            <small>
              {p.counts[i - 1]
                ? ((100 * n) / p.counts[i - 1]).toFixed(1) + "%"
                : "—"}
            </small>
          </div>
        ))}
      </section>
      {!!p.customers.length && (
        <details>
          <summary>＋ 新建商机</summary>
          <DealForm {...p} />
        </details>
      )}
      <section>
        <div className="links">
          {["全部", "进行中", "超期", ...p.stages].map((name, i) => {
            const k = ["all", "active", "late"][i] ?? String(i - 3);
            return (
              <a
                key={name}
                href={"#deals?stage=" + k}
                className={p.selected === k ? "active" : ""}
              >
                {name}
              </a>
            );
          })}
        </div>
        <Table
          headers={["商机", "企业", "负责人", "阶段", "金额", "预计签约"]}
          rows={p.rows.map((r) => [
            r.owner === data.owner && data.role !== "manager" ? (
              <a href={"#profile/" + r.customer_id}>{r.title} →</a>
            ) : (
              r.title
            ),
            r.company,
            r.person,
            p.stages[r.stage],
            money(r.cents),
            r.expected + (r.stage < 4 && r.expected < p.today ? " · 超期" : ""),
          ])}
        />
      </section>
    </>
  );
}
export function Profile() {
  const { page: p, data, run, busy } = useApp(),
    { c, info } = p;
  const [advice, set] = useState("");
  return (
    <>
      <section>
        <h2>
          {c.company} · {c.contact}
        </h2>
        <p>
          {c.email}　{c.blocked ? "已禁联" : c.due}
        </p>
        {c.note}
      </section>
      <Memory cid={c.id}/>
      <div className="cols">
        <section>
          <h2>客户画像</h2>
          <Form path={"profile/" + c.id}>
            {Object.entries({
              industry: "行业",
              scale: "规模",
              needs: "核心需求",
              obstacle: "成交阻碍",
            }).map(([k, v]) => (
              <Field key={k} name={k} label={v} optional value={info[k]} />
            ))}
            <button>保存画像</button>
          </Form>
        </section>
        <section>
          <h2>跟进策略 · {p.topic}</h2>
          {p.tips.map((t) => (
            <p key={t}>{t}</p>
          ))}
          {p.insight && (
            <p>
              <a href={"#desk?task=" + p.insight.tid}>查看待审草稿 →</a>
            </p>
          )}
          {data.model &&
          !c.blocked &&
          data.enabled &&
          (!p.latest || p.latest.stage < 4) ? (
            <button
              disabled={busy}
              onClick={async () => {
                if (
                  confirm(
                    "向 " + data.model + " 提交商机阶段和摘要前 2000 字？",
                  )
                )
                  set(
                    (await run("profile/" + c.id + "/advice", {}, true))
                      ?.advice,
                  );
              }}
            >
              生成 AI 策略
            </button>
          ) : null}
          {advice && <pre>{advice}</pre>}
        </section>
      </div>
      {(!c.blocked || p.latest?.stage < 4) && (
        <section>
          <h2>{p.latest?.stage < 4 ? "更新商机" : "新建商机"}</h2>
          <DealForm {...p} />
        </section>
      )}
      <section>
        <h2>商机时间线</h2>
        {p.history.map((h) => (
          <article key={h.id}>
            {h.title} · {p.stages[h.stage]} · {money(h.cents)}
            <p>{h.note}</p>
            <small>
              {h.actor} · {h.stamp}　预计签约 {h.expected}
            </small>
          </article>
        ))}
      </section>
    </>
  );
}
export function Outbox() {
  const { page: p, run, busy } = useApp();
  return (
    <>
      <p>受理不代表送达。结果未知时先向邮件服务商核对，再人工确认。</p>
      <Empty rows={p.rows} />
      {p.rows.map((m) => (
        <details key={m.id}>
          <summary>
            {m.company}　{m.subject}　
            <small>
              {labels[m.status || "simulated"]} · {m.approved_at}
            </small>
          </summary>
          <p>
            {m.sender || "模拟"} → {m.recipient}　{m.reference}
          </p>
          <pre>{m.body}</pre>
          {m.resolution}
          <FeedbackBox taskId={m.task_id} />
          {m.status === "queued" && (
            <button className="soft" disabled={busy} onClick={() => {
              if (confirm("撤销排队并返回工作台？改稿后需要重新审批。")) {
                run("tasks/" + m.task_id + "/draft", {
                  subject: m.subject, body: m.body, version: m.version,
                });
              }
            }}>
              撤销并改稿
            </button>
          )}
          {["unknown", "queued"].includes(m.status) && (
            <Form path="outbox" warning="请确认已核实邮件状态，继续处理？">
              <input type="hidden" name="id" value={m.task_id} />
              {m.status === "queued" ? (
                <button name="status" value="cancelled">
                  撤销排队
                </button>
              ) : (
                <>
                  <button name="status" value="accepted">
                    已核实受理
                  </button>{" "}
                  <button name="status" value="failed">
                    已核实未发
                  </button>
                </>
              )}
            </Form>
          )}
        </details>
      ))}
      <Pager meta={p.pagination} base="outbox" />
    </>
  );
}
