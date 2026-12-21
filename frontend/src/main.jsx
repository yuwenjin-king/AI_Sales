import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./ui.css";
import { App, roles, fetchJson } from "./common";
import { Models } from "./models";
import { Copilot, DraftReview, DraftDiff, FeedbackBox } from "./copilot";
import { Dashboard, Customers, Deals, Profile, Outbox } from "./sales";
import { Team, Knowledge, Platform, Billing, Login } from "./admin";
import { Governance, Integrations } from "./governance";
import { Agents, Program, Executions, Workflow } from "./workflow";

async function request(path, form) {
  const res = await fetch(
    "/api/v1/" + path,
    form
      ? {
          method: "POST",
          body: form instanceof FormData ? form : new URLSearchParams(form),
        }
      : {},
  );
  const result = await res.json();
  if (!res.ok)
    throw Object.assign(new Error(result.message || "加载失败，请刷新"), {
      result,
      status: res.status,
    });
  return result;
}

const Icon = ({ d }) => (
  <svg
    className="nav-icon"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="1.85"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
  >
    <path d={d} />
  </svg>
);

const ICONS = {
  desk: "M22 12h-6l-2 3h-4l-2-3H2M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z",
  crm: "M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75",
  deals: "M3 4h18l-7 8v6l-4 2v-8L3 4z",
  dashboard: "M18 20V10M12 20V4M6 20v-6",
  ai: "M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9L12 3zM19 16l.9 2.1 2.1.9-2.1.9-.9 2.1-.9-2.1-2.1-.9 2.1-.9.9-2.1z",
  settings: "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z",
  menu: "M4 6h16M4 12h16M4 18h16",
};

