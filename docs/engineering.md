# 工程化运行指南

## 入口与数据

| 服务 | 地址 | 数据与用途 |
|---|---|---|
| 本机工作台 | http://127.0.0.1:5088/studio/ | 继续使用 instance/demo.sqlite3 |
| 容器工作台 | http://127.0.0.1:5090/studio/ | 独立 PostgreSQL 数据卷与 Redis，初次启动生成演示客户 |
| 前端开发 | http://127.0.0.1:5173/ | Vite 转发到 5088，使用本机数据 |

两个后端不共享用户、审批记录或自动任务。没有自动复制旧数据。不要在两套环境中同时为同一批真实客户启用投递。应用仍为本地试点，未做生产级高可用、TLS、鉴权加固和容量验证。

## 构建和运行

在项目目录执行，要求 Python 3.10 以上和 Node 20。前端生成的 static/ui 不入库，初次启动或前端变化时需构建。

```sh
npm --prefix frontend ci
npm --prefix frontend run build
python3 -m pip install -r requirements.txt
python3 app.py
```

前端开发时另开终端运行 npm --prefix frontend run dev，使用 Vite 输出的本地地址。旧版入口在后端根路径。React 页面使用同源 API 与现有登录状态。主管只读模型信息，通过原看板查看团队。启用 SMTP 后，React 页需核对收发账号、勾选并二次确认才会提交真实邮件。切换任务或离开页面前请留意未保存的编辑。

## Docker Compose

镜像采用多阶段构建，会在容器内编译前端，**不再需要预先构建 static/ui**。首次部署需要本地 .env，可参考 `.env.example`。可用以下命令初始化，文件已被 Git 和镜像构建上下文排除。数据库卷初始化后不要直接更改密码字段。

```sh
test -f .env || (umask 077 && printf 'SALES_DB_PASSWORD=%s\nSALES_SECRET=%s\nSALES_ENC_KEY=%s\n' \
  "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > .env)
docker compose up -d --build --wait
docker compose ps
docker compose stop
```

已有 .env 只包含 `SALES_SECRET` 时，需要追加一条新生成的 `SALES_ENC_KEY`。之前用 `SALES_SECRET` 加密保存的模型密钥仍可解密，然后执行 `docker compose exec web python -m ai_sales.cli rotate-model-keys` 改用新密钥重新加密。

| 服务 | 进程 | 说明 |
|---|---|---|
| migrate | `python -m ai_sales.cli migrate` | 一次性初始化任务，运行 Alembic 版本化迁移与 PostgreSQL RLS 策略 |
| web | `uvicorn ai_sales.asgi:app --workers N` | FastAPI ASGI 服务，多进程（`SALES_WEB_WORKERS`）+ SQLAlchemy 连接池，支持 `/api/v1/livez` 与 `/api/v1/readyz` 探针 |
| worker | `python worker.py`（或 Celery） | 定时扫描与邮件投递，使用 `FOR UPDATE SKIP LOCKED` 防止重复派发，收到 SIGTERM 优雅退出 |
| db / cache | PostgreSQL 16 / Redis 7 | 仅容器网络可见 |

Compose 只对主机回环地址开放 5090。stop 保留数据。数据库层使用 SQLAlchemy 2.0 Core 连接池、按租户隔离的 PostgreSQL advisory lock、PostgreSQL FORCE Row-Level Security 以及 Alembic 版本化迁移（`migrations/versions/`）。

## 生产安全基线

`SALES_ENV=production`（镜像默认值）时，配置不安全会直接拒绝启动：

- `SALES_SECRET`（会话签名与退订令牌）和 `SALES_ENC_KEY`（模型密钥加密）都必须设置，各至少 32 个字符，且不能相同；
- 必须使用 PostgreSQL（`SALES_DB_URL`）；未配置 Redis 时会给出警告，此时限流只在单进程内生效。

