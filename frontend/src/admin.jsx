import React, { useState } from "react";
import {
  useApp,
  Field,
  Form,
  money,
  Table,
  Stats,
  roles,
  Empty,
} from "./common";
export function Knowledge() {
  const { page: p, admin } = useApp();
  return (
    <>
      <p>
        匹配沟通摘要中最长的关键词。资料正文会原样引用，请只发布可对外分享的内容。
      </p>
      {admin && (
        <details>
          <summary>＋ 新增产品说明</summary>
          <Form path="knowledge">
            <Field name="title" label="标题" maxLength={60} />
            <Field name="keyword" label="关键词" maxLength={30} />
            <Field
              name="content"
              label="对客说明"
              type="textarea"
              maxLength={500}
            />
            <button>保存草稿</button>
          </Form>
        </details>
      )}
      <Empty rows={p.articles} />
      {p.articles.map((a) => (
        <section key={a.id}>
          <h3>
            {a.title} · {a.published ? "已发布" : "草稿"}
          </h3>
          <small>关键词　{a.keyword}</small>
          <pre>{a.content}</pre>
          {admin && (
            <Form
              path="knowledge"
              warning="更新会拦截旧版排队邮件。下架会撤销引用该资料的草稿，是否继续？"
            >
              <button name="id" value={a.id}>
                {a.published ? "下架" : "发布"}
              </button>
            </Form>
          )}
        </section>
      ))}
    </>
  );
}
export function Team() {
  const { page: p, admin, data } = useApp();
  return (
    <>
      <p>
        {data.plan.plan}　·　席位上限 {data.plan.seats}
      </p>
      {admin && (
        <details>
          <summary>＋ 添加成员</summary>
          <Form path="team">
            <Field name="name" label="姓名" />
            <Field name="team" label="团队" value={data.team} />
            <Field
              name="role"
              options={[
                ["sales", "销售"],
                ["manager", "主管"],
              ]}
              label="角色"
            />
            <Field name="email" type="email" label="邮箱" />
            <Field
              name="password"
              type="password"
              label="初始密码"
              minLength={8}
              maxLength={128}
            />
            <button>添加成员</button>
          </Form>
        </details>
      )}
      <section>
        <Table
          headers={[
            "姓名",
            "邮箱",
            "团队",
            "角色",
            "客户",
            "待审",
            "状态",
            "操作",
          ]}
          rows={p.members.map((m) => [
            m.name,
            m.email,
            m.team,
            roles[m.role],
            m.total,
            m.pending,
            m.active ? "正常" : "停用",
            admin && m.role !== "admin" ? (
              <Form
                path={"team/" + m.id + "/toggle"}
                warning={"确认更改 " + m.name + " 的账号状态？"}
              >
                <button>{m.active ? "停用" : "恢复"}</button>
              </Form>
            ) : null,
          ])}
        />
      </section>
    </>
  );
}
export function Platform() {
  const { page: p, data } = useApp();
  return (
    <>
      {p.rows.map((w) => (
        <details key={w.id}>
          <summary>
            #{w.id}　{w.name}　{w.paused ? "暂停" : "正常"}　{w.plan}　席位{" "}
            {w.used}/{w.seats}　已批准 {w.approvals}
          </summary>
          {w.id !== data.tenant && (
            <Form
              path="platform"
              warning="暂停会阻止访问及排队发送，请核实后继续。"
            >
              <input type="hidden" name="tenant" value={w.id} />
              <Field
                label="套餐"
                name="plan"
                options={["试用版", "团队版", "企业版"]}
                value={w.plan}
              />
              <Field
                label="席位"
                name="seats"
                type="number"
                min={w.used || 1}
                max={10000}
                value={w.seats}
              />
              <label>
                <input
                  name="paused"
                  type="checkbox"
                  defaultChecked={!!w.paused}
                />{" "}
                暂停服务
              </label>
              <Field name="reason" label="变更原因" maxLength={160} />
              <button>保存变更</button>
            </Form>
          )}
        </details>
      ))}
      <section>
        <h2>最近 30 条操作</h2>
        <Table
          headers={["时间", "操作员", "企业", "原配置", "新配置", "原因"]}
          rows={p.logs.map((e) => [
            e.changed_at,
            e.operator_id,
            e.tenant_id,
            e.previous,
            e.current,
            e.reason,
          ])}
        />
      </section>
    </>
  );
}
function Issue({ w, month }) {
  const [price, set] = useState(0);
  return (
    <details>
      <summary>
        {w.name}　{w.plan}　{w.seats} 席
      </summary>
      <Form path="billing" warning="确认按当前单价和席位生成本月账单？">
        <input type="hidden" name="tenant" value={w.id} />
        <input type="hidden" name="seats" value={w.seats} />
        <input type="hidden" name="plan" value={w.plan} />
        <input type="hidden" name="period" value={month} />
        <Field
          label="每席位月价（元）"
          name="price"
          type="number"
          min="0"
          step="0.01"
          onChange={(e) => set(Number(e.target.value))}
        />
        <p>合计　{money(Math.round(price * 100) * w.seats)}</p>
        <button name="action" value="issue">
          生成账单
        </button>
      </Form>
    </details>
  );
}
export function Billing() {
  const { page: p, data } = useApp();
  return (
    <>
      <Stats
        items={{
          本月待收: money(p.totals.open),
          已登记收款: money(p.totals.paid),
          有效账单: money(p.totals.open + p.totals.paid),
        }}
      />
      <p>{p.month}　·　内部对账，不执行扣款或开票。</p>
      {p.targets.map((w) => (
        <Issue key={w.id} w={w} month={p.month} />
      ))}
      <h2>历史账单</h2>
      <Empty rows={p.bills} />
      {p.bills.map((b) => (
        <details key={b.id}>
          <summary>
            #{b.id}　{b.name}　{b.period}　{money(b.seats * b.price)}　
            {{ open: "待收款", paid: "已收款", void: "已作废" }[b.state]}
          </summary>
          <p>
            {b.plan} · {b.seats} 席 × {money(b.price)}　{b.issued}　{b.updated}
          </p>
          {data.operator && (
            <p>
              出账人 #{b.issuer}　{b.operator_id && "处理人 #" + b.operator_id}
              　{b.memo}
            </p>
          )}
          {data.operator &&
            b.tenant_id !== data.tenant &&
            b.state === "open" && (
              <Form path="billing" warning="此处理不能撤回，请核实凭据与账单。">
                <input type="hidden" name="id" value={b.id} />
                <Field label="凭据编号或作废原因" name="memo" maxLength={120} />
                <button name="action" value="paid">
                  登记已收款
                </button>{" "}
                <button name="action" value="void">
                  作废
                </button>
              </Form>
            )}
        </details>
      ))}
    </>
  );
}
export function Login({ register }) {
  return (
    <section className="login">
      <Form path={register ? "register" : "login"}>
        {register && (
          <>
            <Field name="company" label="企业名称" />
            <Field name="name" label="管理员姓名" />
          </>
        )}
        <Field label="账号邮箱" name="email" type="email" />
        <Field
          label="密码"
          name="password"
          type="password"
          minLength={8}
          maxLength={128}
        />
        <button>{register ? "创建企业" : "登录"}</button>　
        <a href={register ? "#login" : "#register"}>
          {register ? "登录已有账号" : "注册企业"}
        </a>
      </Form>
    </section>
  );
}