function Editor({ item, data, run, busy, onDirtyChange }) {
  const [subject, title] = useState(item.subject || "");
  const [body, write] = useState(item.body || "");
  const [confirmed, check] = useState(false);
  const [overrideHold, setOverrideHold] = useState(false);
  const [overrideReason, setOverrideReason] = useState("");
  useEffect(() => {
    check(false);
    setOverrideHold(false);
    setOverrideReason("");
  }, [data, item.id, item.version]);
  const isDirty = subject !== (item.subject || "") || body !== (item.body || "");
  useEffect(() => {
    onDirtyChange?.(isDirty);
    return () => onDirtyChange?.(false);
  }, [isDirty, onDirtyChange]);
  const [review, setReview] = useState(null);
  const draft = { version: item.version, subject, body };
  function reviewed(issues) {
    setReview({ ...draft, issues });
  }
  const disabled = busy || !data.enabled;
  const isHardBlockedHold =
    item.eligibility_code === "delivery_unknown" ||
    item.eligibility_code === "delivery_in_flight";
  const isOverridableHold =
    item.bucket === "hold" && !isHardBlockedHold;
  const holdBlocksApprove =
    isHardBlockedHold ||
    (isOverridableHold &&
      (!overrideHold || overrideReason.trim().length < 3));
  return (
    <section className="editor">
      <div className="line editor-head">
        <div>
          <h2>{item.company}</h2>
          <p className="muted">
            {item.contact} · {item.email}
          </p>
        </div>
        <a className="btn-link" href={"#profile/" + item.cid}>
          客户画像与商机 ↗
        </a>
      </div>
      <article className="insight-box">
        <div className="line">
          <strong>
            {item.agent_name || data.agent} · {item.source || "本地规则"}
          </strong>
          {item.citation && <span className="badge">引用：{item.citation}</span>}
        </div>
        <div className="insight-note">{item.note || "暂无沟通摘要"}</div>
        {item.recommendation && (
          <div className="insight-rec">下一步建议：{item.recommendation}</div>
        )}
      </article>
      <Copilot
        item={item}
        draft={draft}
        reviewed={reviewed}
        insert={(text) => {
          if (body.includes(text)) return;
          const marker = body.lastIndexOf("\n\n");
          write(
            marker > 0
              ? body.slice(0, marker) + "\n\n" + text + body.slice(marker)
              : body + "\n\n" + text,
          );
          check(false);
        }}
      />
      <div className="line">
        <h3>跟进邮件草稿</h3>
        <button
          className="soft"
          disabled={disabled}
          onClick={() => {
            if (
              confirm(
                "重新生成将覆盖当前编辑。" +
                  (data.model ? "将向 " + data.model + " 提交沟通摘要。" : ""),
              )
            )
              run("tasks/" + item.id + "/generate", { version: item.version });
          }}
        >
          ↻ 重新生成
        </button>
      </div>
      <label>
        邮件主题
        <input
          value={subject}
          onChange={(e) => {
            title(e.target.value);
            check(false);
          }}
        />
      </label>
      <label>
        邮件正文
        <textarea
          rows="7"
          value={body}
          onChange={(e) => {
            write(e.target.value);
            check(false);
          }}
        />
      </label>
      <DraftReview item={item} draft={draft} reviewed={reviewed} review={review} />
      {item.bucket === "hold" && (
        <article className="warning">
          <strong>暂缓联系约束：</strong>
          {item.hold || item.reasons?.[0] || "当前客户处于暂缓联系状态，默认禁止批准外发。"}
          {isOverridableHold && (
            <div className="hold-override-box">
              <label className="inline-check">
                <input
                  type="checkbox"
                  checked={overrideHold}
                  onChange={(e) => setOverrideHold(e.target.checked)}
                />{" "}
                已知悉暂缓建议，确需例外联系
              </label>
              {overrideHold && (
                <label>
                  例外联系原因（必填，3–200 字）
                  <input
                    maxLength={200}
                    placeholder="例如：客户来电主动要求补发方案"
                    value={overrideReason}
                    onChange={(e) => setOverrideReason(e.target.value)}
                  />
                </label>
              )}
            </div>
          )}
        </article>
      )}
      {data.live && (
        <article className="warning">
          真实发件渠道：{data.sender || "未配置，无法发送"} → {item.email}
        </article>
      )}
      <div className="line approve-bar">
        <label className="inline-check">
          <input
            type="checkbox"
            checked={confirmed}
            disabled={disabled}
            onChange={(e) => check(e.target.checked)}
          />{" "}
          已人工核对收件人、主题与最终正文
        </label>
        <button
          className="soft"
          disabled={disabled || !body.trim() || !subject.trim()}
          onClick={() => {
            if (
              confirm(
                "保存草稿会撤销当前审批和排队发送，需要重新批准。确定继续？",
              )
            )
              run("tasks/" + item.id + "/draft", {
                version: item.version,
                subject,
                body,
              });
          }}
        >
          保存草稿
        </button>
        <button
          disabled={
            disabled ||
            !confirmed ||
            holdBlocksApprove ||
            !body.trim() ||
            !subject.trim() ||
            (data.live && !data.sender)
          }
          onClick={() => {
            if (
              !data.live ||
              confirm(
                "确认通过 " +
                  data.sender +
                  " 向 " +
                  item.email +
                  " 提交真实邮件？",
              )
            ) {
              const payload = {
                version: item.version,
                body,
                subject,
                confirm: "yes",
                sender: data.sender,
              };
              if (isOverridableHold && overrideHold) {
                payload.override_hold = "yes";
                payload.override_reason = overrideReason.trim();
              }
              run("tasks/" + item.id + "/approve", payload);
            }
          }}
        >
          {data.live ? "批准并提交真实邮件" : "批准并模拟发送"} →
        </button>
      </div>
      <DraftDiff item={item} draft={{subject, body}} />
      <FeedbackBox taskId={item.id} />
    </section>
  );
}