| 能力 | 默认行为 | 开关 |
|---|---|---|
| 匿名演示空间 | 生产关闭，未登录访客只能登录或注册 | `SALES_DEMO` |
| 自助注册开关 | 设为 `0` 关闭公开注册，仅允许通过 `python -m ai_sales.cli create-tenant` 开通企业 | `SALES_ALLOW_SELF_REGISTER` |
| OpenAPI 文档 | 开发启用 `/docs`，生产默认关闭 | `SALES_OPENAPI_ENABLED` |
| 会话 Cookie | HttpOnly、SameSite=Strict，生产环境加 Secure | `SALES_COOKIE_SECURE` |
| 安全响应头 | CSP（禁止内联脚本）、X-Frame-Options、nosniff、Referrer-Policy、X-Request-ID；HTTPS 附带 HSTS | — |
| 登录限流 | 同一邮箱 15 分钟内失败 5 次锁定，同一 IP 15 分钟内 30 次；注册每 IP 每小时 10 次 | 基于 Redis 计数 |
| 反向代理 | 默认不信任 X-Forwarded-* | `SALES_TRUSTED_PROXIES=1` |
| 邮件退订合规 | 外发邮件附带 RFC 8058 `List-Unsubscribe` 一键退订头，支持 HMAC 签名的 `/api/v1/webhooks/bounce` 退信与投诉自动拉黑 | `SALES_PUBLIC_BASE_URL`、`SALES_BOUNCE_WEBHOOK_SECRET` |
| 运维 CLI | `python -m ai_sales.cli operator / rotate-model-keys / migrate / check-config / eval / create-tenant` | — |
| 开放集成 | 管理员可在“治理与集成”创建 Bearer API Token（`read`/`write` 权限、仅展示一次）及出站 HTTPS Webhook（防 SSRF + HMAC-SHA256 签名） | — |
| 客户交接与数据合规 | 支持团队离职一键交接客户、防公式注入 CSV 导出（`/api/v1/customers/export`）及 PIPL 个人数据匿名擦除（`/api/v1/customers/{cid}/erase`） | — |
| 监控指标 | `GET /api/v1/metrics` 暴露 Prometheus 指标（HTTP 耗时/状态码、LLM 调用/Token、邮件投递、登录安全事件） | `SALES_METRICS_ENABLED`、`SALES_METRICS_TOKEN` |
| 企业审计 | `GET /api/v1/audit` 查询登录、权限变更、模型连接、审批、平台操作、账单与退订的只追加审计记录，关联 `X-Request-ID` | — |
| LLM 治理 | 按端点连续失败触发熔断（防雪崩）；按租户记录每次调用 Token 与延迟，支持 `POST /api/v1/usage/budget` 设月度上限及 `GET /api/v1/usage` 统计 | `SALES_CIRCUIT_FAIL_THRESHOLD`、`SALES_CIRCUIT_COOLDOWN_SECONDS` |
| CI 与离线评测 | `.github/workflows/ci.yml` 自动执行 ruff、mypy、离线 AI 策略护栏评测（`ai_sales.cli eval`）、SQLite + PostgreSQL RLS 测试及多阶段 Docker 构建 | — |

> 设置 Secure 后，浏览器只通过 HTTPS（或 http://localhost）发送会话 Cookie。在纯 HTTP 内网访问时，需要在前面加一层 TLS 反向代理；临时调试可设置 `SALES_COOKIE_SECURE=0`。模板中不允许再写 `onclick`、`onsubmit` 等内联事件，确认框请使用 `data-confirm="…"`，由 static/forms.js 统一处理。

## 模型配置

