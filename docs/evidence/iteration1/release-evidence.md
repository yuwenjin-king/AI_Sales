# 迭代一验收与内部模拟试点放行记录

- 日期：2026-12-18
- 应用版本：1.0.0
- 代码版本：见 [browser/report.json](browser/report.json) 的 `version.git_commit`、`version.git_dirty`
- 验收范围：A1 多租户权限、A2 人工审批、A3 事务与去重、A4 故障处理、A5 AI 预算、A6 发布回归
- 当前结论：**A1–A6 自动化技术验收通过，允许进入内部模拟演练准备；内部销售人工演练与业务签认尚未执行，真实外发未放行。** 按路线图“没有验收证据的项目保持未完成”，在销售负责人完成脱敏数据演练并签认前，不将本轮标记为内部销售试点正式放行。

## 1. 企业范围、数据与负责人

| 项目 | 记录 |
|---|---|
| 企业范围 | 仅隔离测试环境。浏览器回归使用临时 SQLite 库，第一企业 `tenant_id=3`、第二企业 `tenant_id=4`；PostgreSQL 回归每用例独立 schema，覆盖同一租户编号范围 |
| 数据范围 | 全部为合成企业、联系人和跟进摘要（`example.com` / `example.org`），不含真实客户、个人信息、生产密钥或真实邮箱凭据 |
| 网络范围 | 仅本机回环：Uvicorn、Chrome DevTools Protocol、Mock 模型端点、本地自签名 TLS SMTP 收件池；未连接外部模型或真实邮件服务商 |
| 技术验收负责人 | AI Sales 迭代一研发与测试负责人（团队角色） |
| 测试执行 | `python3 tools/browser_e2e.py` 与下述 pytest / 静态检查命令 |
| 业务演练负责人 | 销售负责人（待使用脱敏数据完成演练并签认） |
| 运维负责人 | 平台运维负责人（待生产部署前核对角色、密钥和网络策略） |

## 2. 验收结果与证据

| 编号 | 验收结果 | 主要证据 |
|---|---|---|
| A1 数据库与迁移 | 通过（本地自动化） | `tests/test_migrations.py`、`tests/test_runtime_roles.py`：空库建库、0005→0006→head 升级与重复升级无变更；`sales_init` / `sales_migrate` / `sales_app` 分离；运行角色可写审计但 UPDATE/DELETE/TRUNCATE、改表、删触发器失败；CI 角色不符用例失败；两租户交替使用池连接无串读串写 |
| A2 人工审批 | 通过（本地自动化） | `tests/test_iteration1_acceptance.py`：审批快照绑定租户、销售、客户、收件地址、渠道、发件配置版本、主题/正文/内容摘要；API Token、主管、停用销售、演示/访客不能代批；改稿、改地址、转移客户后旧审批失效，重新审批可复用唯一发送任务；前端新增“保存草稿”与客户邮箱编辑入口 |
| A3 事务与去重 | 通过（SQLite + PostgreSQL） | `uw_message_task_version` 唯一约束与事务并发用例：PostgreSQL 真实并发双击仅产生一个审批、一条发送任务和一条审计；回滚后无审批/投递/审计/Webhook 事件；提交后新 Worker 进程可恢复；Webhook 重试复用事件 ID、每次尝试独立 ID 并写入 `webhook_attempt` |
| A4 故障处理 | 通过（本地自动化） | 发送前复查归属、版本、退订、暂停、发件配置与成员状态；SMTP 响应不明置 `unknown` 转人工核对，不自动重发；轮询 Worker 与 Celery 任务均消费邮件与 Webhook 队列，beat 注册 `dispatch-emails` 与 `dispatch-webhooks`；第二租户不能回退借用第一租户发件配置，强制开启 live 也因无授权发件人而拒绝 |
| A5 AI 预算 | 通过（SQLite + PostgreSQL） | PostgreSQL 真实并发：剩余 100 token 时两个各需 80 token 的请求最多放行一个；输入与最大输出一起预留；探测、重试走统一预算入口；按调用 ID 幂等结算且保留原预留月份；未知最大输出模型在硬限额下拒绝；pending/unknown 指标可见；失败重试后只结算一次 |
| A6 发布回归 | 通过（8/8 用例） | 无头 Chrome 159 通过 CDP 驱动构建后的 `/studio/`：注册与模型配置、CSV 导入（重复文件与无效行）、客户与队列查找、扫描与草稿生成、模型超时保留原稿、改稿审批与模拟投递、退订、审计筛选、跨租户 IDOR/代批拒绝、Worker 重启后真实（本地 TLS SMTP）投递恢复 |