const pages = {
  desk: ["跟进工作台", Inbox, "处理到期客户跟进草稿，借助受控 Copilot 规划并人工审批投递"],
  dashboard: ["数据看板", Dashboard, "团队客户跟进概况、逾期预警与近期审批发送趋势"],
  customers: ["客户档案", Customers, "管理客户名录、沟通摘要、批量导入导出与合规状态"],
  deals: ["商机漏斗", Deals, "跟踪销售漏斗转化率、活跃商机阶段推进与赢单金额"],
  profile: ["客户画像", Profile, "客户深层需求画像、商机里程碑、长期记忆与 AI 销售策略"],
  outbox: ["发件记录", Outbox, "已审批邮件投递状态追踪、异常核对与排队撤回"],
  agent: ["岗位与专员", Agents, "配置企业默认数字员工、语气、时区与关键词分流专员"],
  program: ["流程编排", Program, "可视化配置条件分支、知识引用与话术组装规则"],
  workflow: ["自动调度", Workflow, "配置每日定时扫描时间、回访间隔与真实 SMTP 渠道开关"],
  knowledge: ["产品知识库", Knowledge, "维护经审核可对外引用的产品说明与销售资料"],
  models: ["模型连接", Models, "管理加密模型凭据、切换默认模型及执行多场景连通性验证"],
  executions: ["执行日志", Executions, "追溯每次草稿生成与 Agent 规划的完整决策链路"],
  team: ["团队与席位", Team, "管理企业成员账号、团队分组、席位配额与离职客户交接"],
  governance: ["用量与审计", Governance, "监控月度模型 Token 消耗、预算上限与全链路安全审计日志"],
  integrations: ["开放集成", Integrations, "管理 Bearer API Token 与防 SSRF 出站事件 Webhook"],
  billing: ["订阅账单", Billing, "企业套餐席位核对与月度内部订阅账单记录"],
  platform: ["平台运营", Platform, "跨租户套餐配额、服务启停与平台运营审计"],
  login: ["登录企业", Login, ""],
  register: ["注册企业", Login, ""],
};

