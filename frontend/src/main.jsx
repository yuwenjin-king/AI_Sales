import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./ui.css";
import { App, roles } from "./common";
import { Dashboard, Customers, Deals, Profile, Outbox } from "./sales";
import { Team, Knowledge, Platform, Billing, Login } from "./admin";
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

function Models({ data, run, busy }) {
  const [model, select] = useState(data.model);
  const admin = data.role === "admin";
  return (
    <section className="models">
      <small>生成服务</small>
      <h2>企业默认模型</h2>
      <p>
        定时扫描使用本地规则。只有手动重新生成或请求销售策略时才调用所选模型。
      </p>
      {admin ? (
        <>
          {["", ...data.models].map((alias) => (
            <label className="option" key={alias}>
              <input
                type="radio"
                checked={model === alias}
                name="model"
                onChange={() => select(alias)}
              />
              <div>
                <b>{alias || "本地规则"}</b>
                <p>
                  {alias
                    ? "手动生成时提交摘要前 2000 字，销售策略还会提交阶段。"
                    : "本机处理，不向外部服务提交内容。"}
                </p>
              </div>
            </label>
          ))}
          {!data.models.length && (
            <p>
              当前没有外部模型。部署者可通过 SALES_MODEL_PROVIDERS
              配置可用服务。
            </p>
          )}
          <button
            disabled={busy || model === data.model}
            onClick={() => run("model", { model, revision: data.revision })}
          >
            保存默认模型
          </button>
        </>
      ) : (
        <p>
          当前使用 {data.model || "本地规则"}。仅企业管理员可修改。
          {data.role === "demo" && <a href="#register">注册企业 →</a>}
        </p>
      )}
      <p>
        调用限制　
        {data.rpm ? data.rpm + " 次 / 企业 / 分钟" : "未启用 Redis 限流"}
      </p>
    </section>
  );
}

function Editor({ item, data, run, busy }) {
  const [subject, title] = useState(item.subject);
  const [body, write] = useState(item.body);
  const [confirmed, check] = useState(false);
  const disabled = busy || !data.enabled;
  return (
    <section className="editor">
      <div className="line">
        <b>{item.company}</b>
        <a href={"#profile/" + item.cid}>客户画像 ↗</a>
      </div>
      <p>
        {item.contact}　{item.email}
      </p>
      <article>
        <strong>
          {item.agent_name || data.agent}　·　{item.source || "本地规则"}
        </strong>
        <div>{item.note || "暂无沟通摘要"}</div>
        {item.recommendation && <div>建议　{item.recommendation}</div>}
        {item.citation && <div>引用　{item.citation}</div>}
      </article>
      <div className="line">
        <h3>邮件草稿</h3>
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
        主题
        <input
          value={subject}
          onChange={(e) => {
            title(e.target.value);
            check(false);
          }}
        />
      </label>
      <label>
        正文
        <textarea
          rows="7"
          value={body}
          onChange={(e) => {
            write(e.target.value);
            check(false);
          }}
        />
      </label>
      {data.live && (
        <article className="warning">
          真实发件人 {data.sender || "未配置，无法发送"} → {item.email}
        </article>
      )}
      <div className="line">
        <label>
          <input
            type="checkbox"
            checked={confirmed}
            onChange={(e) => check(e.target.checked)}
          />{" "}
          已核对收件人和正文
        </label>
        <button
          disabled={
            disabled ||
            !confirmed ||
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
            )
              run("tasks/" + item.id + "/approve", {
                version: item.version,
                body,
                subject,
                confirm: "yes",
                sender: data.sender,
              });
          }}
        >
          {data.live ? "批准并提交真实邮件" : "批准并模拟发送"} →
        </button>
      </div>
    </section>
  );
}

