# TripLogic 个人差旅 Agent

国内单人差旅规划项目，首期支持单一目的城市、一个工作地点及明确的工作起止时间，覆盖需求补齐、交通与酒店候选比较、预算校验、局部修改和确认跳转。下单、支付、退改签、多城市及团队出差不在首期范围内。

## 当前状态

**P0 已于 2026-12-06 完成，并由用户确认验收。P1 已启动，当前完成应用入口与接口边界，工作流和持久化尚未接入。**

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

目录中仍有旧版 CLI、AgentScope 代码与根目录依赖文件。新版优先使用 `backend/` 中的环境和依赖；旧版退役安排在 P4，旧版说明及历史指标可查 Git 历史。React 前端、LangGraph 工作流及持久化尚待后续实现；FastAPI 入口见下文。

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
.\backend\.venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

打开 `/docs` 查看字段契约，`/openapi.json` 获取接口定义。业务接口需要 `X-User-ID` 请求头；这是本地用户上下文，不是身份认证，不能据此公开部署。

| 文件 | 职责与核心入口 |
| --- | --- |
| `backend/app/__init__.py` | 空包声明 |
| `backend/app/main.py` | `create_app()`、`lifespan()`；注册路由和错误响应，管理服务资源 |
| `backend/app/settings.py` | `Settings`、`get_settings()`；配置与启用条件校验 |
| `backend/app/schemas.py` | 请求、命令、候选、方案、版本和 SSE 事件的 Pydantic 契约 |
| `backend/app/api.py` | 行程创建／读取、命令 SSE、偏好读写；`TripService` 为后续业务接入协议 |

`GET /health/live` 返回进程存活；未接入业务服务时 `GET /health/ready` 和业务接口返回 503，不创建临时内存行程。后续通过 `create_app(service_factory=...)` 提供异步上下文管理器，在生命周期内建立数据库和工作流服务并释放资源，初始化失败阻止启动。本轮不证明规划、持久化或重启恢复已经完成。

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

本轮结果：16 个入口／契约测试通过，P0 11/11 场景及边界检查通过，依赖一致性检查通过。HTTP 测试使用服务替身，不代表真实数据库或 LangGraph 验收。现有 Starlette TestClient 对 httpx 发出弃用提示，当前测试通过，未为此扩展测试依赖。

实现参考：[FastAPI lifespan](https://fastapi.tiangolo.com/advanced/events/)、[Pydantic Settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)、[Pydantic validators](https://docs.pydantic.dev/latest/concepts/validators/)、[sse-starlette](https://github.com/sysid/sse-starlette)。

## 后续架构与存储

以下是已确定、待 P1 起实施的架构：FastAPI + LangGraph，LangSmith 用于追踪与评测；模型抽取需求和解释取舍，代码枚举有限候选并校验约束。

| 数据 | 读取依据 | 计划存储 |
| --- | --- | --- |
| 长期用户偏好 | user_id + 适用范围 | PostgreSQL user_preferences |
| 短期会话状态 | thread_id | LangGraph AsyncPostgresSaver |
| 已保存行程与版本 | trip_id + 版本 | PostgreSQL trips / trip_versions |
| 可重新获取的候选 | 查询参数 | 首期按需查询；重复查询成本明显后再加 Redis TTL 缓存 |

当前 `fixtures.json` 属于 P0 评测资产，包含测试输入、候选和预期结果，不承担上述运行时持久化。P1 用固定候选跑通创建、补齐、生成、修改、确认、SSE 进度与重启恢复；P2 再接入和验收真实交通候选。完整实施顺序以 [TODO.md](TODO.md) 为准。

## 许可证

MIT License
