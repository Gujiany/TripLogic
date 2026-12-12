# TripLogic · 个人差旅助理

从一次会议出发，帮你判断能否按时到会、几点能回来、要花多少钱，以及哪里需要留出更多时间。当前聚焦国内单人差旅，支持单一目的城市、一个工作地点和多个工作时段。

## 先体验产品原型

直接用浏览器打开 [frontend/prototype.html](frontend/prototype.html)，保留旁边的 `prototype/` 目录即可。也可在 Vite 开发服务中访问 `/prototype.html`。无需安装依赖、启动后端或提供密钥。

1. 选「当天往返」发送示例，或直接输入会议安排。助手会在同一段对话中追问缺少的校区或会议时间。
2. 无需预填预算。助手直接列出各档往返票价、席别、会后空档和返回时间。点选一档或回复「我选第二档」。也可以先补充「会后留半小时，下午五点前回来」或「预算不超过 300 元」。
3. 选定后再回复「生成时间线」或点消息下方的生成按钮，查看该方案的逐段行程、费用和风险。回复「对比一下方案」可追加比较表。历史消息保留，底部输入框始终可用。

原型只演示 2026 年 12 月 18 日上海财大武东路校区往返西湖大学云栖校区。固定样例与模拟备选均不代表实时班次、价格或库存。文本只匹配有限规则，可用新消息更正条件。页面不向服务器发送需求，不写入正式行程。刷新或新建对话会重置。正式应用仍从 `frontend/index.html` 进入，两者独立。

## 正式应用的能力边界

- 用户描述差旅，模型抽取条件，用户补齐或修改地址、会议时间、往返窗口、预算及偏好。支持高德地点搜索。
- ReAct 通过 MCP 调用[飞常准](https://ai.variflight.com/zh/docs/tripmatch)、[高德](https://lbs.amap.com/api/mcp-server/summary)和[飞猪](https://github.com/alibaba-flyai/flyai-skill/blob/main/skills/flyai/references/search-hotel.md)。代码校验门到门接驳、缓冲、费用及锁定项，在查询范围内精选最多三份方案。找不到合适组合时可展示时间或过夜备选，缺接驳证据时只列已知主程。
- 费用缺失时只展示已知小计，无法认定满足硬预算。酒店列表参考价不代表逐晚含税价或房型库存。当前政策模型可记录来源、版本及酒店限额，尚未自动检索单位制度。
- 支持修改条件、锁定车票调整酒店、保留旧版本，采用前复查。铁路和飞猪可提供普通预订入口，候选深链和航班全流程仍待验证。确认行程不代表出票、订房或付款。
- PostgreSQL 保存行程版本和全局偏好，LangGraph 检查点支持恢复。个人偏好管理界面、探索预算和新版决策报告待接入。后续计划见 [TODO](TODO.md)。

## 在本地运行正式应用

从仓库根目录执行以下 PowerShell 命令。需要 Python、Node.js、npm 及项目专用 PostgreSQL 数据库。仅在虚拟环境尚不存在时创建。

```powershell
python -m venv backend/.venv
.\backend\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
npm --prefix frontend ci
# 需要飞猪酒店查询时安装 CLI
npm --prefix backend ci --ignore-scripts
if (!(Test-Path backend/.env)) { Copy-Item backend/.env.example backend/.env }
```

按 [配置模板](backend/.env.example) 填写本地 `backend/.env`，环境变量优先。密钥不得提交或传入前端。

| 场景 | 必要配置 |
| --- | --- |
| 持久化 | `TRIPLOGIC_DATABASE_URL`。未配置时业务接口和就绪检查返回 503 |
| 自然语言 | `TRIPLOGIC_MODEL_ENABLED=true`，设置 `TRIPLOGIC_MODEL_BASE_URL`、`TRIPLOGIC_MODEL_NAME`、`TRIPLOGIC_MODEL_API_KEY` |
| 真实查询 | 启用模型，设置 `TRIPLOGIC_CANDIDATE_MODE=live`、`VARIFLIGHT_API_KEY`、`AMAP_MAPS_API_KEY`。住宿另需 `FLYAI_API_KEY`。默认关闭查询 |
| 可选追踪 | `TRIPLOGIC_TRACING_ENABLED=true`，配置模板中的 LangSmith 项目和密钥。仅上传白名单元数据，线上验收待完成 |

首次使用或升级时单独运行数据库初始化，不要并发执行。常规启动只检查表结构。Windows 使用模块入口以选择兼容的事件循环。

```powershell
.\backend\.venv\Scripts\python.exe -m backend.app.db
.\backend\.venv\Scripts\python.exe -m backend.app.main
```

另一终端执行 `npm --prefix frontend run dev`，访问 Vite 输出的根地址。开发代理将 `/trips` 转发到 `http://127.0.0.1:8000`，可用 `TRIPLOGIC_BACKEND_URL` 覆盖。后端提供 `/docs`、`/health/live` 和 `/health/ready`。本地默认用户为 `triplogic-local`，`X-User-ID` 只提供上下文，公开部署前需要真正的认证和授权。

## 代码导航

| 路径 | 职责 |
| --- | --- |
| [frontend/src](frontend/src) | 正式 React 页面、SSE 客户端、表单和行程展示 |
| [backend/app/api.py](backend/app/api.py) · [schemas.py](backend/app/schemas.py) | HTTP 接口、Pydantic 契约。金额用整数分，时间带 +08:00 |
| [workflow.py](backend/app/workflow.py) · [nodes.py](backend/app/nodes.py) · [interpreter.py](backend/app/interpreter.py) | 状态图、需求抽取、人工暂停与恢复 |
| [行程规划 Skill](backend/app/skills/trip_planning/SKILL.md) · [react.py](backend/app/react.py) · [live_candidates.py](backend/app/live_candidates.py) | 模型查询策略、工具调用、候选与备选搜索 |
| [live_planner.py](backend/app/live_planner.py) | 约束校验、排序、时间线与摘要 |
| [db.py](backend/app/db.py) · [repository.py](backend/app/repository.py) · [events.py](backend/app/events.py) | 连接池、版本、命令收据、会话互斥、检查点和事件流 |

通过 `POST /trips` 创建，`GET /trips/{trip_id}` 恢复，`POST /trips/{trip_id}/commands` 用 fetch 读取 SSE。相同命令重试保持内容与 `command_id` 一致。人工暂停用 `accept_input`，失败恢复用 `resume`。修改和确认携带 `expected_version_id`。断连后先读取状态，服务不提供事件回放。偏好通过后端 `GET/PATCH/DELETE /preferences?scope=global` 管理，当次覆盖不会自动写回长期偏好。

## 验证

```powershell
# 固定样本参考判定，仅依赖 Python 标准库
python -B backend/evals/p0/verify.py
# 正式应用
.\backend\.venv\Scripts\python.exe -m pip install -r backend/requirements-dev.txt
.\backend\.venv\Scripts\python.exe -B -m pytest backend/tests -q
npm --prefix frontend run build
```

[固定样本和边界说明](backend/evals/p0/README.md)与真实供应商结果分开记录。数据库测试仅使用显式设置的 `TRIPLOGIC_TEST_DATABASE_URL`，会初始化表并写入测试数据。缺少专用连接时跳过。正式前端构建只包含正式入口，静态原型单独打开验证。

手动联网检查可运行 `.\backend\.venv\Scripts\python.exe -m backend.test_transport_apis --help` 查看参数。实际调用模型或供应商可能消耗额度，不要将凭据、原始地址或未脱敏输出写入验收记录。

## 许可证

MIT License
