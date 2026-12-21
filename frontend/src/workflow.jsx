import React, { useEffect, useState } from "react";
import { useApp, Form, Field, Empty, Table, fetchJson } from "./common";
const steps = {
  draft: "生成跟进正文",
  knowledge: "引用产品知识",
  extra: "加入指定话术",
};

function Branch({ title, config, update, yes }) {
  const key = yes ? "nodes" : "other",
    text = yes ? "extra" : "fallback",
    tone = yes ? "tone" : "otherTone";
  const nodes = config[key];
  function move(i, j) {
    if (
      j < 0 ||
      j >= nodes.length ||
      !Number.isInteger(i) ||
      i < 0 ||
      i >= nodes.length
    )
      return;
    const next = nodes.slice();
    next.splice(j, 0, ...next.splice(i, 1));
    update(key, next);
  }
  return (
    <div className="branch">
      <b>{title}</b>
      <label>
        语气
        <select
          value={config[tone]}
          onChange={(e) => update(tone, e.target.value)}
        >
          <option value="">跟随专员</option>
          <option>专业</option>
          <option>亲切</option>
        </select>
      </label>
      {nodes.map((n, i) => (
        <div
          className="node"
          key={n}
          draggable
          onDragStart={(e) =>
            e.dataTransfer.setData("text/plain", key + ":" + i)
          }
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault();
            const [src, from] = e.dataTransfer.getData("text/plain").split(":");
            if (src === key) move(Number(from), i);
          }}
        >
          <b>⠿　{steps[n]}</b>
          <button
            aria-label={"上移" + steps[n]}
            disabled={!i}
            onClick={() => move(i, i - 1)}
          >
            ↑
          </button>
          <button
            aria-label={"下移" + steps[n]}
            disabled={i === nodes.length - 1}
            onClick={() => move(i, i + 1)}
          >
            ↓
          </button>
          {n !== "draft" && (
            <button
              aria-label={"移除" + steps[n]}
              onClick={() =>
                update(
                  key,
                  nodes.filter((x) => x !== n),
                )
              }
            >
              ×
            </button>
          )}
        </div>
      ))}
      {Object.keys(steps)
        .filter((n) => !nodes.includes(n))
        .map((n) => (
          <button
            className="soft"
            key={n}
            onClick={() => update(key, [...nodes, n])}
          >
            ＋ {steps[n]}
          </button>
        ))}
      {nodes.includes("extra") && (
        <label>
          对客话术
          <textarea
            maxLength={300}
            value={config[text]}
            onChange={(e) => update(text, e.target.value)}
          />
        </label>
      )}
    </div>
  );
}

