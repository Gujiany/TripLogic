# TripLogic 个人差旅 Agent

国内单人差旅规划项目，首期支持单一目的城市、一个工作地点及明确的工作起止时间，覆盖需求补齐、交通与酒店候选比较、预算校验、局部修改和确认跳转。下单、支付、退改签、多城市及团队出差不在首期范围内。

## 当前状态

**P0 已于 2026-12-06 完成，并由用户确认验收。P1 已实现入口、工作流、存储与事件接线；真实 PostgreSQL 恢复和 LangSmith 在线验收待配置后执行，P1 尚未整体验收。**

| 项目 | 状态与证据 |
| --- | --- |
| 验收契约 | 已明确字段、费用口径、到会／进站缓冲、偏好覆盖、锁定及版本规则 |
| 固定评测 | fixture-v1，11/11 场景及边界探针通过；当天往返 ¥300、跨日高铁与酒店 ¥1,970 均已复现 |
| 飞常准真实查询 | 用户执行火车查询并提供输出，isError=false，返回车次、站点、时间、座席价格及余票字段 |
| 高德真实查询 | 用户执行地理编码并提供输出，isError=false，返回行政区与坐标 |
| 酒店 | 使用固定产品、地址和逐晚价格；合成样本明确标记，不承诺真实库存或预订 |
| 后续验收 | 机票报价、市内路线及费用、实际计费／额度、余票编码、有效期和预订深链留到 P2 |

真实接口的通过结论来自用户执行及对返回片段的复核；本轮文档更新未重新调用接口。完整契约、数据规范与证据见 [P0 验收记录](backend/evals/p0/README.md)，阶段任务与验收表见 [TODO.md](TODO.md)，三屏交互草图见 [frontend/wireframes.html](frontend/wireframes.html)。

## 数据源与规划规则