const pages = {
  desk: ["跟进工作台", Inbox],
  dashboard: ["销售看板", Dashboard],
  customers: ["客户管理", Customers],
  deals: ["商机与漏斗", Deals],
  profile: ["客户画像", Profile],
  outbox: ["发件箱", Outbox],
  agent: ["数字员工", Agents],
  workflow: ["调度设置", Workflow],
  program: ["流程编排", Program],
  executions: ["执行记录", Executions],
  knowledge: ["知识库", Knowledge],
  models: ["模型中心", Models],
  team: ["团队管理", Team],
  billing: ["订阅账单", Billing],
  platform: ["平台运营", Platform],
  login: ["登录企业", Login],
  register: ["注册企业", Login],
};
function Inbox({ data, run, busy }) {
  const [search, filter] = useState("");
  const [id, pick] = useState(Number(location.hash.split("task=")[1]));
  const tasks = data.tasks || [];
  const visible = tasks.filter((t) =>
    [t.company, t.contact, t.email]
      .join(" ")
      .toLowerCase()
      .includes(search.toLowerCase()),
  );
  const active = visible.find((t) => t.id === id) || visible[0];
  return (
    <>
      <section className="stats">
        {[
          ["待审批", tasks.length],
          ["已逾期", tasks.filter((t) => t.due < data.today).length],
          ["今日到期", tasks.filter((t) => t.due === data.today).length],
          ["客户总数", data.customers],
        ].map(([k, v]) => (
          <div key={k}>
            {k}
            <strong>{v}</strong>
          </div>
        ))}
      </section>
      <div className="desk">
        <section className="queue">
          <h3>跟进队列　{visible.length}</h3>
          <input
            aria-label="搜索"
            placeholder="搜索公司、联系人或邮箱"
            value={search}
            onChange={(e) => filter(e.target.value)}
          />
          {visible.map((t) => (
            <button
              key={t.id}
              className={active.id === t.id ? "picked" : ""}
              onClick={() => pick(t.id)}
            >
              <div className="line">
                <b>{t.company}</b>
                <em className={t.due < data.today ? "late" : ""}>
                  {t.due < data.today ? "逾期" : "今天"}
                </em>
              </div>
              <p>
                {t.contact}　·　{t.due}
              </p>
              <small>{t.note || "暂无沟通记录"}</small>
            </button>
          ))}
          {!visible.length && <p>暂无匹配的任务</p>}
        </section>
        {active ? (
          <Editor
            key={active.id + "-" + active.version}
            item={active}
            {...{ data, run, busy }}
          />
        ) : (
          <section>
            <h2>{search ? "试试其他关键词" : "暂无待审任务"}</h2>
            <a href="#customers">查看客户档案 →</a>
          </section>
        )}
      </div>
    </>
  );
}

function Studio() {
  const [state, set] = useState(null),
    [msg, notify] = useState(""),
    [busy, lock] = useState(false);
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
        (!["dashboard", "deals", "desk"].includes(key) && route.includes("?"))
      ) {
        route = key = "desk";
      }
      if (key === "desk" && data.role === "manager") route = key = "dashboard";
      if (
        data.role === "manager" &&
        ["customers", "outbox", "executions", "profile"].includes(key)
      )
        route = key = "dashboard";
      const page = ["desk", "models", "login", "register"].includes(key)
        ? {}
        : await request(route);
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
      else if (result.location === "/outbox") location.hash = "outbox";
      await load(result.message);
    } catch (e) {
      notify(e.message);
      if (e.status === 401) location.hash = "login";
    } finally {
      lock(false);
    }
  }
  if (!state) return <main>正在加载…</main>;
  if (state.error)
    return (
      <main>
        <article>{state.error}</article>
        <a href="#desk">返回工作台</a>　
        {state.paused ? (
          <button onClick={() => run("logout")}>退出登录</button>
        ) : (
          <a href="#login">登录</a>
        )}
      </main>
    );
  const { data, key, page, route, seq } = state;
  const admin = data.role === "admin",
    manager = data.role === "manager",
    demo = data.role === "demo";
  const groups = [
    [
      "销售业务",
      [
        !manager && "desk",
        "dashboard",
        !manager && "customers",
        "deals",
        !manager && "outbox",
      ],
    ],
    [
      "数字员工",
      [
        "agent",
        "program",
        "workflow",
        !manager && "executions",
        "knowledge",
        "models",
      ],
    ],
    [
      "组织与运营",
      [
        (admin || manager) && "team",
        (admin || data.operator) && "billing",
        data.operator && "platform",
      ],
    ],
  ];
  const [title, Screen] = pages[key];
  const ctx = { data, page, run, busy, admin };
  return (
    <App.Provider value={ctx}>
      <aside>
        <h2>
          <i>↗</i> AI Sales
        </h2>
        <div className="tenant">
          {data.company}
          <small>
            {data.name} · {roles[data.role]}
          </small>
        </div>
        <nav>
          {groups.map(
            ([name, items]) =>
              items.some(Boolean) && (
                <React.Fragment key={name}>
                  <small>{name}</small>
                  {items.filter(Boolean).map((k) => (
                    <a className={k === key ? "on" : ""} key={k} href={"#" + k}>
                      {pages[k][0]}
                    </a>
                  ))}
                </React.Fragment>
              ),
          )}
        </nav>
        {demo ? (
          <>
            <button disabled={busy} onClick={() => run("switch")}>
              ⇄ 切换演示企业
            </button>
            <a href="#login">登录 / 注册企业</a>
          </>
        ) : (
          <button disabled={busy} onClick={() => run("logout")}>
            退出登录
          </button>
        )}
      </aside>
      <main>
        <small>
          {data.today}　 /　 {data.live ? "真实邮件渠道" : "仅模拟发送"}　 /　{" "}
          {data.enabled ? "员工运行中" : "员工已暂停"}
        </small>
        <div className="line">
          <h1>{title}</h1>
          {["desk", "customers"].includes(key) && (
            <button
              disabled={busy || !data.enabled}
              onClick={() => run("scan")}
            >
              ↻　扫描到期客户
            </button>
          )}
          {key === "program" && <a href="#workflow">设置定时扫描 →</a>}
          {key === "outbox" && <button onClick={() => load()}>刷新状态</button>}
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
    </App.Provider>
  );
}
createRoot(document.getElementById("app")).render(<Studio />);
