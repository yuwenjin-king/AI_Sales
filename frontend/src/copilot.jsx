import React, {useEffect, useState} from "react";
import {useApp,labels,Form} from "./common";

export function Memory({cid}) {
  const {run,busy}=useApp();
  const [items,set]=useState([]), [error,fail]=useState("");
  const path="memory/"+cid;
  useEffect(()=>{
    const controller=new AbortController();
    fetch("/api/v1/"+path,{signal:controller.signal})
      .then(res=>res.json()).then(res=>res.items?set(res.items):fail("暂时无法加载记忆"))
      .catch(e=>{if(e.name!=="AbortError")fail("暂时无法加载记忆")});
    return ()=>controller.abort();
  },[path]);
  async function change(values){
    const res=await run(path,values,true);
    if(res){set(res.items);fail("");return true}
  }
  return <section>
    <div className="line"><h2>客户长期记忆</h2><small>{items.length} / 20</small></div>
    <p>仅在本地协助规划，不自动写入邮件或提交给外部模型。请只记录业务所需信息。</p>
    {error&&<p>{error}</p>}
    {items.map(m=><div key={m.id} className="memo">
      <div><small>{m.kind}　·　{m.created.slice(0,10)}</small><div>{m.content}</div></div>
      <button className="soft" disabled={busy} onClick={()=>confirm("移除这条记忆？后续规划将不再使用。")&&change({action:"forget",id:m.id})}>移除</button>
    </div>)}
    <form onSubmit={async e=>{
      e.preventDefault();const form=e.currentTarget;
      if(await change(new FormData(form)))form.reset()
    }}>
      <div className="memo">
        <select aria-label="记忆类别" name="kind">
          <option>客户需求</option><option>沟通偏好</option><option>待确认事项</option>
        </select>
        <input required name="content" maxLength={300} aria-label="记忆内容" placeholder="例如：优先了解团队权限管理"/>
        <button disabled={busy||items.length>=20}>保存记忆</button>
      </div>
    </form>
  </section>
}

// Multipart avoids URL-encoding every UTF-8 byte of a long Chinese draft.
function draftForm(values) {
  const form = new FormData();
  for (const [key, value] of Object.entries(values)) form.set(key, value);
  return form;
}

export function DraftReview({ item, draft, review, reviewed }) {
  const { busy, run, data } = useApp();
  const stale = review && (review.subject !== draft.subject || review.body !== draft.body);
  async function check() {
    const result = await run("tasks/" + item.id + "/review", draftForm(draft), true);
    if (result) reviewed(result.issues);
  }
  return <div className="draft-review">
    <div className="line">
      <small>仅在本地检查主题和正文</small>
      <button className="soft" disabled={busy || !data.enabled} onClick={check}>
        {review ? "重新检查" : "检查草稿"}
      </button>
    </div>
    <div role="status">
      {stale ? <p className="late">草稿已改动，请重新检查。</p>
        : review && (review.issues.length
          ? <article className="warning">{review.issues.map(issue => <div key={issue}>{issue}</div>)}</article>
          : <p>未发现常见的价格承诺、占位符或重复问句，请人工核对事实。</p>)}
    </div>
  </div>;
}

function Evidence({ result }) {
  const { memory, evidence, trace } = result;
  const deal = evidence.deal;
  return <details className="agent-evidence" open>
    <summary>查看依据与执行步骤</summary>
    {"deal" in evidence && <p><b>商机进度　</b>
      {deal ? deal.label + " · 预计签约 " + deal.expected : "未建商机"}</p>}
    {!!memory.length && <div><b>客户记忆 · {memory.length}</b>
      {memory.map(m => <p key={m.id}>{m.kind}　{m.content}</p>)}</div>}
    {evidence.history && <div><b>最近联系 · {evidence.history.length}</b>
      {evidence.history.map((m,i) => <p key={i}>
        {(m.updated || m.approved_at).replace("T", " ").slice(0,16)}　{labels[m.status || "simulated"]}
      </p>)}</div>}
    {evidence.knowledge?.length > 0 && <div className="evidence-cards">
      <b>知识证据卡 · {evidence.knowledge.length}</b>
      {evidence.knowledge.map(a => <article className="evidence-card" key={a.id}>
        <strong>{a.title}</strong>{" "}
        <small>{a.exact ? "关键词匹配" : "文本相似度 " + a.score} · 来源：{a.source || "未标注来源"} · 更新：{a.updated_at || "未记录"}</small>
        <p>{a.content}</p>
        {!!a.facts?.length && <ul className="fact-list">
          {a.facts.map((f, i) => <li key={i}>
            <b>{f.label}</b>　{f.text}　
            <small>来源：{f.source} · 更新：{f.updated_at || "未记录"}</small>
          </li>)}
        </ul>}
      </article>)}
    </div>}
    <ol>{trace.map(step => <li key={step}>{step}</li>)}</ol>
  </details>;
}