进入 [本机模型配置](http://127.0.0.1:5088/studio/#models) 或 [容器模型配置](http://127.0.0.1:5090/studio/#models)。本机升级时请先重新安装 requirements.txt，再构建前端并重启服务。

1. 在演示空间或管理员账号填写地址、密钥和模型 ID。支持阿里云北京 MaaS 的 https://实例名.cn-beijing.maas.aliyuncs.com/compatible-mode/v1、百炼的 https://dashscope.aliyuncs.com/compatible-mode/v1 和 https://api.openai.com/v1。可带 /chat/completions 后缀，禁止重定向。每行一个模型，最多 10 个。
2. 默认的草稿测试校验四个字段。选择 Agent 场景可验证跟进目标和工具选择，符合预期后再检查问句，最多调用两次。所有场景只提交虚构摘要和受限目标。单次连接超时 8 秒，读取超时 60 秒。测试计入调用配额，可能产生费用。详见[两款模型实测](model-validation.md)。
3. 企业管理员可点“保存并启用”。每家企业保存一个连接，更新时要重新填写密钥。保存后可留空密钥复测，也可切换本地规则或已配置模型。移除正在使用的企业连接后自动恢复本地规则。演示空间无法保存连接，主管和销售只能查看默认模型。
4. 管理员可读本企业的地址和模型 ID，无法回读密钥。服务端使用 Fernet 加密密钥，通过 HMAC 将密文绑定到企业、地址和模型列表。Compose 使用稳定的 SALES_SECRET 作为根密钥。本机 SQLite 未设置 SALES_SECRET 时，在数据库旁创建权限为 0600 的 demo.model.key。应单独保管并备份根密钥。更换或遗失根密钥后需重新输入 API Key。部署到非本机环境前应启用 HTTPS，并避免代理记录表单内容。

### 服务端共享预设

部署者提供兼容 Chat Completions 的请求地址和模型名称。原有 SALES_MODEL_URL、SALES_MODEL_KEY、SALES_MODELS 仍可用。也可在 .env 配置多个别名，如下仅示意，不包含真实凭据。

```dotenv
SALES_MODEL_PROVIDERS='{"销售助手":{"url":"https://example.invalid/v1/chat/completions","model":"sales-model","key_env":"SALES_MODEL_KEY"}}'
```

不同服务可以使用不同的 key_env。Compose 默认仅转发 SALES_MODEL_KEY，其他凭据需在 web.environment 中逐项显式映射。本机 python app.py 直接读取进程环境变量，不自动读取 .env。重启后企业管理员在新版工作台选择模型。共享预设的地址和密钥不在页面展示。企业连接的模型 ID 应与共享预设别名区分，各企业选择独立保存。配置变动会提升版本并拦截尚未提交的旧审批。

Redis 通过 SALES_REDIS_URL 启用。按企业和自然分钟统计外部调用尝试，默认每分钟 30 次，失败调用也计入，键在 120 秒后过期。配额校验失败则保留原草稿或显示本地建议。未配置 Redis 时不限流。Redis 不保存客户资料和草稿。

## v1 API

写入采用表单编码，附带 workspace 返回的 csrf 值作为 token，沿用同源会话。前端不传企业编号。请求失败保留 HTTP 状态码并返回 JSON 提示。

| 方法和路径 | 内容 |
|---|---|
| GET /api/v1/health | 后端数据库种类、Redis 连通性 |
| GET /api/v1/workspace | 当前身份、销售本人待办及模型目录 |
| POST /api/v1/scan | 手工扫描到期客户 |
| POST /api/v1/tasks/{id}/plan | version、goal、model、subject、body。goal 可选 auto、clarify、demo、trial、quote、contract，model=yes 时使用已配置的外部模型 |
| POST /api/v1/tasks/{id}/review | version、subject 和 body，本地检查编辑中的邮件，不改动待办 |
| POST /api/v1/tasks/{id}/generate | 根据版本重新生成 |
| POST /api/v1/tasks/{id}/approve | 核对版本及正文后审批 |
| GET /api/v1/models | 企业管理员查看连接地址和模型 ID |
| POST /api/v1/models/test | 临时测试，或管理员按 revision 测试已保存的模型。scenario 可选 draft、demo、quote、trial |
| POST /api/v1/models/save | 管理员按 revision 替换连接并启用默认模型 |
| POST /api/v1/models/remove | 管理员按 revision 移除企业连接 |
| POST /api/v1/model | 管理员按 revision 更新企业模型 |

## 验证

安装 pytest 后运行 python3 -m pytest -q。默认使用临时 SQLite 文件。通过 SALES_TEST_POSTGRES 指定无查询参数的独立 PostgreSQL 测试库连接串后复用同一套用例，每例创建随机 schema 并在结束时清理。测试角色需要创建 schema 的权限。Redis 测试应使用独立测试实例，并清空外部模型和邮件环境变量，避免混用部署配置。

## v0.7 页面与执行引擎

新版前端采用 /studio/#页面名 路由，React 组件按销售、工作流、管理和共享表单拆分。应用仍支持 Jinja 入口。responses.py 把授权后的视图数据转换为 JSON，剔除企业账单的内部备注、非管理员的专员统计等。API 别名共用原 Flask endpoint 以及权限检查。导入使用 multipart/form-data，其他操作可用普通表单。

| 路径（前缀 /api/v1） | 作用 |
|---|---|
| GET program | 查询条件和两条有序路径，无已发布规则时读取旧版模板 |
| POST program | config 为 JSON 字符串，action 为 preview 或 publish。发布校验管理员权限与 revision |
| GET executions | 本人近期执行步骤，按生成顺序倒排 |
| dashboard、customers、deals、profile/{id}、outbox | 复用原业务页面数据和后端动作 |
| agent、specialists、knowledge、workflow | 专员匹配、知识发布、调度设置 |
| team、billing、platform | 复用团队、订阅及运营权限 |
| register、login、logout、switch | 注册、登录、退出、演示空间切换 |

engine.py 在调用生成器前固定专员、条件分支和语气，随后根据节点顺序组装内容。程序不执行自定义脚本，也不持有发件能力。branch_rule 存储每企业当前配置。execution 在草稿落库的同一事务内写入企业、任务、草稿版本、配置版本和步骤，关联任务与负责人查询。仅保留执行摘要，未实现历史模板回滚、失败重放和并行流程。
