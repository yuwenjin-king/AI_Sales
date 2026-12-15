import React, {useEffect, useState} from "react";
import {useApp,labels} from "./common";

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
  return <details className="agent-evidence">
    <summary>查看依据与执行步骤</summary>
    {"deal" in evidence && <p><b>商机进度　</b>
      {deal ? deal.label + " · 预计签约 " + deal.expected : "未建商机"}</p>}
    {!!memory.length && <div><b>客户记忆 · {memory.length}</b>
      {memory.map(m => <p key={m.id}>{m.kind}　{m.content}</p>)}</div>}
    {evidence.history && <div><b>最近联系 · {evidence.history.length}</b>
      {evidence.history.map((m,i) => <p key={i}>
        {(m.updated || m.approved_at).replace("T", " ").slice(0,16)}　{labels[m.status || "simulated"]}
      </p>)}</div>}
    {evidence.knowledge?.map(a => <details key={a.id}>
      <summary>{a.title}　<small>{a.exact ? "关键词匹配" : "文本相似度 " + a.score}</small></summary>
      <p>{a.content}</p>
    </details>)}
    <ol>{trace.map(step => <li key={step}>{step}</li>)}</ol>
  </details>;
}

export function Copilot({ item, insert, draft, reviewed }) {
  const { data, busy, run } = useApp();
  const [result, set] = useState(null);
  const [goal, choose] = useState("auto");
  const [running, setRunning] = useState("");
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
      {!result.hold && result.reasons.map(reason => <div key={reason}>{reason}</div>)}
      {!!result.checks.length && <article className="warning"><b>联系前核对</b>
        {result.checks.map(c => <div key={c}>{c}</div>)}</article>}
      {result.suggestion && <article>
        <strong>建议问句</strong>
        <div>{result.suggestion}</div>
        <button disabled={busy || !!inserted} onClick={() => insert(result.suggestion)}>
          {inserted ? "正文已包含此问句" : "将建议插入正文"}
        </button>
      </article>}
      <h4>下一步行动</h4>
      <ol>{result.actions.map(a => <li key={a}>{a}</li>)}</ol>
      <Evidence result={result} />
    </div>}
  </div>;
}