export function DraftDiff({ item, draft }) {
  const { busy, run } = useApp();
  const [diff, setDiff] = useState(null);
  async function compare() {
    const res = await run("tasks/" + item.id + "/diff",
      draftForm({subject: draft.subject, body: draft.body}), true);
    if (res) setDiff(res);
  }
  return <div className="draft-diff">
    <div className="line">
      <small>对比生成原稿与当前编辑</small>
      <button className="soft" disabled={busy} onClick={compare}>查看草稿差异</button>
    </div>
    {diff && <article>
      <b>{diff.diff.changed ? "草稿已修改" : "与生成原稿一致"}</b>　
      <small>{diff.diff.summary}</small>
      {diff.diff.ops.filter(op => op.op !== "equal").map((op, i) =>
        <div key={i} className={"diff-" + op.op}>
          {op.op === "remove" ? "－ " : "＋ "}{op.op === "remove" ? op.old : op.new}
        </div>)}
    </article>}
  </div>;
}

export function FeedbackBox({ taskId }) {
  const { busy } = useApp();
  const [type, setType] = useState("");
  return <details className="feedback-box">
    <summary>记录客户反馈 / 拒绝建议或转手动</summary>
    <Form path={"tasks/" + taskId + "/feedback"} warning="记录反馈会写入审计；拒绝建议或转手动会取消待审草稿。确定继续？">
      <label>反馈类型
        <select name="feedback_type" value={type} disabled={busy}
          onChange={e => setType(e.target.value)}>
          <option value="">未分类</option>
          <option value="interested">有兴趣</option>
          <option value="needs_time">需要时间考虑</option>
          <option value="not_interested">暂无需求</option>
          <option value="unsubscribed">客户已退订</option>
          <option value="other">其他</option>
        </select>
      </label>
      {["needs_time", "not_interested"].includes(type) &&
        <p>记录后，可在待办中点击「生成跟进计划」查看建议复查日期。拒绝或转手动会关闭当前待办。</p>}
      <label>反馈说明
        <input name="reason" maxLength={500} disabled={busy} placeholder="记录客户回复或拒绝原因" />
      </label>
      <button name="verdict" value="accepted" disabled={busy}>标记已采纳</button>{" "}
      <button name="verdict" value="edited" disabled={busy}>标记已修改</button>{" "}
      <button name="verdict" value="rejected" disabled={busy}>拒绝建议</button>{" "}
      <button name="verdict" value="manual" disabled={busy}>转手动跟进</button>
    </Form>
  </details>;
}

function MemoryCandidate({ candidate, cid, replan }) {
  const { run, busy } = useApp();
  const [kind, setKind] = useState(candidate.kind);
  const [content, edit] = useState(candidate.content);
  return <form className="plan-memory" onSubmit={async e => {
    e.preventDefault();
    const saved = await run("memory/" + cid, { kind, content: content.trim() }, true);
    if (saved) await replan(false);
  }}>
    <select aria-label="建议记忆类别" value={kind} disabled={busy} onChange={e => setKind(e.target.value)}>
      <option>客户需求</option><option>沟通偏好</option><option>待确认事项</option>
    </select>
    <textarea aria-label="建议记忆内容" value={content} rows={2} maxLength={300}
      disabled={busy} onChange={e => edit(e.target.value)} />
    <button disabled={busy || !content.trim()}>确认记住</button>
  </form>;
}

function FollowupReview({ item, draft, result }) {
  const { data, run, busy } = useApp();
  const [due, setDue] = useState(result.review_on);
  const dirty = draft.subject !== item.subject || draft.body !== item.body;
  return <article className="followup-review">
    <strong>{result.reply.label} · 建议 {result.review_on} 复查</strong>
    <p>反馈记录于 {result.reply.recorded_on}。确认改期会关闭本次待办，到期扫描后重新生成草稿，仍需人工审批。</p>
    <form onSubmit={e => {
      e.preventDefault();
      if (dirty || busy || !confirm("将本次待办改至 " + due + " 复查？不会发送邮件。")) return;
      run("tasks/" + item.id + "/defer", {
        version: item.version, feedback_id: result.reply.id, due, confirm: "yes",
      });
    }}>
      <label>复查日期
        <input type="date" value={due} required disabled={busy} onChange={e => setDue(e.target.value)} />
      </label>
      <button disabled={busy || dirty || due <= data.today}>确认改期</button>
    </form>
    {dirty && <small>请先保存已修改的草稿，再重新规划。</small>}
    {due <= data.today && <small>请选择明天或之后的日期。</small>}
  </article>;
}

