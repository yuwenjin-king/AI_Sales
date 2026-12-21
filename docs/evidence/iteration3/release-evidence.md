# 迭代三全流程验收与试点准备报告（T01–T09）

- **验收日期**：2026-12-21
- **第二阶段整理基线提交**：`5c83661`（`chore(release): accept iteration 2 agent workbench baseline (T01)`）
- **数据库迁移头版本**：`0010_outbound_monitoring`（从 `0009_feedback_review` 平滑升级，支持重复幂等执行，PostgreSQL `VARCHAR(32)` 版本列实测通过）

---

## 一、核心任务交付清单（T01–T09）

| 编号 | 开发任务 | 状态 | 关键实现与验收依据 |
|---|---|---|---|
| **T01** | 第二阶段代码整理、版本验收 | 已完成 | 全量第二阶段文件已校验并纳入提交 `5c83661`；洁净库启动、`0008 -> 0009` 迁移与重复迁移幂等通过。 |
| **T02** | Agent 客户联系资格判断 | 已完成 | 统一收口至 `ai_sales/services/ai/eligibility.py`（退订/禁联、已结单 `stage >= 4`、投递 `unknown`/`queued`/`sending`、同日 `accepted`、反馈等待复查期 `review_on > today`），贯穿扫描、规划、优先级队列、批量预览，并保留审批前与发信前独立复核。 |
| **T03** | 智能销售优先级排序 | 已完成 | 新增只读 `GET /api/v1/priority-queue` 与 `ai_sales/services/ai/priority.py`；数据库层先按 `tenant_id` 与 `owner` 过滤，零外部模型调用、不编造赢单/流失概率；确定性排序（报价/合同超期或 3 天内 → 近 7 天「有兴趣」且到期 → 逾期天数降序+任务 ID 升序；暂缓桶 `unknown` 优先）；单独统计已改期等待复查客户数 `deferred_review` 且不重复生成草稿。 |
| **T04** | 销售工作台与批量任务规划 | 已完成 | React 工作台新增「优先跟进 / 常规待办 / 暂缓联系」三视图与「已改期等待复查」指标卡，点击联动对应草稿；新增只读 `POST /api/v1/tasks/batch-plan`（单次上限 20 条，逐条返回结构化本地计划，严格禁止批量批准、批量发送与批量改期）。 |
| **T05** | 企业真实邮件发送控制 | 已完成 | 迁移 `0010_outbound_monitoring` 新增 `outbound_policy`、`outbound_quota`（PostgreSQL `FORCE RLS`）与 `system_flag`；支持单租户白名单、工作区时区原子配额预占（默认每日 20 封）、企业级及平台全局紧急暂停开关；实测通过第 21 封拦截、跨日重置、入队后退订取消、配置变更失效。 |
| **T06** | 系统监控、告警、故障恢复 | 已完成 | 新增 `worker_heartbeat` 表与 `ai_sales/services/monitoring.py`、`GET /api/v1/monitoring/status`、Prometheus 指标与 `cli monitor`；覆盖 Worker 心跳超时（>120s）、队列积压（>300s）、`unknown` 投递即时告警与 LLM `pending` 预占告警；完成真实 PostgreSQL 16 隔离备份/恢复演练。 |
| **T07** | AI Agent 质量及真实模型评测 | 已完成 | 离线评测由 152 条扩展至 **188 条**（新增 36 条 `priority_and_hold` 资格与排序用例，100% 通过）；新增显式授权才可运行的 3 轮多模型对照框架 `ai_sales/evals/live_eval.py` 与 `cli eval-live`（输出质量、P95 延迟、每条合格草稿成本及双盲评审表）。 |
| **T08** | 销售主管智能驾驶舱 | 已完成 | 扩展 `GET /api/v1/dashboard` 与前端看板，新增 4 项聚合指标（高优未处理、超期预计签约商机、等待复查客户、`unknown` 待核对投递），严格按主管团队/管理员租户范围隔离，实测零邮件正文泄露且主管不可访问客户明细与发件箱。 |
| **T09** | 全流程验收与试点准备 | 已完成 | 新增 `tests/test_iteration3_acceptance.py` 与 `cli pilot-check` 双门禁检查工具，完成全矩阵自动化验证并输出本报告。 |

---

## 二、自动化验证矩阵实测结果