export function Program() {
  const { page, data, run, busy, admin } = useApp();
  const [config, set] = useState(page.config),
    [sample, example] = useState("预约演示，重点了解权限管理。"),
    [late, overdue] = useState(false);
  const [preview, show] = useState(null);
  function update(key, value) {
    set({ ...config, [key]: value });
    show(null);
  }
  async function submit(action) {
    if (
      action === "publish" &&
      !confirm("发布会使旧审批版本失效，排队中的旧邮件将被拦截。继续吗？")
    )
      return;
    const result = await run(
      "program",
      {
        action,
        config: JSON.stringify(config),
        sample,
        late: late ? "yes" : "no",
        revision: data.revision,
      },
      action === "preview",
    );
    if (action === "preview") show(result);
  }
  const split = config.condition !== "always";
  return (
    <>
      <div className="line">
        <p>流程版本 V{data.revision}　·　拖动节点或用箭头调整分支内的顺序</p>
        {admin ? (
          <button disabled={busy} onClick={() => submit("publish")}>
            发布流程
          </button>
        ) : (
          <small>仅管理员可发布，试跑不会保存。</small>
        )}
      </div>
      <section className="canvas">
        <div className="anchor">
          到期扫描　→　排除禁联及已结单客户　→　匹配专员
        </div>
        <div className="junction">
          <b>条件判断</b>
          <select
            aria-label="判断条件"
            value={config.condition}
            onChange={(e) => update("condition", e.target.value)}
          >
            {Object.entries(page.conditions).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
          {config.condition === "contains" && (
            <input
              aria-label="匹配关键词"
              maxLength={50}
              value={config.keyword}
              placeholder="例如：演示"
              onChange={(e) => update("keyword", e.target.value)}
            />
          )}
        </div>
        <div className={split ? "cols" : "single"}>
          <Branch
            yes
            title={split ? "命中条件" : "默认执行"}
            {...{ config, update }}
          />
          {split && <Branch title="未命中条件" {...{ config, update }} />}
        </div>
        <div className="anchor">
          负责人审批　→　{data.live ? "邮件渠道" : "模拟发送"}　→　
          {data.flow.gap} 天后回访
        </div>
      </section>
      <section className="cols">
        <div>
          <h3>本地试跑</h3>
          <small>不会请求外部模型、生成待办或发信</small>
          <label>
            示例沟通摘要
            <textarea
              value={sample}
              maxLength={500}
              onChange={(e) => {
                example(e.target.value);
                show(null);
              }}
            />
          </label>
          <label>
            <input
              type="checkbox"
              checked={late}
              onChange={(e) => {
                overdue(e.target.checked);
                show(null);
              }}
            />{" "}
            模拟已逾期
          </label>
          <button disabled={busy} onClick={() => submit("preview")}>
            试跑当前流程
          </button>
        </div>
        {preview ? (
          <div>
            <Trace steps={preview.steps} />
            <h3>{preview.subject}</h3>
            <pre>{preview.body}</pre>
          </div>
        ) : (
          <article>
            更改条件或沟通摘要后试跑，查看分支选择、知识引用和邮件正文。
          </article>
        )}
      </section>
    </>
  );
}
function Trace({ steps }) {
  return (
    <ol>
      {steps.map((s, i) => (
        <li key={i}>{s}</li>
      ))}
    </ol>
  );
}
export function Executions() {
  const { page } = useApp();
  return (
    <>
      <h2>Agent 规划记录</h2>
      {page.plans.map(r=><details key={r.id}>
        <summary>{r.company}　·　{r.intent}　<small>{r.source}　{r.created}</small></summary>
        <Trace steps={r.trace}/>
      </details>)}
      {!page.plans.length&&<p>在待审草稿中点击“生成跟进计划”，即可查看协作步骤。</p>}
      <h2>草稿执行记录</h2>
      <p>本人最近 100 次成功生成记录。历史版本保留生成时的执行路径。</p>
      <Empty
        rows={page.rows}
        text="暂无记录。扫描新客户或重新生成草稿后，可在这里查看执行步骤。"
      />
      {page.rows.map((r) => (
        <details key={r.task_id + "-" + r.version}>
          <summary>
            {r.company}　·　任务 #{r.task_id}　草稿 V{r.version}　
            <small>
              流程 V{r.revision}　{r.created}
            </small>
          </summary>
          <Trace steps={r.steps} />
        </details>
      ))}
    </>
  );
}
export function Workflow() {
  const { page, data: d, admin } = useApp(),
    f = d.flow;
  const [policyData, setPolicyData] = useState(null);
  useEffect(() => {
    if (!admin) return;
    fetchJson("outbound-policy").then(setPolicyData).catch(() => {});
  }, [admin, d]);
  const pol = policyData?.policy;
  const usage = policyData?.usage;
  return (
    <>
      <section>
        <div className="line">
          <h2>{d.agent}</h2>
          <a href="#program">编排流程与试跑 →</a>
        </div>
        <p>
          {!d.enabled
            ? "已暂停"
            : f.scheduled
              ? "每日 " + f.at_time
              : "手动扫描"}
          　·　{d.timezone || "Asia/Shanghai"}　·　{f.gap} 天回访
        </p>
        {admin && (
          <Form
            path="workflow"
            warning="更新会拦截旧版本排队邮件，请确认发件渠道。"
          >
            <label>
              <input
                name="scheduled"
                type="checkbox"
                defaultChecked={!!f.scheduled}
              />{" "}
              每天自动生成待办，错过时当天补扫
            </label>
            <div className="cols">
              <Field
                name="at_time"
                type="time"
                value={f.at_time}
                label="扫描时间"
              />
              <Field
                name="gap"
                type="number"
                min="1"
                max="90"
                value={f.gap}
                label="回访间隔（天）"
              />
            </div>
            {d.sender ? (
              <label>
                <input name="live" type="checkbox" defaultChecked={d.live} />{" "}
                允许销售审批后通过 {d.sender} 真实发送
              </label>
            ) : (
              <p>企业 #{d.tenant} 未绑定发件账号，仅可模拟发送。</p>
            )}
            <button>保存设置</button>
          </Form>
        )}
      </section>
      {admin && pol && (
        <section>
          <h2>真实邮件发送控制（单租户配额、白名单与紧急暂停）</h2>
          {policyData.global_paused && (
            <article className="warning">
              平台全局紧急暂停生效中：{policyData.global_pause_reason}
            </article>
          )}
          <p>
            今日已占用配额（{usage?.day} · {usage?.timezone}）：
            <strong>
              {usage?.used_today} / {usage?.daily_limit}
            </strong>{" "}
            封 · 剩余 {usage?.remaining_today} 封
          </p>
          <Form
            path="outbound-policy"
            warning="修改外发控制策略将使旧版排队邮件按新策略复核或拦截。确定保存？"
          >
            <Field
              name="daily_limit"
              type="number"
              min="0"
              max="20"
              value={pol.daily_limit}
              label="单日真实发信上限（试点上限 20 封）"
            />
            <Field
              name="whitelist"
              type="textarea"
              optional
              value={pol.whitelist}
              label="收件人白名单（真实发信必填，每行一个完整邮箱或 @域名，留空则一律拦截）"
              placeholder="pilot@example.com&#10;@partner.example.org"
            />
            <label>
              <input
                name="whitelist_enforced"
                type="checkbox"
                defaultChecked={!!pol.whitelist_enforced}
              />{" "}
              严格强制启用收件人白名单（未在名单内一律拦截）
            </label>
            <label>
              <input
                name="emergency_paused"
                type="checkbox"
                defaultChecked={!!pol.emergency_paused}
              />{" "}
              启用本企业紧急暂停（立即拦截所有真实邮件外发）
            </label>
            <Field
              name="pause_reason"
              optional
              maxLength={200}
              value={pol.pause_reason}
              label="暂停原因说明"
            />
            <button>保存外发控制策略</button>
          </Form>
        </section>
      )}
      {admin && (
        <section>
          <h2>最近定时扫描</h2>
          <Table
            headers={["日期", "时间", "新增待办"]}
            rows={page.runs.map((r) => [r.day, r.started, r.created])}
          />
        </section>
      )}
    </>
  );
}
export function Agents() {
  const { page, data: d, admin } = useApp();
  return (
    <>
      <section>
        <h2>默认岗位 · {d.agent}</h2>
        <p>
          优先匹配最长关键词，未命中时回到默认岗位。
          <a href="#models">模型配置 →</a>
        </p>
        {admin && (
          <Form path="agent">
            <Field
              name="agent"
              label="岗位名称"
              value={d.agent}
              maxLength={40}
            />
            <Field
              name="tone"
              label="默认语气"
              value={d.tone}
              options={["专业", "亲切"]}
            />
            <input type="hidden" name="model" value={d.model} />
            <Field
              name="prompt_version"
              label="提示词版本"
              value={d.prompt_version || "v1"}
              maxLength={32}
            />
            <label>
              <input
                name="enabled"
                type="checkbox"
                defaultChecked={d.enabled}
              />{" "}
              全局启用扫描、生成与审批
            </label>
            <button>保存配置</button>
          </Form>
        )}
        <p>
          当前提示词 {d.prompt_version || "v1"}
          {d.previous_model || d.previous_prompt_version
            ? " · 上一版配置：模型 " +
              (d.previous_model || "本地规则") +
              " · 提示词 " +
              (d.previous_prompt_version || d.prompt_version || "v1")
            : " · 暂无上一版可回退配置"}
        </p>
        {admin && (d.previous_model || d.previous_prompt_version) && (
          <Form path="agent/rollback" warning="回退到上一版模型与提示词配置？待审草稿版本会重置。">
            <button className="soft">回退上一版配置</button>
          </Form>
        )}
      </section>
      {admin && (
        <details>
          <summary>＋ 添加专员</summary>
          <Form path="specialists">
            <Field name="name" label="岗位名称" maxLength={40} />
            <Field name="keyword" label="摘要关键词" maxLength={30} />
            <Field name="tone" options={["专业", "亲切"]} label="语气" />
            <button>创建并启用</button>
          </Form>
        </details>
      )}
      <div className="cols">
        {page.staff.map((s) => (
          <section key={s.id}>
            <h3>{s.name}</h3>
            <p>
              匹配「{s.keyword}」 · {s.tone} ·{" "}
              {s.enabled && d.enabled ? "运行中" : "暂停"}
            </p>
            {admin && (
              <Form path="specialists">
                待审 {s.pending}　
                <button className="soft" name="id" value={s.id}>
                  {s.enabled ? "暂停" : "启用"}
                </button>
              </Form>
            )}
          </section>
        ))}
      </div>
    </>
  );
}