export function Copilot({ item, insert, draft, reviewed }) {
  const { data, busy, run } = useApp();
  const [result, set] = useState(null);
  const [goal, choose] = useState("auto");
  const [running, setRunning] = useState("");
  // Feedback may change without a draft version bump.
  useEffect(() => { set(null); }, [data]);
  async function start(model) {
    if (model && !confirm("向 " + data.model + " 提交摘要前 2000 字及跟进目标，最多调用两次。客户记忆、商机明细、检索结果和草稿留在本地。是否继续？")) return;
    set(null);
    setRunning(model ? "正在规划、查资料和复核问句…" : "正在核对跟进资料…");
    const response = await run("tasks/" + item.id + "/plan",
      draftForm({ ...draft, goal, model: model ? "yes" : "no" }), true);
    setRunning("");
    if (response) {
      set(response);
      reviewed(response.issues);
    }
  }
  const reviewing = !!result?.review_on && data.role !== "demo";
  const conflicts = new Set(result?.conflicts?.map(c => c.message));
  const checks = (result?.checks || []).filter(c =>
    !conflicts.has(c) && (!reviewing || c !== result.hold));
  const risks = (result?.risks || []).filter(r =>
    !conflicts.has(r) && !result.checks.includes(r));
  const inserted = result?.suggestion && draft.body.includes(result.suggestion);
  return <div className="copilot">
    <div className="line"><strong>销售 Agent</strong><a href={"#profile/" + item.cid}>管理客户记忆 →</a></div>
    <label>本次跟进目标
      <select value={goal} disabled={busy} onChange={e => { choose(e.target.value); set(null); }}>
        <option value="auto">自动判断</option>
        {Object.entries(data.agent_goals).map(([id,label]) => <option value={id} key={id}>{label}</option>)}
      </select>
    </label>
    <div className="agent-buttons">
      <button disabled={busy || !data.enabled} onClick={() => start(false)}>生成跟进计划</button>
      {data.model && <button disabled={busy || !data.enabled} className="soft"
        onClick={() => start(true)}>使用 {data.model} 规划</button>}
      <a href="#models">模型配置 →</a>
    </div>
    <p role="status">{running || "本地规划不调用模型，生成计划不会发送邮件。"}</p>
    {result && <div className="agent-plan">
      <small>{result.source}　·　{result.writer}</small>
      <h3>{result.hold ? "建议暂缓联系" : result.goal}</h3>
      {reviewing &&
        <FollowupReview item={item} draft={draft} result={result} />}
      {!result.review_on && result.reply && result.hold &&
        <p>最近反馈 · {result.reply.label}（{result.reply.recorded_on}）</p>}
      {!result.hold && result.reasons.map(reason => <div key={reason}>{reason}</div>)}
      {!!checks.length && <article className="warning"><b>联系前核对</b>
        {checks.map(c => <div key={c}>{c}</div>)}</article>}
      {!!result.missing_fields?.length && <article className="warning"><b>缺失字段</b>
        {result.missing_fields.map(f => <div key={f}>{f}</div>)}</article>}
      {!!risks.length && <details className="warning" open={!reviewing}>
        <summary>风险提示 · {risks.length}</summary>
        {risks.map(r => <div key={r}>{r}</div>)}</details>}
      {!!result.conflicts?.length && <article className="warning"><b>资料冲突，请人工确认</b>
        {result.conflicts.map(c => <div key={c.id}>{c.message}</div>)}</article>}
      {!result.review_on && <p><b>建议时间　</b>{result.suggested_at || "由销售确认"}</p>}
      {result.source_coverage?.key_facts > 0 && <small>关键事实来源可核验 {result.source_coverage.sourced_facts}/{result.source_coverage.key_facts} · 提示词版本 {result.prompt_version}</small>}
      {result.suggestion && <article>
        <strong>建议问句</strong>
        <div>{result.suggestion}</div>
        <button disabled={busy || !!inserted} onClick={() => insert(result.suggestion)}>
          {inserted ? "正文已包含此问句" : "将建议插入正文"}
        </button>
      </article>}
      {!reviewing && <>
        <h4>下一步行动</h4>
        <ol>{result.actions.map(a => <li key={a}>{a}</li>)}</ol>
      </>}
      {!!result.memory_candidates?.length && <article>
        <strong>从沟通摘要提取的记忆</strong>
        {result.memory.length >= 20 ? <p>记忆已满，请先移除过时信息。</p> : <>
          <p>请删去无关或敏感信息。确认后存入该客户的长期记忆，并在本地重新规划。</p>
          {result.memory_candidates.map(candidate => <MemoryCandidate key={candidate.content}
            candidate={candidate} cid={item.cid} replan={start} />)}
        </>}
      </article>}
      <Evidence result={result} />
    </div>}
  </div>;
}