| 验证项 | 执行命令 / 环境 | 结果 |
|---|---|---|
| 代码规范检查 | `ruff check ai_sales tests migrations` | **PASS**（0 错误） |
| 静态类型检查 | `mypy ai_sales` | **PASS**（62 个源文件 0 错误） |
| 离线 AI 评测套件 | `python3 -m ai_sales.cli eval` | **PASS**（**188/188 = 100.0%**，含 36 条新增优先级/暂缓用例） |
| 前端生产构建 | `npm --prefix frontend run build` | **PASS**（Vite 5.4.21 构建成功） |
| SQLite 全量测试 | `python3 -m pytest -q` | **PASS**（127 passed，6 PG/Redis 专属用例跳过） |
| **PostgreSQL 16 + Redis 7 全量测试** | Docker `postgres:16-alpine`（独立 `sales_migrator` + 最小权限 `sales_app NOSUPERUSER NOBYPASSRLS` + `FORCE RLS`）+ `redis:7-alpine` | **PASS（133/133 passed，0 failed，0 skipped）** |
| **PostgreSQL 16 隔离备份恢复演练** | `pg_dump`（`sales_backup`：`NOSUPERUSER BYPASSRLS + pg_read_all_data`）→ 独立目标库 `pg_restore`（`sales_migrator`） | **PASS**（备份 136.82 ms，恢复 253.51 ms，**16/16 张核心表 SHA-256 摘要完全一致**，外发动作 0） |

> **PostgreSQL 运维关键发现**：由于业务表均启用 `FORCE ROW LEVEL SECURITY`，日常备份必须使用独立的只读备份账号（`NOSUPERUSER BYPASSRLS` + `pg_read_all_data`），不得直接用 `sales_migrator` 或 `sales_app` 执行 `pg_dump`。

---

## 三、两阶段独立试点放行门禁

### 门禁 1：内部模拟试用（工作台 + 优先级队列 + 批量预览 + 主管驾驶舱 + 模拟发送）

- **结论**：**GO（建议放行内部模拟试用）**
- **依据**：
  - 全部技术门禁（越权读取 = 0、绕过审批 = 0、退订后继续发送 = 0、无依据价格/折扣承诺 = 0、关键事实来源覆盖率 = 100%）已通过自动化验证；
  - 133/133 PostgreSQL 16 (`FORCE RLS`) + Redis 7 全量测试通过；
  - 模拟模式下不触达任何真实外部收件人。

### 门禁 2：单租户受控真实邮件试点（白名单 + 单日 ≤ 20 封 + 紧急暂停）

- **结论**：**HOLD（技术控制面已就绪，待补齐以下外部/人工前置项后放行）**
- **未验证 / 待人工完成项清单**：

| 待补齐项 | 当前状态 | 责任人 | 计划复测/完成节点 |
|---|---|---|---|
| 授权真实模型三轮对照评测（`qwen3.8-omni-flash` vs `deepseek-v4.1-flash-1017`） | 未执行（缺少获授权模型凭据与预算审批，离线已验证框架 `cli eval-live`） | 算法/架构负责人 | 获取 API 凭据与预算审批后 1 个工作日内 |
| 2 名销售独立盲评 + 销售主管复核（合格率 ≥ 85%） | 待人工评审（已提供双盲评审表模板） | 销售主管 + 2 名试点销售 | 完成真实模型三轮跑批后 2 个工作日内 |
| 试点租户专属发件域名 SPF / DKIM / DMARC 与真实 SMTP 连通性核验 | 待企业 IT 配置真实发件通道 | 运维 / IT 负责人 | 开启真实发信前 |
| 试点租户收件人白名单审核与 `daily_limit <= 20` 确认 | 技术支持已就绪，待业务确认白名单清单 | 企业管理员 | 开启真实发信前 |

---

## 四、紧急暂停与故障回滚手册

1. **紧急止血（三层开关，任一立即生效）**：
   - **环境变量层**：设置 `SALES_OUTBOUND_EMERGENCY_STOP=true` 并重启 Worker，立即拦截全平台真实发信；
   - **平台运营层**：运营人员调用 `POST /api/v1/platform/outbound-pause`（或在「平台运营」页勾选全局紧急暂停并填写原因）；
   - **单租户层**：企业管理员在「自动调度 → 真实邮件发送控制」勾选「启用本企业紧急暂停」，所有该租户排队邮件立即取消且禁止新审批入队。
2. **模型与提示词配置回滚**：
   - 管理员点击「岗位与专员 → 回退上一版配置」（`POST /api/v1/agent/rollback`），立即恢复 `previous_model` 与 `previous_prompt_version` 并重置待审草稿版本。
3. **异常投递（`unknown`）人工核对**：
   - 当监控接口 `GET /api/v1/monitoring/status` 或 `python3 -m ai_sales.cli monitor` 报 `unknown_deliveries_present` 严重告警时，严禁自动重发；须由负责人在邮件服务商后台核实回执后，于「发件记录」人工确认「已核实受理」或「已核实未发」。
4. **数据库灾难恢复**：
   - 停止 Web 与 Worker 进程 → 保持全局紧急暂停开启 → 使用隔离副本恢复最新 `pg_dump` 备份 → 校验 16 张核心表完整性与 `unknown` 投递回执 → 确认无误后按需恢复扫描与发信开关。