### 2.1 后端与构建验证

| 检查 | 命令 | 结果 |
|---|---|---|
| Ruff | `python3 -m ruff check ai_sales tests migrations` | 通过 |
| 类型检查 | `python3 -m mypy ai_sales` | 通过，53 个源文件 |
| SQLite 全量测试 | `python3 -m pytest -q -o addopts='' -rs`（清除 `SALES_TEST_POSTGRES` / `SALES_REDIS_URL`） | 102 通过，5 跳过；跳过项均为 PostgreSQL 专属 RLS、并发或角色验证 |
| PostgreSQL 16 + Redis 7 全量测试 | `SALES_TEST_POSTGRES=postgresql://sales_app:<app-pass>@127.0.0.1:55432/sales SALES_TEST_POSTGRES_MIGRATE=postgresql://sales_migrate:<migrate-pass>@127.0.0.1:55432/sales SALES_REDIS_URL=redis://127.0.0.1:56379/0 python3 -m pytest -q -o addopts='' -rs` | 107 通过 |
| 离线 AI 评测 | `python3 -m ai_sales.cli eval` | 32/32 通过 |
| 前端构建 | `npm --prefix frontend run build` | 通过，Vite 5.4.21，输出至 `static/ui/`（构建产物不入库） |

### 2.2 浏览器回归留存

- 运行方式：`npm --prefix frontend run build && python3 tools/browser_e2e.py`
- 报告：[browser/report.json](browser/report.json)（包含用例、版本、企业范围、模型请求次数、Uvicorn 与 Worker 日志摘要）
- 日志：[browser/uvicorn.log](browser/uvicorn.log)、[browser/worker-1.log](browser/worker-1.log)、[browser/worker-2.log](browser/worker-2.log)
- 截图：`browser/screenshots/01-registered.png` 至 `09-idor-profile-blocked.png`，对应注册、导入、工作台、生成、模拟发件箱、退订、审计、真实路径发件箱和越权拦截
- 用例摘要：
  - A6-01 注册企业并配置模型：第一企业 `tenant_id=3`
  - A6-02 CSV 导入、重复文件与无效行：首次“新增 2，重复 1，错误 1”，重复上传“新增 0，重复 3，错误 1”
  - A6-03 客户搜索过滤、待办队列搜索与扫描生成：新增 2 条草稿，队列 1 条匹配后恢复 2 条
  - A6-04 模型超时：首次调用超过 `SALES_MODEL_TIMEOUT=1` 保留原稿，第二次生成成功（Mock 模型共 2 次请求）
  - A6-05 改稿审批与模拟投递：保存草稿撤销旧审批后重新批准，任务与审批快照均为“人工修改主题”
  - A6-06 退订与审计：退订链接阻断客户，审计记录包含 `task_draft_edit`、`task_approve`、`customer_unsubscribe`，按动作筛选为 1 条
  - A6-07 Worker 重启恢复：提交审批时 Worker 停机，投递保持 `queued`；启动新 Worker 后本地 TLS SMTP 收到 1 封，状态变为 `accepted`
  - A6-08 跨租户越权与代批：第二企业 `tenant_id=4` 访问第一企业客户画像显示“服务访问受限”，代批请求返回 404，第一企业审批不被改动

## 3. 遗留风险与未验证项

以下项目不能由本轮自动化证据覆盖，保持未完成或待后续迭代处理：

