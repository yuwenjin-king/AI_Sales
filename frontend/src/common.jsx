import React, { createContext, useContext } from "react";
export const App = createContext(null);
export const useApp = () => useContext(App);
export const money = (cents) =>
  "¥" +
  (cents / 100).toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
export const roles = {
  admin: "企业管理员",
  manager: "销售主管",
  sales: "销售",
  demo: "演示销售",
  guest: "未登录",
};
export const labels = {
  queued: "等待发送",
  sending: "提交中",
  accepted: "渠道已受理",
  unknown: "待核对",
  failed: "发送失败",
  cancelled: "已撤销",
  simulated: "模拟发送",
};
export function Form({ path, warning, children }) {
  const { run, busy } = useApp();
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        const btn = event.nativeEvent.submitter;
        const msg = btn?.dataset.warning || warning;
        if (busy || (msg && !confirm(msg))) return;
        const fields = new FormData(event.currentTarget);
        if (btn?.name) fields.set(btn.name, btn.value);
        run(path, fields);
      }}
    >
      <fieldset disabled={busy}>{children}</fieldset>
    </form>
  );
}
export function Field({
  label,
  name,
  value = "",
  type = "text",
  options,
  optional,
  ...attrs
}) {
  const p = { name, required: !optional, defaultValue: value, ...attrs };
  return (
    <label>
      {label}
      {options ? (
        <select {...p}>
          {options.map((o) => {
            const [key, text] = Array.isArray(o) ? o : [o, o];
            return (
              <option key={key} value={key}>
                {text}
              </option>
            );
          })}
        </select>
      ) : type === "textarea" ? (
        <textarea rows="3" {...p} />
      ) : (
        <input type={type} {...p} />
      )}
    </label>
  );
}
export function Stats({ items }) {
  return (
    <section className="stats">
      {Object.entries(items).map(([key, v]) => (
        <div key={key}>
          {key}
          <strong>{v}</strong>
        </div>
      ))}
    </section>
  );
}
export function Table({ headers, rows }) {
  return (
    <div className="table">
      <table>
        <thead>
          <tr>
            {headers.map((h) => (
              <th key={h}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>
              {row.map((v, j) => (
                <td key={j}>{v}</td>
              ))}
            </tr>
          ))}
          {!rows.length && (
            <tr>
              <td colSpan={headers.length}>暂无数据</td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
export function Empty({ rows, text = "暂无记录" }) {
  return !rows.length ? <section>{text}</section> : null;
}
export async function fetchJson(path, options) {
  const res = await fetch("/api/v1/" + path, options);
  let data = {};
  try {
    data = await res.json();
  } catch {
    data = {};
  }
  if (!res.ok) {
    if (res.status === 401) location.hash = "login";
    throw Object.assign(new Error(data.message || `请求失败（HTTP ${res.status}）`), {
      status: res.status,
      result: data,
    });
  }
  return data;
}
export function Pager({ meta, base }) {
  if (!meta || meta.pages <= 1) return null;
  const page = meta.page || 1;
  const sep = base.includes("?") ? "&" : "?";
  return (
    <div className="line pager">
      <small>
        第 {page} / {meta.pages} 页 · 共 {meta.total} 条
      </small>
      <div className="btn-group">
        {page > 1 ? (
          <a className="btn-secondary" href={`#${base}${sep}page=${page - 1}`}>
            上一页
          </a>
        ) : (
          <button className="soft" disabled>
            上一页
          </button>
        )}
        {page < meta.pages ? (
          <a className="btn-secondary" href={`#${base}${sep}page=${page + 1}`}>
            下一页
          </a>
        ) : (
          <button className="soft" disabled>
            下一页
          </button>
        )}
      </div>
    </div>
  );
}
