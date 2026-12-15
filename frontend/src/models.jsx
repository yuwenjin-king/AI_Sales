import React, { useState } from "react";

const examples = ["qwen3.8-omni-flash", "deepseek-v4.1-flash-1017"];

export function Models({ data, page, run, busy, admin }) {
  const [base, setBase] = useState(page.base);
  const [secret, setSecret] = useState("");
  const [ids, setIds] = useState((page.ids.length ? page.ids : examples).join("\n"));
  const [defaultId, choose] = useState(data.model);
  const [selected, select] = useState(data.model);
  const [scenario, setScenario] = useState("draft");
  const [testing, testName] = useState("");
  const [results, report] = useState({});
  const names = [...new Set(ids.split("\n").map(s => s.trim()).filter(Boolean))];
  const model = names.includes(defaultId) ? defaultId : names[0];
  const demo = data.role === "demo";
  const saved = !!page.ids.length;
  const revision = data.revision;
  const unchanged = saved && page.base === base && page.ids.join("\n") === ids;
  const ready = !!(base.trim() && secret.trim() && model && names.length <= 10);
  function update(setter, value) {
    setter(value);
    report({});
  }
  async function test(name) {
    testName(name);
    const values = unchanged && !secret
      ? { stored: "yes", model: name, revision }
      : { base, key: secret, model: name };
    const result = await run("models/test", { ...values, scenario }, true);
    report(old => ({ ...old, [name]: result }));
    testName("");
  }
  function save(e) {
    e.preventDefault();
    if (saved && !confirm("替换当前企业的连接和密钥，并将 " + model + " 设为默认模型？")) return;
    run("models/save", { base, key: secret, ids, model, revision });
  }
  function remove() {
    if (confirm("移除本企业的连接和密钥？如正在使用其中的模型，将恢复本地规则。"))
      run("models/remove", { revision });
  }
  return <div className="model-layout">
    {(admin || demo) && <section>
      <div className="line">
        <h2>{demo ? "临时连接" : "企业连接"}</h2>
        <small>Chat Completions</small>
      </div>
      {demo
        ? <article>演示空间仅供测试，离开页面后清空输入。<br />
            <a href="#login">管理员登录</a> 或 <a href="#register">注册企业</a> 后可保存并启用模型。
          </article>
        : <p>{saved ? "已保存密钥。修改连接时请重新输入密钥。" : "每家企业可保存一个服务地址，多个模型共用一把密钥。"}</p>}
      <form onSubmit={save} autoComplete="off">
        <fieldset disabled={busy}>
          <label>服务地址 · Base URL
            <input type="url" value={base} required spellCheck={false}
              placeholder="https://…/compatible-mode/v1"
              onChange={e => update(setBase, e.target.value)} />
            <small>支持阿里云北京 MaaS、百炼和 OpenAI。可粘贴完整的 /chat/completions 地址。</small>
          </label>
          <label>API Key
            <input type="password" value={secret} autoComplete="new-password" maxLength={512}
              placeholder={saved ? "已加密保存，留空可测试现有连接" : "输入服务商提供的密钥"}
              onChange={e => update(setSecret, e.target.value)} />
          </label>
          <label>模型 ID · 每行一个，最多 10 个
            <textarea rows={3} value={ids} spellCheck={false} required
              onChange={e => update(setIds, e.target.value)} />
          </label>
          {admin && <>
            <label>保存后启用
              <select value={model || ""} onChange={e => choose(e.target.value)}>
                {names.map(name => <option key={name}>{name}</option>)}
              </select>
            </label>
            <div className="line">
              <button disabled={!ready}>保存并启用</button>
              {saved && <button type="button" className="soft late" onClick={remove}>移除连接</button>}
            </div>
          </>}
        </fieldset>
      </form>
    </section>}
    <div>
      {(demo || admin) && <section>
        <h2>测试模型</h2>
        <label>测试场景
          <select value={scenario} disabled={busy} onChange={e => update(setScenario, e.target.value)}>
            <option value="draft">邮件草稿 · 四字段解析</option>
            {Object.entries(data.agent_scenarios).map(([id, label]) =>
              <option key={id} value={id}>Agent · {label}</option>)}
          </select>
        </label>
        <p>{scenario === "draft"
          ? "调用一次，校验主题、正文、需求分析和下一步建议。"
          : "最多调用两次，检查跟进目标、工具选择和问句。不会实际查询客户资料。"}
          使用虚构摘要，会产生调用费用，不发送邮件。</p>
        {!names.length && <small>请先填写模型 ID。</small>}
        {names.length > 10 ? <p className="late">请保留最多 10 个模型。</p> :
          names.map(name => <div className="model-test" key={name}>
            <div className="line">
              <strong>{name}</strong>
              <button className="soft" disabled={busy || !(ready || (unchanged && !secret))}
                aria-label={"测试 " + name} onClick={() => test(name)}>
                {testing === name ? "测试中…" : "测试"}
              </button>
            </div>
            <div role="status">
              {results[name] && testing !== name && <span className={results[name].ok ? "passed" : "late"}>
                {results[name].detail} · {results[name].seconds} 秒
                {results[name].stages?.map(stage => <small key={stage}>{stage}</small>)}
              </span>}
            </div>
          </div>)}
      </section>}
      <section>
        <small>当前默认模型</small>
        <h2>{data.model || "本地规则"}</h2>
        <p>手动起草、AI 策略和外部 Agent 规划会向所选服务提交最多 2000 字的客户摘要。定时扫描只用本地规则。</p>
        {admin && !!data.models.length && <>
          <label>切换默认模型
            <select value={selected} onChange={e => select(e.target.value)}>
              <option value="">本地规则</option>
              {data.models.map(alias => <option key={alias}>{alias}</option>)}
            </select>
          </label>
          <button disabled={busy || selected === data.model}
            onClick={() => run("model", { model: selected, revision })}>应用选择</button>
        </>}
        {!admin && !demo && <p>请联系企业管理员调整模型配置。</p>}
        {data.rpm && <p>每家企业每分钟最多调用 {data.rpm} 次。</p>}
      </section>
    </div>
  </div>;
}
