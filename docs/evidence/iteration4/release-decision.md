# AI Sales 第四阶段验收与商业化试点分项发布决策报告（R01–R08）

- **验收日期**：2026-12-21
- **第三阶段冻结基线（R01）**：`8e8c169`（`chore(release): freeze iteration 3 outbound, priority & monitoring baseline (R01)`）
- **数据库迁移头版本**：`0011_iteration4_scale_policy`（从 `0010_outbound_monitoring` 平滑升级，含 `agent_feedback` 日期回填、试点上限 20 封钳制与高并发索引，支持重复幂等执行）
- **参照文档**：[第四阶段执行计划](../../iteration-4-plan.md)

---

## 一、审查缺陷（F1–F7）与任务（R01–R08）闭环清单

| 缺陷 / 任务 | 修复与交付要点 | 自动化 / 实测证据 |
|---|---|---|
| **R01** 版本冻结 | 第三阶段完整纳入冻结提交 `8e8c169`，洁净库初始化、`0009 -> 0010`、重复迁移及原始浏览器回归 9/9 通过。 | 提交 `8e8c169` |
| **F1 / R02** 外发统一策略 | 审批（`approve_task`）、Worker（`dispatch`）与 `cli pilot-check` 共用 `ai_sales/services/outbound.py::evaluate_live_outbound_gate`：空白名单一律拒发、单日试点限额硬顶 20 封、缺失/错配单租户 SMTP 身份或租户/订阅/全局暂停均统一拦截；21 个并发任务争用 20 个名额实测仅发出 20 封、第 21 封取消。 | `tests/test_iteration4_acceptance.py`（SQLite + PG16） |
| **F5 / R02** 暂缓联系约束 | `feedback_wait` 与 `sent_today` 默认在审批与发送前均拦截（409）；确需例外须显式勾选并填写 3–200 字原因写入审计与 `message.hold_override_reason` / `approved_feedback_id`；Worker 发送前排除本条投递（`exclude_task_id`）后重算联系资格，排队后新增暂缓反馈立即拦截取消。 | `tests/test_iteration4_acceptance.py` |
| **F2 / R03** 工作台状态一致性 | `frontend/src/main.jsx` 移除旧任务回退，筛选/搜索/翻页后仅编辑当前可见列表任务，空结果或接口失败立即清空旧编辑区并显示错误重试；引入请求序号防慢响应乱序覆盖；未保存改稿切换时先弹确认提示；无头 Chrome 浏览器 E2E 扩充至 10 场景全绿。 | [browser/report.json](browser/report.json) |
| **F3 / R04** 多租户监控隔离 | `ai_sales/services/monitoring.py` 严格区分 `scope="tenant"` 与 `scope="platform"`；两租户测试中租户 B 的投递积压、unknown、LLM 预占变化对租户 A 计数影响为 0；企业管理员禁止访问 `scope=platform`（403），且隐藏 Worker 主机/PID 与平台内部暂停原因。 | `tests/test_iteration4_acceptance.py` |
| **F4 / R04** 灾备目标保护 | `ai_sales/services/recovery.py` 写入前执行物理目标身份校验（PostgreSQL 跨连接会话咨询锁探测拦截同库异账号/别名/参数；`pg_catalog.pg_class` 拦截任意角色建表的非空目标；移除 `pg_restore --clean`）；校验 17 张核心表（含 `system_flag`）；恢复副本默认关闭 `flow.live` 并开启全局暂停，列出待核对回执与分阶段耗时。 | [r04-pg16-recovery-guard.json](r04-pg16-recovery-guard.json) |
| **F6 / R05** 评测可信度与预算 | `ai_sales/evals/live_eval.py` 独立记录 `execution_mode`、`live_calls_succeeded`、`technical_quality_passed`、`human_signoff_status`；替身调用永不标为真实模型验证通过；全超时、缺 `usage`、预算耗尽均判失败；规划/问句/完整草稿每次调用前预留预算且 HTTP 强制携带 `max_tokens`（1 Token 预算执行 0 次调用）；12 组完整草稿匿名盲评表与映射密钥强制分文件导出。 | `tests/test_iteration4_acceptance.py` |
| **F7 / R06** 容量分页与主管看板 | `priority.py` 与主管驾驶舱共用 SQL `priority_sql_expressions`，先在数据库按权限筛选、稳定排序、SQL `LIMIT/OFFSET` 分页，再仅对当前页加载详情，提供 `GET /api/v1/tasks/{tid}` 按需拉取；`count_deferred_customers` 与 `waiting_review` 以 `agent_feedback(tenant_id, review_on, customer_id)` 索引半连接驱动；前端工作台增加分页控件，125 条待办翻页至第 101–125 条零重复零遗漏，四项主管指标与销售队列完全一致。 | [r06-capacity-100k-pg16.json](r06-capacity-100k-pg16.json) |
| **R07** 试用包与恢复时间线 | 生成 50 条匿名待办排序评审包（含前 10 条清单与 2 名销售独立盲评打分栏，当前标记为待人工评审）；完成模拟紧急暂停、unknown 投递注入、隔离备份恢复、恢复后自动停发与待核对回执识别全链路时间线演练。 | [r07-sales-priority-trial-50.json](r07-sales-priority-trial-50.json)、[r07-recovery-timeline-drill.json](r07-recovery-timeline-drill.json) |