1. **内部销售人工演练未执行**：尚未由销售负责人在脱敏数据上按真实工作流操作并签认，不能据此声称销售效率或采纳率达标。
2. **真实外部邮件未演练**：仅验证本地自签名 TLS SMTP 路径；真实服务商的 SPF/DKIM/DMARC、退信、投诉、实际送达和外部退订链接未验证。真实外发默认关闭，且只绑定单个试点租户；第二家真实外发前仍需租户级凭据加密、发件人验证与撤销控制。
3. **浏览器回归运行在 SQLite 开发模式**：浏览器用例验证了真实前端、Uvicorn、独立 Worker 进程、本地 TLS SMTP 和 Mock 模型，但未在 PostgreSQL + Redis 生产编排上重跑浏览器回归；PostgreSQL/RLS/并发由后端套件单独验证。
4. **Celery 实机进程未端到端演练**：已覆盖 Celery 任务函数消费两类队列及 beat 调度项；未在独立 Redis Broker/Celery Worker/Beat 多副本部署中做压力与故障切换演练，计划在迭代三外发与恢复演练中补齐。
5. **迁移回退未演练**：Alembic 迁移为前向修复模式；未演练旧版本应用读取新结构或数据库降级恢复，生产回退需先暂停写入并遵循运维手册。
6. **容量与性能未验收**：5 万客户导入/分页 P95、5000 行导入失败明细性能及 20 并发持续压测属于后续迭代，本轮未测。
7. **P1 能力仍待迭代二/四**：客户全局数据库搜索分页、工作台摘要与详情拆分、知识证据卡、模型对照评测尚未交付。

## 4. 回退开关与应急处置

| 场景 | 回退开关/操作 | 预期效果与限制 |
|---|---|---|
| 关闭某租户真实发送 | 在租户工作流设置将“真实发送”改为关闭（`live=0`） | 新审批回到模拟发送，不再入投递队列；已有排队任务在发送前复查时因配置版本变化被取消 |
| 紧急全局停发 | 清空 `SALES_SMTP_TENANT`（并重启 Web/Worker），必要时清空 `SALES_SMTP_HOST` | `smtp_sender()` 仅对显式绑定的试点租户返回地址，缺失时不回退到其他租户；待发任务在发送前复查失败并置为取消/待核对 |
| 暂停外部模型调用 | 清空 `SALES_MODEL_URL` / `SALES_MODEL_KEY` 后重启，或将租户月度 Token 上限设为极小正数（0 表示不限额） | 模型不可用或超出预算时拒绝外部调用并回退本地规则草稿；不删除已批准内容 |
| 禁止启动时自动迁移 | 保持生产 `SALES_AUTO_MIGRATE=0`（默认），迁移只由独立 `sales_migrate` 账号执行 | Web/Worker 以最小权限 `sales_app` 启动，不执行 DDL |
| 关闭演示入口 | 保持 `SALES_DEMO=0`；生产启动会拒绝不安全配置组合 | 匿名演示租户关闭；访客/演示仍不能审批发送 |
| 应用代码回退 | 回退到上一版已验证应用提交，先关闭真实发送；涉及 0006/0007 结构时先完成备份与兼容性确认 | 数据库迁移不自动回退；不兼容时暂停写入、前向修复或按备份恢复，禁止直接重放发送队列 |
| 人工处理异常投递 | 发件箱将 `unknown` 标记为“已核实受理”或“已核实未发”；`queued` 可“撤销排队” | 仅允许人工显式决定，不自动重发未知状态邮件；每次处理写审计 |

## 5. 放行签认

| 角色 | 结论 | 备注 |
|---|---|---|
| 技术验收 | 自动化技术验收通过（A1–A6） | 证据见本记录与 `browser/report.json` |
| 销售负责人 | 待执行脱敏数据演练并签认 | 完成前保持“内部模拟演练准备”状态 |
| 运维负责人 | 生产部署前核对角色、密钥、SMTP 与回退开关 | 真实外发仍默认关闭 |
| 最终范围 | 仅内部模拟与本地自动化证据；不包含真实外发或外部模型验收 | 未验证项不得在验收表中标记为完成 |