- **跨城交通**：[飞常准 Tripmatch MCP](https://ai.variflight.com/zh/docs/tripmatch)，负责高铁与机票。当前真实验证通过的是火车查询。
- **地点与市内接驳**：[高德 MCP](https://lbs.amap.com/api/mcp-server/summary)，负责地点定位与路线查询。当前真实验证通过的是地理编码。
- **酒店**：采用固定数据，逐晚计费，保留来源标记；生产固定酒店数据后续与评测场景分开维护。

规划时先检查时间、缓冲、硬预算、政策和锁定项，再按软偏好排序。未知费用保留为未知，不能当作零；未知总价不能判定满足硬预算。修改通过整体验证后生成新版本，失败保留原方案。合成数据及实时查询均不代表已经预订。

## 目录与环境

前后端分别管理依赖；Python 虚拟环境及供应商 Key 放在后端。

```text
TripLogic/
├── backend/
│   ├── .venv/                  # 本地 Python 环境，不提交
│   ├── .env                    # 本地凭据，不提交
│   ├── requirements.txt        # 当前后端环境依赖
│   ├── test_transport_apis.py  # 手动真实接口测试，需 Key
│   └── evals/p0/
│       ├── README.md           # 契约、数据规范及接口验收记录
│       ├── fixtures.json       # 固定合成候选、场景与预期断言
│       └── verify.py           # 离线参考判定与断言
├── frontend/
│   └── wireframes.html         # P0 HTML 草图
├── README.md
└── TODO.md
```

目录中仍有旧版 CLI、AgentScope 代码与根目录依赖文件。新版使用 `backend/` 中的环境和依赖，旧版说明及历史指标可查 Git 历史。`frontend/` 提供首轮输入和需求补齐界面；FastAPI 入口与工作流见下文。

### 首轮需求补齐（P2.1）

在仓库根目录启动已配置模型和数据库的后端，再在另一终端启动前端：

```powershell
.\backend\.venv\Scripts\python.exe -B -m backend.app.main
```

```powershell
npm --prefix frontend ci
npm --prefix frontend run dev
```

Vite 将 `/trips` 转发到 `http://127.0.0.1:8000`，可以用 `TRIPLOGIC_BACKEND_URL` 指向其他本地端口。前端默认使用本地开发用户 `triplogic-local`。输入首条需求后，工作流返回已知字段和当次选择题；刷新时，通过 `GET /trips/{trip_id}` 恢复同一批题目。提交 `accept_input` 时用 `answers` 传 `{题目 ID: {option_id, amount_cents?}}`，缺失的行程字段通过 `request_patch` 补齐。金额以整数分传输，报销上限与个人预算分别记录。

构建检查使用 `npm --prefix frontend run build`。P2.1 记录当次倾向和报销额度，真实查询中的筛选、排序和报销校验在后续 P2 接入。

在项目根目录用 PowerShell 创建或安装后端环境：

```powershell
# 仅在 backend/.venv 尚未创建时执行
python -m venv backend/.venv

.\backend\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
```

虚拟环境在最终路径下创建；目录移动后重新创建，不复制旧环境中的 pip.exe。

## 运行 P0 验收

在项目根目录执行：

```powershell
.\backend\.venv\Scripts\python.exe -B backend/evals/p0/verify.py
```

验证器只依赖 Python 标准库，也可运行 `python -B backend/evals/p0/verify.py`；不需要 API Key、网络、模型或数据库。

覆盖正常规划、缺字段、当次偏好覆盖、局部重排、锁定冲突、数据缺失、预算无解及政策待批。额外检查时间相等与一分钟越界、预算一分越界、缺逐晚价及非法工作区间。该验证器是固定样本参考实现，生产规划逻辑在后续阶段开发。

## 手动测试真实接口

在本地 `backend/.env` 配置：

```dotenv
VARIFLIGHT_API_KEY=填入飞常准Key
AMAP_MAPS_API_KEY=填入高德Web服务Key
```

`.env` 已由 `.gitignore` 忽略。Key 仅留在后端，不写入前端和验收记录。

在项目根目录运行：

```powershell
.\backend\.venv\Scripts\python.exe backend/test_transport_apis.py --provider variflight
.\backend\.venv\Scripts\python.exe backend/test_transport_apis.py --provider amap
```

该测试会发起真实请求，按账号实际规则消耗额度。除检查 isError 外，还需检查业务内容；当前两个接口的数据位于 `content[].text`，`structuredContent=null` 不表示失败。火车余票中的 `ticketLeft=99` 含义待核实，暂不解释为精确剩余张数。

## P1 应用入口与接口（2026-12-07）

从仓库根目录启动，当前只供本地开发：

```powershell
.\backend\.venv\Scripts\python.exe -m backend.app.main
```

打开 `/docs` 查看字段契约，`/openapi.json` 获取接口定义。业务接口需要 `X-User-ID` 请求头；这是本地用户上下文，不是身份认证，不能据此公开部署。

| 文件 | 职责与核心入口 |
| --- | --- |
| `backend/app/__init__.py` | 空包声明 |
| `backend/app/main.py` | `create_app()`、`lifespan()`；注册路由和错误响应，管理服务资源 |
| `backend/app/settings.py` | `Settings`、`get_settings()`；配置与启用条件校验 |
| `backend/app/schemas.py` | 请求、命令、候选、方案、版本和 SSE 事件的 Pydantic 契约 |
| `backend/app/api.py` | 行程创建／读取、命令 SSE、偏好读写；`TripService` 为后续业务接入协议 |

`GET /health/live` 返回进程存活；未配置数据库时 `GET /health/ready` 和业务接口返回 503，不创建临时内存行程。配置数据库后通过既有工厂注入点建立实际服务，生命周期内管理数据库和工作流资源，初始化失败阻止启动。HTTP 与持久化接线已实现，真实数据库运行结果仍待验收。

业务路由为 `POST /trips`、`GET /trips/{trip_id}`、`POST /trips/{trip_id}/commands` 和 `GET/PATCH/DELETE /preferences?scope=global`。命令类型包含 `message`、`accept_input`、`generate`、`modify`、`confirm`、`resume`。客户端提供 `command_id`；修改和确认必须指定 `expected_version_id`，确认还须提供 `plan_id`。幂等、归属和版本冲突由后续服务在 `prepare_command()` 中校验。

命令接口通过 POST SSE 返回 `ProgressEvent` JSON（客户端用 fetch 读取）。预检失败返回 HTTP 错误；响应开始后失败返回 `error` 事件。断连取消继续传播并关闭业务生成器；此行为不表示数据库操作回滚。未提供事件回放，恢复时先读取行程，再提交 resume 命令。

配置固定读取 `backend/.env`，环境变量优先，前缀为 `TRIPLOGIC_`。`DATABASE_URL`、`MODEL_API_KEY`、`LANGSMITH_API_KEY` 在模型中使用 SecretStr；不要打印或提交配置对象的原始值。模型和追踪默认关闭，启用时分别要求完整模型配置（`MODEL_BASE_URL`、`MODEL_NAME`、`MODEL_API_KEY`）和追踪配置（`LANGSMITH_PROJECT`、`LANGSMITH_API_KEY`）。本轮仅定义配置，不创建模型或追踪客户端。

金额拒绝布尔、浮点和数字字符串；时间必须带 `+08:00`。部分需求可以保留 null；`confirmed_fields` 区分预算未询问与明确不限。需求／偏好补丁用 `model_dump(exclude_unset=True)` 合并：未提交字段不变，显式 null 清除。确认字段必须由后续工作流根据用户操作维护，不能相信模型自行声明确认。

验证命令：

```powershell
.\backend\.venv\Scripts\python.exe -B -m unittest discover -s backend/tests -v
.\backend\.venv\Scripts\python.exe -B backend/evals/p0/verify.py
.\backend\.venv\Scripts\python.exe -m pip check
```

入口层结果：16 个入口／契约测试通过，P0 11/11 场景及边界检查通过，依赖一致性检查通过。HTTP 测试使用服务替身，不代表真实数据库验收。

实现参考：[FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/)、[Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)、[Pydantic validators](https://docs.pydantic.dev/latest/concepts/validators/)、[sse-starlette](https://github.com/sysid/sse-starlette)。

## P1 工作流与业务逻辑（2026-12-07）

六个模块平铺在 `backend/app/`，暂不新增子目录。职责如下：

| 文件 | 核心入口与职责 |
| --- | --- |
| `workflow.py` | `TripState`、`build_graph(checkpointer)`、`start_trip()`、`resume_trip()`；显式状态图与人工暂停恢复 |
| `nodes.py` | 七个业务节点、`WorkflowContext`、`TripRepository` 协议；通过 Runtime 注入服务，避免凭据和连接进入检查点 |
| `interpreter.py` | `Interpreter`、`extract_command()`、`extract_request_patch()`、`explain_result()`；DeepSeek JSON 抽取及基于计算结果的解释 |
| `preferences.py` | `merge_preferences()`、`validate_preference_patch()`；保留未提交、null、any 的差别，不写长期偏好 |
| `candidates.py` | `load_fixed_snapshot()`、`match_snapshot()`、`select_affected_candidates()`；仅读固定候选，酒店调整复用交通，检查锁定内容 |
| `planner.py` | `validate_request()`、`enumerate_plans()`、`check_constraints()`、`calculate_costs()`、`rank_plans()`、`plan_trip()`；独立规则规划 |

图执行路径为 `load_context → interpret_command → review_request → load_candidates → generate_plans → save_result`，确认命令从解释节点转入 `confirm_version`。缺信息或自然语言抽取结果使用 `interrupt()` 暂停；`resume_trip(answer=accept_input命令)` 使用相同 thread_id 和 `Command(resume=...)` 继续。补充不足时经条件边再次暂停。失败节点用 `resume_trip(answer=None)` 重试，不重新解释旧命令。

`build_graph()` 必须显式传入检查点实现，调用时用 `context=WorkflowContext(repository=..., interpreter=...)` 注入依赖。首次执行使用 `start_trip()`，传用户、行程、会话 ID 和 `TripCommand`。已有暂停任务拒绝新命令；同会话的并发互斥和所有权最终仍需由第三步数据库/服务执行。读取当前版本、提交、确认均通过仓库协议，失败规划不写新版本；提交成功但检查点未保存时，仓库须按 `(trip_id, command_id)` 幂等重放。

模型沿用现有 DeepSeek 供应商，使用 OpenAI 官方 Python SDK 的 `AsyncOpenAI` 调用兼容的 Chat Completions 接口。`create_model_client(settings)` 统一设置地址、密钥、45 秒超时/5 秒连接超时、禁用重定向与 `max_retries=0`，由服务生命周期创建、复用并关闭；未启用模型不创建客户端。配置仍从后端读取，不读取根目录旧密钥。请求使用 JSON mode，读取 SDK 类型化响应；SDK 超时、状态码和连接异常映射为既有稳定错误。截断、空白及非法 JSON 校验保持不变。模型禁止声明确认、改写长期偏好或编造锁定 ID；“车票别动”由代码解析当前所选票。模型测试使用 SDK 响应类型与 AsyncMock，不发真实模型请求。

`fixture-v1` 只支持上海人民广场—杭州测试会议中心的 2026-12-10 场景，以及北京国贸—上海测试办公室的 2026-12-10/11 场景。超出范围返回数据不可用，不猜价格、路线或默认需求。规划器仅支持固定快照的对称接驳、路线 uses 与酒店接待时段，拒绝 live 数据；真实路线计费和确认前复查留至 P2。`expected` 和评测判定器不进入生产模块。

`schemas.py` 同步修正当次偏好及命令补丁的序列化：checkpoint 往返保持字段存在性，防止默认 null 清空长期偏好或已有需求。新增 `backend/tests/test_business_workflow.py`，复用 P0 固定样本验证规划结果，并用真实 LangGraph、内存检查点及仓库替身验证暂停恢复、锁定、确认、失败保留与提交重试。本轮不据此宣称 PostgreSQL 持久化、跨进程重启恢复或 LangSmith 追踪已通过。

本步验证：全套 29 项测试通过（包括入口层 16 项），生产规划器覆盖 P0 的 11 个固定场景和原有边界；P0 独立判定器回归、`pip check`、`git diff --check` 均通过。验证命令沿用上一节。

官方依据：[LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)、[人工暂停与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)、[检查点持久化](https://docs.langchain.com/oss/python/langgraph/persistence)、[OpenAI Python SDK](https://github.com/openai/openai-python)、[DeepSeek JSON mode](https://api-docs.deepseek.com/guides/json_mode/)。

## P1 存储、事件与追踪（2026-12-08）

| 文件 | 职责 |
| --- | --- |
| `backend/app/db.py` | 异步连接池、显式 schema 初始化、AsyncPostgresSaver；业务事务显式开启 |
| `backend/app/repository.py` | 三张业务表的参数化 SQL、版本条件写入、偏好原子合并、命令收据与会话互斥 |
| `backend/app/events.py` | 实际业务服务、生命周期接线、LangGraph updates 到 ProgressEvent、终态重放及失败恢复 |
| `backend/app/tracing.py` | 显式最小审计追踪；关闭框架自动原文追踪，白名单过滤个人字段和异常正文 |
| `backend/sql/001_init.sql` | 偏好、行程、不可变版本表及复合外键/唯一约束；不代管检查点表 |

在本地 `backend/.env` 配置 `TRIPLOGIC_DATABASE_URL`（PostgreSQL URI，凭据不提交）。首次使用/升级前从仓库根显式执行：

```powershell
.\backend\.venv\Scripts\python.exe -m backend.app.db
.\backend\.venv\Scripts\python.exe -m backend.app.main
```

初始化会创建上述三表并调用检查点组件 setup；请使用本项目专用数据库且不要多实例并行初始化。常规启动只检查 schema，不执行 DDL。已配置连接但 schema 缺失或连接失败会阻止启动；未配置连接仍返回 503。Windows 推荐使用上述模块启动器，它显式选择 Psycopg 支持的 SelectorEventLoop；不要用默认 Proactor loop 启动连接池。

`main.lifespan` 复用已有工厂注入点，默认在配置数据库后创建真实 EventService；模型仍仅在显式启用后接入。业务写入和检查点是独立事务：版本提交按 `(trip_id, command_id)` 去重，确认状态保存在 trips，失败修改不移动版本指针。session advisory lock 覆盖一次图执行，事务仅覆盖短 SQL 写入；断连时在取消屏蔽区解锁，解锁失败则关闭连接，避免把带锁 session 交还连接池。

同一 command_id 必须保持命令内容一致。完成命令保存终态收据后才向 SSE 发送结果；重试只重放终态，不重复规划或写版本。中断命令可原样重试；已经有失败检查点也可提交新的 `resume` 命令。人工暂停必须用 `accept_input`，不能用 resume 代替用户确认。检查点尚未建立时应重试原命令。锁内再次执行版本校验；预检与真正执行间的并发冲突可能以 SSE error 返回。没有后台队列、事件历史回放或自动继续执行。

启用追踪仍须显式配置 `TRIPLOGIC_TRACING_ENABLED`、`TRIPLOGIC_LANGSMITH_API_KEY`、`TRIPLOGIC_LANGSMITH_PROJECT`。上传的 trace 只有节点、状态、稳定失败类型和 SHA-256 摘要 ID；不上传需求、候选、地址、用户 ID、模型文本、异常正文或 stack。可在本地用 `build_trace_metadata()` 复算摘要关联行程与版本。关闭时不创建客户端；追踪提交失败不改变已持久化业务结果。

验收命令仍用 `python -B -m unittest discover -s backend/tests -v`。新增 `test_storage_events.py` 离线验证事件接线、终态重放、断连/失败恢复、预检和脱敏。真实 PostgreSQL 测试仅在进程环境显式设置 `TRIPLOGIC_TEST_DATABASE_URL` 时启用（使用测试专用库，会创建表并写入唯一测试行程）；测试会关闭并重建连接池/图，再核对待补信息、当前版本、锁互斥、偏好合并、确认及失败保留。未配置时显示 skipped，不能计为数据库通过。

本步结果：37 项测试中 36 项通过、1 项真实 PostgreSQL 集成测试因缺连接而跳过；P0 11/11 场景与边界回归、pip check、git diff --check 通过。当前未配置真实数据库与在线追踪；仅离线协议验证通过，不标记 P1 整体完成。官方依据：[Psycopg 连接池](https://www.psycopg.org/psycopg3/docs/advanced/pool.html)、[Windows 异步限制](https://www.psycopg.org/psycopg3/docs/advanced/async.html)、[LangGraph 检查点](https://reference.langchain.com/python/langgraph/checkpoints)、[PostgreSQL 锁](https://www.postgresql.org/docs/current/explicit-locking.html)、[LangSmith 隐私过滤](https://docs.langchain.com/langsmith/mask-inputs-outputs)。

## P1 流程、恢复与配置验收（2026-12-08）

`test_p1_flow.py` 将现有 11 个固定场景同时接入独立规划器和 FastAPI + EventService + 真实 LangGraph，校验 SSE 终态、补齐、确认、修改成功及失败保留。仓库替身仅用于离线验证，不证明数据库能力。HTTPX ASGITransport 不自动触发 lifespan，测试显式管理应用生命周期；不调用真实模型或供应商。

`test_p1_recovery.py` 包含三个真实 PostgreSQL 测试：待补信息恢复、当前版本与确认状态恢复、业务 commit 成功但 checkpoint 未写时的恢复与重复提交。每轮关闭整个应用、连接池和图后重建，不复用旧 saver。只有进程环境显式提供 `TRIPLOGIC_TEST_DATABASE_URL` 才执行；缺失时明确 skipped，已提供但连接或断言失败则测试失败，不降级内存数据库。测试会初始化专用测试库并保留唯一测试行程，不要使用生产库。

运行依赖与测试依赖分别在 `backend/requirements.txt`、`backend/requirements-dev.txt` 管理。模型调用锁定 openai SDK；HTTPX 用于 ASGI 接口测试和供应商 MCP 传输，HTTPX/HTTPX2 还分别被框架、SDK 等包依赖，不应为迁移模型调用而卸载。根目录执行：

```powershell
.\backend\.venv\Scripts\python.exe -m pip install -r backend/requirements-dev.txt
.\backend\.venv\Scripts\python.exe -B -m pytest backend/tests -q
# 仅执行三项真实恢复验收（需已安全设置测试库环境变量）
.\backend\.venv\Scripts\python.exe -B -m pytest backend/tests/test_p1_recovery.py -q
```

本地配置使用 `backend/.env.example`；仅在尚无 `.env` 时复制为 `backend/.env`，已有配置请手工合并，勿覆盖凭据。模板为空的值按未配置处理；模型与追踪默认关闭。`TRIPLOGIC_CANDIDATE_MODE=synthetic` 是 P1 唯一支持的候选模式，其他值会校验失败。`.env` 继续被忽略，仅允许提交 `.env.example`。生产初始化与启动仍使用上一节的 `python -m backend.app.db`、`python -m backend.app.main`。

恢复与并发拒绝现使用同一个只读校验函数，在 HTTP 预检和会话锁内各执行一次。锁内重新读取当前版本，在写收据或启动图前拒绝过期请求。已完成且没有待执行节点/未结收据的会话收到新 resume 时返回 `nothing_to_resume`；一次无效请求不新增 checkpoint，不阻塞后续命令。已开始的幂等重试不重新检查旧基准版本，以保留业务提交后的正常恢复；图已完成但终态收据尚未写入的情况只补全收据。旧版本请求在预检后被其他请求超越时，以 SSE error 拒绝，当前方案和已完成检查点不变。

新增回归先在旧实现复现两项失败，再验证修复：完成态无效 resume、预检后版本变化、恢复请求被另一恢复抢先完成、终态收据写入失败后补全。仅写收据而图未启动时拒绝使用旧完成结果，要求重试原命令。未对历史失败检查点执行自动删除或重写。

本次验证：`pytest backend/tests -q` 为 **56 passed、4 skipped、32 subtests passed**。4 个 skipped 均为缺少专用数据库连接的真实 PostgreSQL 测试（新文件 3 项、原有集成测试 1 项）；不是数据库验收通过。P0 11/11 场景及边界探针、开发依赖安装、pip check、git diff --check 均通过；已验证模板能加载且 `.env` 仍被忽略。LangSmith 线上验证仍未执行。

调用依据：[pytest fixtures](https://docs.pytest.org/en/stable/how-to/fixtures.html)、[HTTPX ASGI 生命周期](https://www.python-httpx.org/advanced/transports/)、[LangGraph interrupt 与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)。后续真实 PostgreSQL 验收已通过，最新结论见 TODO；LangSmith 在线追踪仍待验收，P1 整体未关闭。

## SDK 迁移检查（2026-12-09）

模型调用已迁移为 `AsyncOpenAI.chat.completions.create()`，锁定 `openai==3.66.0`。沿用 `TRIPLOGIC_MODEL_ENABLED`、`TRIPLOGIC_MODEL_BASE_URL`、`TRIPLOGIC_MODEL_NAME`、`TRIPLOGIC_MODEL_API_KEY`，仍请求 DeepSeek，无需配置 OPENAI_API_KEY，也不迁移或重写本地凭据。应用启动时创建 SDK 客户端，关闭时释放资源；SDK 默认重试被显式禁用，维持既有工作流重试语义。

逐项检查结果：抽取器的手写 HTTP POST、响应字典解析和 HTTPX 异常分支已改为 SDK 方法、类型化响应及 SDK 异常；模型测试改为 SDK 类型与 AsyncMock；依赖、配置模板、README 和 TODO 同步更新。JSON mode、用户确认、锁定项和规划规则保持原契约。

全仓包含忽略目录的检查仍有以下 HTTPX 命中，均有明确用途：

| 保留位置 | 用途 |
| --- | --- |
| `backend/tests/test_p1_flow.py` | HTTPX ASGITransport 请求被测 FastAPI 应用 |
| `backend/test_transport_apis.py` | 飞常准/高德 MCP SDK 的 HTTP 传输客户端 |
| `backend/app/interpreter.py` 的 DefaultAsyncHttpx2Client | OpenAI SDK 导出的传输适配器，仅配置禁用重定向，无手写模型请求 |
| 依赖清单 | SDK、MCP、LangGraph/LangSmith 仍依赖 HTTPX/HTTPX2 及相关传输包 |
| `.claude/skills/query-info/script/agent.py`、`tests/test_information_query_agent.py` | 旧版天气查询与说明，按既定 P4 退役，不属于模型调用 |

官方依据：[DeepSeek 兼容 SDK 示例](https://api-docs.deepseek.com/)、[OpenAI SDK 异步、重试和资源管理](https://github.com/openai/openai-python)。

迁移回归：61 项测试及 32 个子断言通过，零跳过；真实 PostgreSQL 在独立 schema `p1_sdk_27f99a82203a` 验证，P0 回归、依赖安装/一致性和补丁格式检查通过。模型使用 SDK 类型与模拟方法验证，未发起真实模型调用。全仓复查未发现模型路径残留的手写 HTTP POST、响应 JSON 解析或 HTTPX 异常分支。

## FlyAI 酒店接入（2026-12-10）

酒店查询已接入官方 `@fly-ai/flyai-cli@1.0.16`，由 Python 异步业务调用。真实 Key 仅放本地 `backend/.env` 的 `FLYAI_API_KEY`；`TRIPLOGIC_HOTEL_PROVIDER=flyai` 启用，默认 `synthetic` 保留原离线回归。需要 Node.js 18 或以上；在 backend 目录执行 `npm ci --ignore-scripts` 安装锁定依赖，或从根目录执行 `npm --prefix backend ci --ignore-scripts`。客户端启动不搜索酒店；命令取消或超时终止查询进程，Key 仅通过子进程环境传递，不进入命令行、日志或检查点。

本次首先接通酒店供应商，交通与路线仍为原 fixture-v1 范围，不能宣称任意城市的真实行程能力。酒店模式与 `TRIPLOGIC_CANDIDATE_MODE=synthetic` 分开配置；组合候选标记为 mixed。修改酒店上限时先复用原交通，再按住宿区间查询酒店；锁定酒店时保留产品，不搜索替代酒店。不同酒店的真实接驳尚未接入，原样本酒店路线会移除，结果明确为 `data_unavailable`，不会用样本通勤冒充真实路线。

真实返回目前为酒店搜索列表：保留酒店 ID、地址、参考价、查询时间和链接；未返回房型／报价 ID、逐晚含税价、库存、接待时段或报价有效期。不把参考价填成逐晚价格，不平均分配全程价，不默认真实酒店 14 点入住／12 点退房。`router.feizhu.com` 的供应商返回链接保留为需重新核对的普通入口，未验证为带日期及房型的候选深链。

酒店确认已调整为用户确认采用行程安排，不以酒店验价或库存验证作为前置条件，也不自动重复调用酒店搜索。手动 `--recheck` 仅对比搜索信息，仍不生成房型报价／库存 verified 结果。真实交通整体为 live 的确认限制仍保留，等待其独立接入。

当交通、路线与已知硬约束可检查、酒店具备参考价时，规划器可返回 `recommended`，保存和确认方式与已有方案相同；确认不表示已预订或库存保证。`total_cents` 继续为 null，保留未知费用和 warnings，不能据此宣称满足总预算或逐晚政策。参考价不乘晚数伪造完整房费；成本排序区分完整总价和酒店参考价，时间／通勤排序使用实际指标。缺交通费用、路线、已知超预算、锁定冲突仍按原规则处理；政策本身未提供仍保留原核对流程。

手动验证（日期替换为实际未来日期，`--recheck` 会额外查询一次）：

```powershell
.\backend\.venv\Scripts\python.exe -B -m backend.test_transport_apis --provider hotel --city 上海 --check-in 2026-12-11 --check-out 2026-12-12 --max-price 450 --recheck
```

2026-12-10 真实查询返回 10 个酒店，业务 status=0，展示价可解析；再次搜索结果为 unverified，不代表房型库存、逐晚报价或实际预订验收通过。裸 Bearer MCP 初始化／发现返回 401，官方 CLI 查询成功，因此复用官方客户端协议而不自行复制其客户端签名。来源：[官方酒店搜索契约](https://github.com/alibaba-flyai/flyai-skill/blob/main/skills/flyai/references/search-hotel.md)、[控制台](https://flyai.open.fliggy.com/console)。上述接入状态取代前文关于运行时酒店只用固定数据的旧描述；P0/P1 固定样本继续保留。

本次验证：`python -B -m pytest backend/tests -q` 为 **66 passed、4 skipped、32 subtests passed**；4 项跳过均因未配置专用真实数据库测试连接。新增 9 项酒店测试覆盖解析、未知报价、查询范围、失败保留、确认拒绝及子进程取消。P0 11/11 场景和边界、`pip check`、`git diff --check` 通过；本地 Key 被 Git 忽略，修改文件中未发现该 Key。此结果不代表 P2 整体验收或真实 PostgreSQL 新快照恢复验收完成。

### 三方 MCP 与 ReAct 查询（P2.2）

`backend/app/mcp_tools.py` 用已锁定的 MCP Python SDK 发现和调用三家工具。飞常准与高德连接各自的远程服务；飞猪通过进程内 FastMCP 公开 `search_hotels`，查询仍由现有 FlyAI 官方 CLI 执行。工具按供应商命名区分，模型通过同一条 ReAct 循环选择工具和补查。酒店展示价沿用参考价口径。

配置沿用本地 `backend/.env` 中的 `VARIFLIGHT_API_KEY`、`AMAP_MAPS_API_KEY`、`FLYAI_API_KEY` 和模型设置。使用真实模型查询前需启用 `TRIPLOGIC_MODEL_ENABLED=true`，以下查询会使用模型及供应商额度：

```powershell
.\backend\.venv\Scripts\python.exe -B -m backend.test_transport_apis --provider react --same-day --message "查询明天上海到杭州的高铁，定位其中一班车的到达站"
.\backend\.venv\Scripts\python.exe -B -m backend.test_transport_apis --provider react --message "查明天入住、住一晚的上海酒店，用查到的酒店地址规划到上海虹桥站的驾车接驳"
```

`--same-day` 将酒店从该次工具目录中排除。现有 `--provider variflight`、`amap`、`hotel` 单接口探针继续可用，也走共用 MCP 客户端。

### 真实行程规划与预订入口（P2.3）

要从行程 API 或 React 页面查询真实候选，在本地 `backend/.env` 启用 `TRIPLOGIC_CANDIDATE_MODE=live` 和 `TRIPLOGIC_MODEL_ENABLED=true`，填写模型、飞常准和高德配置；住宿查询还需 `FLYAI_API_KEY` 及已安装的官方 CLI。默认 `synthetic` 用于原有固定回归。

ReAct 先查询去返交通。规划器依次检查首批和扩展批候选，按实际方向缓存站点和酒店接驳，每次规划限制在 36 次工具调用内；结果最多展示 3 个有明显取舍差异的方案。完整费用未知时保留已知小计、供应商参考价和待核实原因。航班在相关偏好下查询飞常准准点率或舱位舒适度，缺少准点数据时使用到会余量。高德驾车路线为查询时估算；无车费时保留未知。飞猪参考展示价可以用于筛选，但仍需核对逐晚含税价格。

选择方案后可确认采用。真实确认会先复查交通和酒店，确认提交与复查使用独立检查点。点击「复查并查看预订入口」再次检查所选版本，并区分普通入口和已验证候选深链。目前真实来源只验证了铁路 12306 普通入口和飞猪普通入口，机票没有可用深链。酒店降价重排仅刷新受影响的酒店及接驳，锁定车票原样保留。失败时仍显示原版本与原确认状态。

酒店参考价方案语义调整回归：**68 passed、4 skipped、32 subtests passed**；新增验证推荐方案保存／确认不调用酒店验价、未知总价保留、成本与时间排序、缺路线／交通费用及已知超预算仍不放行。4 项真实数据库测试仍因未配置专用连接跳过；P0 11/11 场景及边界通过。本轮未调用真实供应商接口，未修改 TODO。

## 后续架构与存储

架构采用 FastAPI + LangGraph，LangSmith 用于后续追踪与评测；模型抽取需求，代码枚举有限候选并校验约束，依据计算结果解释取舍。

| 数据 | 读取依据 | 计划存储 |
| --- | --- | --- |
| 长期用户偏好 | user_id + 适用范围 | PostgreSQL user_preferences |
| 短期会话状态 | thread_id | LangGraph AsyncPostgresSaver |
| 已保存行程与版本 | trip_id + 版本 | PostgreSQL trips / trip_versions |
| 可重新获取的候选 | 查询参数 | 首期按需查询；重复查询成本明显后再加 Redis TTL 缓存 |

当前 `fixtures.json` 属于 P0 评测资产，包含测试输入、候选和预期结果，不承担上述运行时持久化。P1 用固定候选跑通创建、补齐、生成、修改、确认、SSE 进度与重启恢复；P2 再接入和验收真实交通候选。完整实施顺序以 [TODO.md](TODO.md) 为准。

## 许可证

MIT License