---

## 二、第四阶段实测数据汇总

| 验证项目 | 环境与范围 | 实测结果 |
|---|---|---|
| 代码规范 & 类型 & 构建 | `ruff` / `mypy`（62 源文件） / Vite 5.4.21 | **全部通过（0 错误）** |
| 离线确定性 AI 评测 | `python3 -m ai_sales.cli eval` | **188 / 188（100.0%）** |
| **PostgreSQL 16 + Redis 7 全量测试** | Docker `postgres:16-alpine`（`sales_migrator` + 最小权限 `sales_app NOSUPERUSER NOBYPASSRLS` + `FORCE RLS`）+ `redis:7-alpine` | **142 / 142 通过（0 失败，0 跳过）** |
| **无头 Chrome 浏览器 E2E 回归** | `tools/browser_e2e.py`（10 场景，含 F2/R03-01/A6-07/AG-01） | **10 / 10 通过** |
| **10 万客户 PostgreSQL 16 压测** | 2 租户 × 50,000 客户 = **100,000 客户**，20 并发线程，15 秒突发压测（`FORCE RLS`） | 2,031 次查询 **0 错误（0.0%）**；总体 P95 **334.03 ms**（列表 P95 **99.33 ms**、搜索 P95 **113.44 ms**、优先级第 1 页 P95 **406.66 ms**、第 3 页 #101–150 P95 **356.16 ms**、主管看板 P95 **129.71 ms**） |
| **PostgreSQL 16 隔离恢复与保护** | 物理身份探测 + 异角色非空拒绝 + `pg_dump`/`pg_restore`（无 `--clean`） | 同库异账号已拒、非空目标已拒；17/17 核心表哈希一致（备份 143.79 ms / 恢复 257.15 ms），恢复后默认冻结外发 |

> **证据边界说明（严禁夸大）**：
> 1. 10 万客户压测本次在本地 Docker 容器执行了 15 秒 20 并发压测验证索引与延迟（P95 = 334 ms），**30 分钟连续稳定性浸泡压测**须在独立预发环境运行 `python3 tools/capacity_bench.py --duration-seconds 1800` 后补齐。
> 2. 灾备演练为隔离单机逻辑备份/恢复，**生产级 PostgreSQL WAL 归档 + PITR 物理恢复（目标 RPO ≤ 15 分钟、RTO ≤ 60 分钟）**须在生产数据库基础设施上实测签收。

---

## 三、三项独立商业化发布决策（R08）

### 决策 1：内部模拟试用（脱敏数据）
- **放行结论**：**GO（建议放行）**
- **依据**：R01–R04 全部 P0 缺陷回归通过（含浏览器 10/10 与 PostgreSQL 16 142/142）；模拟模式下不接触真实 SMTP 凭据与真实外部收件人。
- **前提约束**：模拟环境严禁注入真实 SMTP 凭据；使用脱敏/合成客户数据。
- **责任人**：技术负责人 / 测试负责人

