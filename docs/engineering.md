# v0.7 工程化运行指南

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

先完成上述前端构建。首次部署需要本地 .env，已存在时沿用。可用以下命令初始化，文件已被 Git 和镜像构建上下文排除。数据库卷初始化后不要直接更改密码字段。

```sh
test -f .env || (umask 077 && printf 'SALES_DB_PASSWORD=%s\nSALES_SECRET=%s\n' "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > .env)
docker compose up -d --build --wait
docker compose ps
docker compose stop
```

Compose 只对主机回环地址开放 5090。PostgreSQL、Redis 仅在容器网络可见。stop 保留数据。Dockerfile 使用已构建的前端和 Python 3.11。单个 Web 进程内运行定时线程。当前兼容层使用 PostgreSQL 事务级咨询锁串行化写操作，保留原有写入顺序，尚不适合水平扩容。数据库建表使用 schema.sql，已有 PostgreSQL 部署后续字段变化应另写迁移脚本。

## 模型中心

部署者提供兼容 Chat Completions 的请求地址和模型名称。原有 SALES_MODEL_URL、SALES_MODEL_KEY、SALES_MODELS 仍可用。也可在 .env 配置多个别名，如下仅示意，不包含真实凭据。

```dotenv
SALES_MODEL_PROVIDERS='{"销售助手":{"url":"https://example.invalid/v1/chat/completions","model":"sales-model","key_env":"SALES_MODEL_KEY"}}'
```

不同服务可以使用不同的 key_env。Compose 默认仅转发 SALES_MODEL_KEY，其他凭据需在 web.environment 中逐项显式映射。本机 python app.py 直接读取进程环境变量，不自动读取 .env。重启后企业管理员在新版工作台选择模型。页面没有提供读取密钥或编辑请求地址的接口。账号共享服务端配置的模型目录，各企业选择独立保存。配置变动会提升版本并拦截尚未提交的旧审批。

Redis 通过 SALES_REDIS_URL 启用。按企业和自然分钟统计外部调用尝试，默认每分钟 30 次，失败调用也计入，键在 120 秒后过期。配额校验失败则保留原草稿或显示本地建议。未配置 Redis 时不限流。Redis 不保存客户资料和草稿。

## v1 API

写入采用表单编码，附带 workspace 返回的 csrf 值作为 token，沿用同源会话。前端不传企业编号。请求失败保留 HTTP 状态码并返回 JSON 提示。

| 方法和路径 | 内容 |
|---|---|
| GET /api/v1/health | 后端数据库种类、Redis 连通性 |
| GET /api/v1/workspace | 当前身份、销售本人待办及模型目录 |
| POST /api/v1/scan | 手工扫描到期客户 |
| POST /api/v1/tasks/{id}/generate | 根据版本重新生成 |
| POST /api/v1/tasks/{id}/approve | 核对版本及正文后审批 |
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