function Inbox({ data, run, busy }) {
  const [search, filter] = useState("");
  const [bucket, setBucket] = useState("all");
  const [page, setPage] = useState(1);
  const [id, pick] = useState(Number(location.hash.split("task=")[1]));
  const [queueState, setQueueState] = useState(null);
  const [queueLoading, setQueueLoading] = useState(false);
  const [queueError, setQueueError] = useState("");
  const [retryTick, setRetryTick] = useState(0);
  const [dirty, setDirty] = useState(false);
  const [selectedIds, setSelectedIds] = useState([]);
  const [batchResult, setBatchResult] = useState(null);
  const [batchBusy, setBatchBusy] = useState(false);
  const reqSeqRef = React.useRef(0);
  const fallbackTasks = data.tasks || [];
  const pageSize = 50;
  const trimmedSearch = search.trim();
  const queryKey = JSON.stringify([bucket, page, trimmedSearch]);

  useEffect(() => {
    const seq = ++reqSeqRef.current;
    const controller = new AbortController();
    const term = trimmedSearch;
    setQueueLoading(true);
    setQueueError("");
    const timer = setTimeout(() => {
      const qs = new URLSearchParams({
        bucket,
        page: String(page),
        page_size: String(pageSize),
      });
      if (term) qs.set("q", term);
      fetchJson("priority-queue?" + qs.toString(), { signal: controller.signal })
        .then((res) => {
          if (seq !== reqSeqRef.current) return;
          setQueueState({ key: queryKey, workspace: data, data: res });
          setQueueError("");
          setQueueLoading(false);
        })
        .catch((err) => {
          if (err?.name === "AbortError" || seq !== reqSeqRef.current) return;
          // Never retain stale queue items or editor target on failed search/load (R03 / F2).
          setQueueState(null);
          setQueueError(err?.message || "队列加载失败，请重试");
          setQueueLoading(false);
        });
    }, term ? 150 : 0);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [trimmedSearch, bucket, page, retryTick, data, queryKey]);

  const queueData =
    queueState && queueState.key === queryKey ? queueState.data : null;
  const isQueryTransition = Boolean(queueState && queueState.key !== queryKey);
  // Preserve the editor on refresh but never submit the previous task version.
  const refreshingWorkspace = Boolean(queueData && queueState.workspace !== data);
  const counts = queueData?.counts || {
    priority: 0,
    normal: data.pending_total ?? fallbackTasks.length,
    hold: 0,
    total: data.pending_total ?? fallbackTasks.length,
    deferred_review: 0,
  };
  const isFilteredOrPaged = Boolean(trimmedSearch) || bucket !== "all" || page > 1;
  // Strictly bind visible items to the active queryKey result (P0-02 / F2):
  // never show stale items during search debounce, in-flight query transition, or error.
  const visible =
    queueError || isQueryTransition
      ? []
      : queueData
        ? queueData.items
        : isFilteredOrPaged
          ? []
          : fallbackTasks;
  const pagination = queueData?.pagination || null;
  // Only edit a task present in the current visible queue; empty filter results show no old editor (F2).
  const active = visible.find((t) => t.id === id) || visible[0] || null;

  useEffect(() => {
    if (!queueData) return;
    const visibleIds = new Set(visible.map((t) => t.id));
    if (visible.length === 0) {
      if (id !== 0) pick(0);
    } else if (!visibleIds.has(id)) {
      pick(visible[0].id);
    }
    setSelectedIds((prev) => {
      const next = prev.filter((tid) => visibleIds.has(tid));
      return next.length === prev.length ? prev : next;
    });
  }, [queueData, visible, id]);

  function confirmDiscard() {
    if (!dirty) return true;
    return window.confirm("当前草稿有未保存的修改，切换后将丢失，是否继续？");
  }

  function pickTask(nextId) {
    if (nextId === active?.id) return;
    if (!confirmDiscard()) return;
    setDirty(false);
    pick(nextId);
  }

  function changeBucket(nextBucket) {
    if (nextBucket === bucket) return;
    if (!confirmDiscard()) return;
    setDirty(false);
    setBucket(nextBucket);
    setPage(1);
  }

  function changeSearch(nextValue) {
    if (nextValue === search) return;
    if (!confirmDiscard()) return;
    setDirty(false);
    filter(nextValue);
    setPage(1);
  }

  function changePage(nextPage) {
    if (nextPage === page || nextPage < 1) return;
    if (pagination && nextPage > pagination.pages) return;
    if (!confirmDiscard()) return;
    setDirty(false);
    setPage(nextPage);
  }

  function toggleSelect(taskId) {
    setSelectedIds((prev) => {
      if (prev.includes(taskId)) return prev.filter((x) => x !== taskId);
      if (prev.length >= 20) return prev;
      return [...prev, taskId];
    });
  }

  function selectTopBatch() {
    const topIds = visible.slice(0, 20).map((t) => t.id);
    setSelectedIds(topIds);
  }

  async function runBatchPreview() {
    if (!selectedIds.length || batchBusy || !data.enabled) return;
    setBatchBusy(true);
    try {
      const res = await run(
        "tasks/batch-plan",
        { task_ids: selectedIds.join(",") },
        true,
      );
      if (res) setBatchResult(res);
    } finally {
      setBatchBusy(false);
    }
  }

  const bucketTabs = [
    ["all", "全部待办", counts.total],
    ["priority", "优先跟进", counts.priority],
    ["normal", "常规待办", counts.normal],
    ["hold", "暂缓联系", counts.hold],
  ];

  const priorityTag = (t) => {
    if (t.bucket === "priority") return ["优先", "prio-high"];
    if (t.bucket === "hold") return ["暂缓", "prio-hold"];
    return [t.due < data.today ? "逾期" : "今日到期", t.due < data.today ? "late" : ""];
  };

  return (
    <>
      <section className="stats">
        {[
          ["优先跟进", counts.priority],
          ["常规待办", counts.normal],
          ["暂缓联系", counts.hold],
          ["已改期等待复查", counts.deferred_review],
          ["负责客户数", data.customers],
        ].map(([k, v]) => (
          <div key={k}>
            {k}
            <strong>{v}</strong>
          </div>
        ))}
      </section>
      <div className="desk">
        <section className="queue">
          <div className="line queue-head">
            <h3>待办队列</h3>
            <span className="badge">
              {pagination ? `${visible.length}/${pagination.total}` : `${visible.length}`} 项
            </span>
          </div>
          <div className="bucket-tabs" role="tablist" aria-label="跟进优先级视图">
            {bucketTabs.map(([k, label, n]) => (
              <button
                key={k}
                type="button"
                role="tab"
                aria-selected={bucket === k}
                className={bucket === k ? "bucket-tab on" : "bucket-tab"}
                onClick={() => changeBucket(k)}
              >
                {label} <span>{n}</span>
              </button>
            ))}
          </div>
          <input
            aria-label="搜索"
            type="search"
            placeholder="搜索公司、联系人或邮箱…"
            value={search}
            onChange={(e) => changeSearch(e.target.value)}
          />
          <div className="batch-bar">
            <button
              type="button"
              className="soft"
              disabled={!visible.length || queueLoading}
              onClick={selectTopBatch}
            >
              选前 {Math.min(20, visible.length)} 项
            </button>
            <button
              type="button"
              className="soft"
              disabled={!selectedIds.length || batchBusy || !data.enabled}
              onClick={runBatchPreview}
            >
              {batchBusy ? "预览中…" : `批量预览本地计划 (${selectedIds.length}/20)`}
            </button>
            {selectedIds.length > 0 && (
              <button
                type="button"
                className="soft"
                onClick={() => {
                  setSelectedIds([]);
                  setBatchResult(null);
                }}
              >
                清空
              </button>
            )}
          </div>
          {queueError && (
            <article className="warning queue-error" role="alert">
              <p>{queueError}</p>
              <button
                type="button"
                className="soft"
                onClick={() => setRetryTick((n) => n + 1)}
              >
                重试加载
              </button>
            </article>
          )}
          <div className="queue-list">
            {visible.map((t) => {
              const [tagText, tagCls] = priorityTag(t);
              const checked = selectedIds.includes(t.id);
              return (
                <div
                  key={t.id}
                  className={
                    "queue-row" + (active?.id === t.id ? " picked" : "")
                  }
                >
                  <input
                    type="checkbox"
                    aria-label={"勾选批量预览 " + t.company}
                    checked={checked}
                    disabled={!checked && selectedIds.length >= 20}
                    onChange={() => toggleSelect(t.id)}
                  />
                  <button
                    type="button"
                    className="queue-pick"
                    onClick={() => pickTask(t.id)}
                  >
                    <div className="line">
                      <b>{t.company}</b>
                      <em className={tagCls}>{tagText}</em>
                    </div>
                    <p>
                      {t.contact} · {t.due}
                      {t.review_on ? " · 复查 " + t.review_on : ""}
                    </p>
                    {t.reasons?.length > 0 ? (
                      <small className="queue-reason">{t.reasons[0]}</small>
                    ) : (
                      <small>{t.note || "暂无沟通记录"}</small>
                    )}
                    {t.recommended_action && (
                      <small className="queue-action">
                        建议：{t.recommended_action}
                      </small>
                    )}
                  </button>
                </div>
              );
            })}
            {!queueError && !visible.length && (
              <div className="empty-inline">
                <p>
                  {queueLoading
                    ? "正在加载待办队列…"
                    : search
                      ? "没有匹配的待办客户"
                      : "当前分类下暂无待审批草稿"}
                </p>
              </div>
            )}
          </div>
          {pagination && pagination.pages > 1 && (
            <div className="queue-pager" aria-label="队列分页">
              <button
                type="button"
                className="soft"
                disabled={page <= 1 || queueLoading}
                onClick={() => changePage(page - 1)}
              >
                上一页
              </button>
              <small>
                第 {pagination.page} / {pagination.pages} 页
              </small>
              <button
                type="button"
                className="soft"
                disabled={page >= pagination.pages || queueLoading}
                onClick={() => changePage(page + 1)}
              >
                下一页
              </button>
            </div>
          )}
        </section>
        <div className="desk-main">
          {batchResult && (
            <section className="batch-panel">
              <div className="line">
                <h3>批量本地规划预览（{batchResult.count} 条）</h3>
                <button
                  type="button"
                  className="soft"
                  onClick={() => setBatchResult(null)}
                >
                  关闭预览
                </button>
              </div>
              <p className="muted">
                {batchResult.note}
              </p>
              <div className="batch-items">
                {batchResult.results.map((r) => (
                  <article
                    key={r.task_id}
                    className={r.hold || !r.ok ? "warning" : ""}
                  >
                    <div className="line">
                      <strong>
                        {r.company || "任务 #" + r.task_id}
                        {r.contact ? " · " + r.contact : ""}
                      </strong>
                      {r.ok ? (
                        <button
                          type="button"
                          className="soft"
                          onClick={() => pickTask(r.task_id)}
                        >
                          查看草稿 →
                        </button>
                      ) : (
                        <span className="badge">不可规划</span>
                      )}
                    </div>
                    {r.ok ? (
                      <>
                        <p>
                          目标：{r.goal} · 建议：{r.hold || r.suggestion || "暂缓外联"}
                        </p>
                        {r.review_on && <small>建议复查日：{r.review_on}</small>}
                        {(r.checks?.length > 0 || r.issues?.length > 0) && (
                          <small>
                            提醒：{[...(r.checks || []), ...(r.issues || [])].join("；")}
                          </small>
                        )}
                      </>
                    ) : (
                      <p>{r.error}</p>
                    )}
                  </article>
                ))}
              </div>
            </section>
          )}
          {queueError ? (
            <section className="empty-state">
              <h2>队列加载失败</h2>
              <p>{queueError}。为防止误操作其他客户草稿，当前编辑区已暂停显示。</p>
              <button
                type="button"
                onClick={() => setRetryTick((n) => n + 1)}
              >
                重试加载队列
              </button>
            </section>
          ) : active ? (
            <Editor
              key={active.id + "-" + active.version}
              item={active}
              onDirtyChange={setDirty}
              {...{ data, run }}
              busy={busy || refreshingWorkspace}
            />
          ) : (
            <section className="empty-state">
              <h2>
                {queueLoading
                  ? "正在加载待办…"
                  : search
                    ? "未找到匹配任务"
                    : "所有到期跟进均已处理完毕"}
              </h2>
              <p>您可以扫描最新到期客户，或前往客户中心导入和更新客户档案。</p>
              <div className="btn-group">
                <button
                  disabled={busy || !data.enabled}
                  onClick={() => run("scan")}
                >
                  ↻ 扫描到期客户
                </button>
                <a className="btn-secondary" href="#customers">
                  管理客户档案 →
                </a>
              </div>
            </section>
          )}
        </div>
      </div>
    </>
  );
}

function buildNavigation(data) {
  const admin = data.role === "admin";
  const manager = data.role === "manager";
  const pendingCount = data.pending_total ?? data.tasks?.length ?? 0;

  const coreModules = [
    !manager && {
      id: "desk",
      label: "跟进工作台",
      icon: "desk",
      badge: pendingCount > 0 ? pendingCount : null,
      tabs: ["desk"],
      match: ["desk"],
    },
    !manager && {
      id: "crm",
      label: "客户中心",
      icon: "crm",
      tabs: ["customers", "outbox"],
      match: ["customers", "outbox", "profile"],
    },
    {
      id: "deals",
      label: "商机漏斗",
      icon: "deals",
      tabs: ["deals"],
      match: ["deals"],
    },
    {
      id: "dashboard",
      label: "数据看板",
      icon: "dashboard",
      tabs: ["dashboard"],
      match: ["dashboard"],
    },
  ].filter(Boolean);

  const aiTabs = [
    "agent",
    "program",
    "workflow",
    "knowledge",
    "models",
    !manager && "executions",
  ].filter(Boolean);

  const settingsTabs = [
    (admin || manager) && "team",
    (admin || data.operator) && "governance",
    admin && "integrations",
    (admin || data.operator) && "billing",
    data.operator && "platform",
  ].filter(Boolean);

  const systemModules = [
    {
      id: "ai",
      label: "AI 数字员工",
      icon: "ai",
      tabs: aiTabs,
      match: aiTabs,
    },
    settingsTabs.length > 0 && {
      id: "settings",
      label: "企业设置",
      icon: "settings",
      tabs: settingsTabs,
      match: settingsTabs,
    },
  ].filter(Boolean);

  return [
    ["核心业务", coreModules],
    ["智能与管理", systemModules],
  ];
}

function Studio() {
  const [state, set] = useState(null);
  const [msg, notify] = useState("");
  const [busy, lock] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const sequence = React.useRef(0);

  async function load(message = "") {
    const seq = ++sequence.current;
    try {
      const data = await request("workspace");
      let route = location.hash.slice(1) || "desk";
      let key = route.split(/[/?]/)[0];
      if (
        !Object.hasOwn(pages, key) ||
        !/^([a-z]+|profile\/\d+)(\?.*)?$/.test(route) ||
        (key === "profile" && !route.startsWith("profile/")) ||
        (!["dashboard", "deals", "desk", "customers", "outbox", "executions", "billing"].includes(key) &&
          route.includes("?"))
      ) {
        route = key = "desk";
      }
      if (key === "desk" && data.role === "manager") route = key = "dashboard";
      if (data.role === "guest" && !["login", "register"].includes(key))
        route = key = "login";
      if (
        data.role === "manager" &&
        ["customers", "outbox", "executions", "profile"].includes(key)
      )
        route = key = "dashboard";
      const selfManaged = ["desk", "login", "register", "governance", "integrations"];
      const page = selfManaged.includes(key) ? {} : await request(route);
      if (seq !== sequence.current) return;
      set({ data, key, page, route, seq });
      notify(message);
    } catch (e) {
      if (seq !== sequence.current) return;
      if (e.status === 401) {
        location.hash = "login";
        return load(e.message);
      }
      set({
        error: e.message,
        paused: e.result?.paused,
        token: e.result?.csrf,
      });
    }
  }

  useEffect(() => {
    const navigate = () => {
      setMenuOpen(false);
      window.scrollTo(0, 0);
      load();
    };
    window.addEventListener("hashchange", navigate);
    navigate();
    return () => window.removeEventListener("hashchange", navigate);
  }, []);

  async function run(path, values = {}, inline = false) {
    if (busy) return;
    const seq = sequence.current;
    lock(true);
    notify("");
    try {
      const form =
        values instanceof FormData ? values : new URLSearchParams(values);
      form.set("token", state.data?.csrf || state.token);
      const result = await request(path, form);
      if (seq !== sequence.current) return;
      if (inline) {
        notify(result.message || "");
        return result;
      }
      if (["login", "register", "logout", "switch"].includes(path)) {
        location.hash = path === "logout" ? "login" : "desk";
      } else if (path === "import") location.hash = "customers";
      else if (path === "deals" && result.location?.startsWith("/profile/"))
        location.hash = result.location.slice(1);
      else if (state.key === "outbox" && /^tasks\/\d+\/draft$/.test(path))
        location.hash = "desk?task=" + path.split("/")[1];
      else if (result.location === "/outbox") location.hash = "outbox";
      await load(result.message);
    } catch (e) {
      notify(e.message);
      if (e.status === 401) location.hash = "login";
    } finally {
      lock(false);
    }
  }

  if (!state) return <div className="loading-screen">正在加载企业工作空间…</div>;
  if (state.error)
    return (
      <div className="error-screen">
        <section>
          <h2>服务访问受限</h2>
          <article className="warning">{state.error}</article>
          <div className="btn-group">
            <a className="btn-secondary" href="#desk">
              返回工作台
            </a>
            {state.paused ? (
              <button onClick={() => run("logout")}>退出当前账号</button>
            ) : (
              <a className="btn-primary" href="#login">
                重新登录
              </a>
            )}
          </div>
        </section>
      </div>
    );

  const { data, key, page, route, seq } = state;
  const admin = data.role === "admin";
  const demo = data.role === "demo";
  const guest = data.role === "guest";
  const isAuthScreen = guest || key === "login" || key === "register";
  const [title, Screen, subtitle] = pages[key];
  const ctx = { data, page, run, busy, admin };

  if (isAuthScreen) {
    return (
      <App.Provider value={ctx}>
        <main className="auth-page">
          {msg && (
            <article className="toast auth-toast" role="status">
              {msg}
            </article>
          )}
          <Screen key={key + seq} {...ctx} register={key === "register"} />
        </main>
      </App.Provider>
    );
  }

  const navGroups = buildNavigation(data);
  const allModules = navGroups.flatMap(([, mods]) => mods);
  const currentModule =
    allModules.find((m) => m.match.includes(key)) || allModules[0];
  const subTabs = currentModule && currentModule.tabs.length > 1 ? currentModule.tabs : [];
  const avatarChar = (data.name || data.company || "A").slice(0, 1).toUpperCase();

  return (
    <App.Provider value={ctx}>
      <div className="app-shell">
        {menuOpen && (
          <div className="sidebar-backdrop" onClick={() => setMenuOpen(false)} />
        )}
        <aside className={menuOpen ? "open" : ""}>
          <div className="sidebar-brand">
            <span className="logo-mark">↗</span>
            <div>
              <strong>AI Sales</strong>
              <small>Enterprise CRM</small>
            </div>
          </div>

          <div className="tenant-card">
            <div className="tenant-name">{data.company}</div>
            <div className="tenant-meta">
              {demo ? "演示体验空间" : data.team || "企业工作空间"} · {data.plan?.plan || "标准版"}
            </div>
          </div>

          <nav className="primary-nav" aria-label="主导航">
            {navGroups.map(
              ([groupName, mods]) =>
                mods.length > 0 && (
                  <div className="nav-section" key={groupName}>
                    <div className="nav-group-title">{groupName}</div>
                    {mods.map((mod) => {
                      const active = currentModule?.id === mod.id;
                      return (
                        <a
                          key={mod.id}
                          href={"#" + mod.tabs[0]}
                          className={active ? "nav-item on" : "nav-item"}
                        >
                          <Icon d={ICONS[mod.icon]} />
                          <span>{mod.label}</span>
                          {mod.badge && <b className="nav-badge">{mod.badge}</b>}
                        </a>
                      );
                    })}
                  </div>
                ),
            )}
          </nav>

          <div className="sidebar-footer">
            <div className="user-profile">
              <div className="avatar">{avatarChar}</div>
              <div className="user-info">
                <b>{data.name}</b>
                <small>{roles[data.role]}</small>
              </div>
            </div>
            {demo ? (
              <div className="footer-actions">
                <button
                  className="ghost-btn"
                  disabled={busy}
                  onClick={() => run("switch")}
                >
                  ⇄ 切换企业
                </button>
                <a className="ghost-btn" href="#login">
                  企业登录
                </a>
              </div>
            ) : (
              <div className="footer-actions">
                <button
                  className="ghost-btn"
                  disabled={busy}
                  onClick={() => run("logout")}
                >
                  退出登录
                </button>
              </div>
            )}
          </div>
        </aside>

        <div className="workspace-area">
          <header className="topbar">
            <div className="topbar-left">
              <button
                type="button"
                className="menu-toggle"
                aria-label="展开导航菜单"
                onClick={() => setMenuOpen((v) => !v)}
              >
                <Icon d={ICONS.menu} />
              </button>
              <div className="breadcrumb">
                <span>{currentModule?.label}</span>
                {currentModule?.label !== title && (
                  <>
                    <i className="crumb-sep">/</i>
                    <strong>{title}</strong>
                  </>
                )}
              </div>
            </div>
            <div className="topbar-right">
              <span className={data.enabled ? "status-pill ok" : "status-pill muted"}>
                <span className="dot" />
                {data.enabled ? "AI 员工运行中" : "AI 员工已暂停"}
              </span>
              <span className={data.live ? "status-pill warn" : "status-pill neutral"}>
                {data.live ? "SMTP 真实发信" : "模拟发信模式"}
              </span>
              <span className="date-label">{data.today}</span>
            </div>
          </header>

          <main className="page-container">
            <div className="page-header">
              <div className="line">
                <div>
                  <h1>{title}</h1>
                  {subtitle && <p className="page-subtitle">{subtitle}</p>}
                </div>
                <div className="header-actions">
                  {key === "profile" && (
                    <a className="btn-secondary" href="#customers">
                      ← 返回客户档案
                    </a>
                  )}
                  {["desk", "customers"].includes(key) && (
                    <button
                      disabled={busy || !data.enabled}
                      onClick={() => run("scan")}
                    >
                      ↻ 扫描到期客户
                    </button>
                  )}
                  {key === "program" && (
                    <a className="btn-secondary" href="#workflow">
                      配置定时调度 →
                    </a>
                  )}
                  {key === "outbox" && (
                    <button className="soft" onClick={() => load()}>
                      刷新投递状态
                    </button>
                  )}
                </div>
              </div>

              {subTabs.length > 0 && (
                <div className="subnav" role="tablist" aria-label={currentModule.label + "子导航"}>
                  {subTabs.map((tabKey) => (
                    <a
                      key={tabKey}
                      role="tab"
                      aria-selected={tabKey === key}
                      className={tabKey === key ? "subnav-tab active" : "subnav-tab"}
                      href={"#" + tabKey}
                    >
                      {pages[tabKey][0]}
                    </a>
                  ))}
                </div>
              )}
            </div>

            {msg && (
              <article className="toast" role="status">
                {msg}
              </article>
            )}

            <Screen
              key={key === "desk" ? route + data.tenant : seq}
              {...ctx}
              register={key === "register"}
            />
          </main>
        </div>
      </div>
    </App.Provider>
  );
}

createRoot(document.getElementById("app")).render(<Studio />);
