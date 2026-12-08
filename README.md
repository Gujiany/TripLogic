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

目录中仍有旧版 CLI、AgentScope 代码与根目录依赖文件。新版优先使用 `backend/` 中的环境和依赖；旧版退役安排在 P4，旧版说明及历史指标可查 Git 历史。React 前端待后续实现，持久化待真实数据库验收；FastAPI 入口与工作流见下文。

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
.\backend\.venv\Scripts\python.exe backend/test_transport_apis.py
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

模型沿用现有 DeepSeek 供应商，由调用方持有 `httpx.AsyncClient` 并注入 `Interpreter(client, settings)`；配置仍从后端读取，不读取根目录旧密钥。请求显式使用 JSON mode、超时与禁止重定向；截断、空白、非法输出和 HTTP 失败返回稳定错误。模型禁止声明确认、改写长期偏好或编造锁定 ID；“车票别动”由代码解析当前所选票。测试使用 MockTransport，本轮没有真实模型请求或扣费。

`fixture-v1` 只支持上海人民广场—杭州测试会议中心的 2026-12-10 场景，以及北京国贸—上海测试办公室的 2026-12-10/11 场景。超出范围返回数据不可用，不猜价格、路线或默认需求。规划器仅支持固定快照的对称接驳、路线 uses 与酒店接待时段，拒绝 live 数据；真实路线计费和确认前复查留至 P2。`expected` 和评测判定器不进入生产模块。

`schemas.py` 同步修正当次偏好及命令补丁的序列化：checkpoint 往返保持字段存在性，防止默认 null 清空长期偏好或已有需求。新增 `backend/tests/test_business_workflow.py`，复用 P0 固定样本验证规划结果，并用真实 LangGraph、内存检查点及仓库替身验证暂停恢复、锁定、确认、失败保留与提交重试。本轮不据此宣称 PostgreSQL 持久化、跨进程重启恢复或 LangSmith 追踪已通过。

本步验证：全套 29 项测试通过（包括入口层 16 项），生产规划器覆盖 P0 的 11 个固定场景和原有边界；P0 独立判定器回归、`pip check`、`git diff --check` 均通过。验证命令沿用上一节。

官方依据：[LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)、[人工暂停与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)、[检查点持久化](https://docs.langchain.com/oss/python/langgraph/persistence)、[HTTPX 异步客户端](https://www.python-httpx.org/async/)、[DeepSeek JSON mode](https://api-docs.deepseek.com/guides/json_mode/)。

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