### 决策 2：真实模型上线（`qwen3.8-omni-flash` / `deepseek-v4.1-flash-1017`）
- **放行结论**：**HOLD（部分实测完成，仍暂停上线，继续本地规则规划）**
- **已完成的真实模型实测证据（`deepseek-v4.1-flash-1017` @ 阿里云北京 MaaS）**：
  - 全链路应用接口实测（[r05-deepseek-app-e2e.json](r05-deepseek-app-e2e.json)）：加密保存连接、4 场景探针（`draft`/`quote`/`demo` 通过，`trial` 在关闭思考模式下判为 `clarify`，开启思考模式下通过）、任务规划、Token 实时结算（9 次调用平均延迟 706.7 ms、0 失败）及硬预算 100 Token 拦截（0 次网络出站）均完成实测。
  - R05 三轮 12 场景真实调用（[r05-deepseek-v4.1-flash-1017-live-eval.json](r05-deepseek-v4.1-flash-1017-live-eval.json)）：108/108 次真实 HTTP 调用成功（0 超时、0 缺失 `usage`、累计 17,541 Tokens、P95 1,638.76 ms），规划通过率 100%、问句通过率 100%、防注入 100%、来源覆盖率 100%、完整草稿合格率 **88.89%（32/36）**；但因 `s07_quote_objection` 委婉拒绝折扣时复述了“折扣”字样触发严格关键词护栏（3 次）及第 3 轮 1 次格式未过，`technical_quality_passed` 诚实记为 `false`。
  - 已独立导出 10 条匿名完整草稿盲评表（[r05-deepseek-blind-review-sheet.json](r05-deepseek-blind-review-sheet.json)，零模型名）与隔离映射文件（[r05-deepseek-blinding-key.json](r05-deepseek-blinding-key.json)）。
- **仍缺失的放行前置证据（当前状态：未验证）**：
  - `qwen3.8-omni-flash` 同样本三轮真实对照报告：**未验证**；
  - `deepseek-v4.1-flash-1017` 针对 `s07` 拒绝折扣话术、非思考模式 `trial` 意图稳定性及 `s01` 客我公司名混淆的提示词微调与复测：**待优化**；
  - 2 名销售独立盲评 + 销售主管复核签字（要求合格完整草稿 ≥ 85%、来源覆盖 ≥ 95%、无依据商业承诺 = 0）：**未验证（`pending_human_signoff`）**。
- **责任人**：AI 后端负责人 / 销售主管

### 决策 3：单企业受控真实邮件试点（白名单 + 单日 ≤ 20 封 + 逐封人工审批）
- **放行结论**：**HOLD（未验证 — 技术护栏就绪，待业务与运维前置签收）**
- **缺失证据（当前状态：未验证）**：
  - 决策 2（真实模型质量与盲评签核）或明确批准“仅本地规则”试点范围：**未验证**；
  - R07 两名销售独立评审 50 条匿名待办（前 10 条至少 8 条一致认可）：**未验证**（评审包已就绪于 [r07-sales-priority-trial-50.json](r07-sales-priority-trial-50.json)）；
  - 预发环境 20 并发持续 30 分钟容量浸泡测试与生产 WAL PITR 恢复实测：**未验证**；
  - 单试点企业正式授权、专属域名 SPF/DKIM/DMARC 核验与非空收件白名单审批：**未验证**。
- **责任人**：产品负责人 / 运维负责人 / 销售负责人

---

## 四、回退基线、告警接收与紧急暂停手册

- **安全回退版本**：第三阶段冻结基线 `8e8c169`（模型与提示词配置支持管理员在工作台一键回退 `POST /api/v1/agent/rollback`）。
- **告警接收人配置要求**：生产启用前须将 Prometheus（`/api/v1/metrics`）与 `python3 -m ai_sales.cli monitor --fail-on-alert` 接入值班告警群，指定主备接收人（后端值班 + 运维值班 + 销售试点负责人）。
- **三层紧急暂停演练记录（已验证通过）**：
  1. 环境变量：`SALES_OUTBOUND_EMERGENCY_STOP=true`（全平台立即停发）；
  2. 平台运营：`POST /api/v1/platform/outbound-pause`（需填写原因，写入审计，租户侧不泄露内部运营原因）；
  3. 单租户管理员：`POST /api/v1/outbound-policy` 启用 `emergency_paused=on`（立即拦截新审批并取消排队邮件）；
  4. `unknown` 投递严禁自动重试，须在邮件服务商后台核对回执后于发件箱人工确认。
