"""现有 API 与工作流的直接适配。没有后台任务队列；断连取消图执行。

命令收据与 checkpoint 共同决定重放/恢复。事务不跨越模型调用，session
advisory lock 仅限制同一 thread 的图写入；节点仍用短事务保存版本。
"""
import asyncio
import hashlib
import json
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from uuid import uuid4

import anyio
from langsmith import tracing_context

from .api import CommandExecution, ServiceError
from .db import close_pool, create_checkpointer, open_pool
from .interpreter import Interpreter, create_model_client
from .live_candidates import LiveCandidates
from .mcp_tools import MCPSetupError
from .nodes import WorkflowContext, apply_review_answer
from .providers import BEIJING
from .repository import Repository
from .schemas import CommandType, MapPlace, PlaceLookup, PlanResult, PreferenceView, ProgressEvent, TripQuestion, TripRequest
from .tracing import build_trace_metadata, configure_tracing
from .workflow import build_graph, has_pending_work, resume_trip, start_trip


def to_sse_event(event: ProgressEvent) -> dict:
    return {"event": event.event_type, "data": event.model_dump_json()}


def _digest(command):
    data = command.model_dump(mode="json")
    if not data["allow_time_relaxation"]:
        data.pop("allow_time_relaxation")
    if not data["answers"]:
        del data["answers"]  # 兼容已写入的命令收据。
    if data.get("request_patch") and data["request_patch"].get("confirmed_fields"):
        data["request_patch"]["confirmed_fields"].sort()
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def _validate_new_command(service, view, command, checkpoint):
    """只读校验：既用于 HTTP 预检，也在会话锁内、任何收据/图写入前调用。

    不对已开始的幂等重试重新检查旧版本，否则“版本已提交但检查点未保存”
    的正常恢复会被拒绝。新请求则必须以锁内最新业务版本为依据。
    """
    if command.expected_version_id and (view.current_version is None or
            view.current_version.version_id != command.expected_version_id):
        raise ServiceError(409, "version_conflict", "行程版本已更新")
    if command.type == CommandType.GENERATE and command.request_patch is not None and view.current_version:
        raise ServiceError(409, "modify_command_required", "修改已有行程请使用 modify 并指定版本")
    if command.message and service.context.interpreter is None:
        raise ServiceError(503, "model_not_configured", "自然语言抽取尚未配置")
    pending_work = has_pending_work(checkpoint)
    if pending_work and command.type not in (CommandType.RESUME, CommandType.ACCEPT_INPUT):
        raise ServiceError(409, "pending_execution", "已有暂停或失败任务，请先恢复")
    if command.type == CommandType.CONFIRM and (view.current_version is None or
            command.plan_id not in {p.id for p in view.current_version.result.plans}):
        raise ServiceError(409, "plan_not_in_version", "方案不属于当前版本")
    if command.type == CommandType.ACCEPT_INPUT:
        pending = next((item.value for task in checkpoint.tasks for item in task.interrupts), None)
        if pending is None:
            raise ServiceError(409, "not_waiting_for_input", "当前没有待提交的行程信息")
        apply_review_answer(pending, command)
    if command.type == CommandType.RESUME:
        # 存在历史 checkpoint 不等于有待恢复执行。唯一的完成态例外是：
        # 图已结束，但断连发生在终态收据提交前，此时只补全收据，不重新入图。
        cp_id = checkpoint.config["configurable"].get("checkpoint_id") if checkpoint.config else None
        pending_receipt = (await service.repository.has_pending_commands(
                               view.user_id, view.trip_id, completed_checkpoint_id=cp_id)
                           if not pending_work else False)
        if not checkpoint.values or (not pending_work and not pending_receipt):
            raise ServiceError(409, "nothing_to_resume", "没有待恢复任务")
        if any(task.interrupts for task in checkpoint.tasks):
            raise ServiceError(422, "accept_input_required", "待补信息须提交 accept_input")


class EventService:
    def __init__(self, repository, graph, context, tracing):
        self.repository, self.graph, self.context, self.tracing = repository, graph, context, tracing

    async def create_trip(self, user_id, body):
        return await self.repository.create_trip(user_id, body)

    async def get_trip(self, user_id, trip_id):
        view = await self.repository.load_trip(user_id, trip_id)
        checkpoint = await self.graph.aget_state({"configurable": {"thread_id": view.thread_id}})
        if checkpoint.values:
            # 当前版本以业务表为准；待补内容以 checkpoint 为准，不覆盖旧版本确认。
            for task in checkpoint.tasks:
                if task.interrupts:
                    pending = task.interrupts[0].value
                    view.status = pending["status"]
                    view.request = TripRequest.model_validate(pending["request"])
                    view.missing = pending["missing"]
                    view.questions = [TripQuestion.model_validate(q) for q in pending.get("questions", [])]
                    view.clarifications = pending.get("clarifications", [])
                    view.suggested_fields = pending.get("suggested_fields", [])
                    return view
            if has_pending_work(checkpoint):
                view.status = "failed" if any(task.error for task in checkpoint.tasks) else "running"
            elif checkpoint.values.get("status") == "failed":
                view.status = "failed"
                if checkpoint.values.get("result"):
                    view.latest_result = PlanResult.model_validate(checkpoint.values["result"])
                    if checkpoint.values.get("request"):
                        view.request = TripRequest.model_validate(checkpoint.values["request"])
        return view

    async def search_places(self, user_id: str, trip_id: str, query: PlaceLookup) -> list[MapPlace]:
        await self.repository.load_trip(user_id, trip_id)
        if self.context.candidates is None:
            raise ServiceError(503, "place_search_not_configured", "地点查询尚未启用。")
        try:
            return await self.context.candidates.search_places(query)
        except (MCPSetupError, ExceptionGroup, TimeoutError):
            raise ServiceError(503, "place_search_unavailable", "高德地点查询暂不可用，请稍后再查。") from None

    async def get_booking_options(self, user_id, trip_id, expected_version_id):
        async with self.repository.command_lock(user_id, trip_id):
            view = await self.repository.load_trip(user_id, trip_id)
            version = view.current_version
            if not version or version.version_id != expected_version_id:
                raise ServiceError(409, "version_conflict", "行程版本已更新")
            if not version.confirmed:
                raise ServiceError(409, "confirmation_required", "请先确认当前方案")
            if version.snapshot.data_kind != "live" or self.context.candidates is None:
                raise ServiceError(409, "booking_not_available", "当前方案暂无真实预订入口")
            try:
                return await self.context.candidates.booking_options(version, version.selected_plan_id,
                                                                     datetime.now(BEIJING))
            except (MCPSetupError, ExceptionGroup, TimeoutError):
                raise ServiceError(503, "booking_recheck_failed", "供应商复查未完成，请稍后重试") from None

    async def get_preferences(self, user_id, scope):
        return PreferenceView(user_id=user_id, scope=scope,
                              preferences=await self.repository.load_preferences(user_id, scope))

    async def update_preferences(self, user_id, scope, patch):
        return PreferenceView(user_id=user_id, scope=scope,
                              preferences=await self.repository.save_preferences(user_id, scope, patch))

    async def delete_preferences(self, user_id, scope):
        await self.repository.delete_preferences(user_id, scope)

    async def prepare_command(self, user_id, trip_id, command):
        # 归属及字段预检在 HTTP 响应头之前；锁内再次检查，防止并发改变版本。
        view = await self.repository.load_trip(user_id, trip_id)
        receipt = await self.repository.find_command(user_id, trip_id, command.command_id)
        if receipt and receipt["digest"] != _digest(command):
            raise ServiceError(409, "command_conflict", "同一 command_id 的内容发生变化")
        if not receipt:
            cp = await self.graph.aget_state({"configurable": {"thread_id": view.thread_id}})
            await _validate_new_command(self, view, command, cp)
        run_id = receipt["run_id"] if receipt else str(uuid4())
        return CommandExecution(run_id, stream_command(self, user_id, view, command, run_id))


async def stream_command(service: EventService, user_id, view, command, run_id):
    repo, graph = service.repository, service.graph
    config = {"configurable": {"thread_id": view.thread_id}}
    metadata = build_trace_metadata(run_id=run_id, trip_id=view.trip_id, thread_id=view.thread_id)
    def event(kind, node, status, payload=None, version_id=None):
        return ProgressEvent(run_id=run_id, trip_id=view.trip_id, node=node, event_type=kind,
                             status=status, payload=payload or {}, version_id=version_id)
    # 显式禁止框架自动上传原始 state/异常，只另发最小审计记录。
    with tracing_context(enabled=False):
        async with repo.command_lock(user_id, view.trip_id):
            checkpoint = await graph.aget_state(config)
            cp_id = checkpoint.config["configurable"].get("checkpoint_id") if checkpoint.config else None
            existing = await repo.find_command(user_id, view.trip_id, command.command_id)
            if not existing:
                # prepare_command 到 SSE 开始之间可能已有其他请求完成。
                # 必须重新读取，而不是使用闭包中旧 view；拒绝发生在 claim 和
                # start_trip 之前，不能靠 load_context 抛错留下失败检查点。
                current = await repo.load_trip(user_id, view.trip_id)
                await _validate_new_command(service, current, command, checkpoint)
            receipt, replay = await repo.claim_command(user_id, view.trip_id, command.command_id,
                _digest(command), run_id, cp_id, recovery=command.type == CommandType.RESUME)
            if receipt["status"] == "done":
                yield ProgressEvent.model_validate({**receipt["outcome"], "run_id": run_id})
                yield event("done", "api", receipt["outcome"]["status"])
                return
            node = "load_context"
            try:
                # 原命令在上次执行中已经推进 checkpoint，则继续/重放该执行。
                advanced = replay and cp_id != receipt["checkpoint_id"]
                pending_work = has_pending_work(checkpoint)
                if (advanced or receipt.get("recovers")) and not pending_work:
                    updates = None
                elif advanced or command.type in (CommandType.RESUME, CommandType.ACCEPT_INPUT) and pending_work:
                    interrupted = any(task.interrupts for task in checkpoint.tasks)
                    if advanced and interrupted and (command.type != CommandType.ACCEPT_INPUT or
                            checkpoint.values.get("accepted_input_id") == command.command_id):
                        updates = None  # 该命令已推进至下一次暂停，只重放待答状态。
                    else:
                        updates = await resume_trip(graph, service.context, user_id=user_id,
                            trip_id=view.trip_id, thread_id=view.thread_id,
                            answer=command if interrupted else None, stream=True)
                else:
                    updates = await start_trip(graph, service.context, user_id=user_id, trip_id=view.trip_id,
                        thread_id=view.thread_id, command=command, run_id=receipt["run_id"], stream=True)
                if updates is not None:
                    async with _closing(updates):
                        async for mode, update in updates:
                            if mode == "custom":
                                if "reasoning_delta" in update:
                                    yield event("reasoning", update["node"], "running", {"delta": update["reasoning_delta"]})
                                else:
                                    yield event("progress", update["node"], "running", {"stage": update["stage"]})
                                continue
                            for name in update:
                                if name == "__interrupt__":
                                    continue
                                node = name
                                await asyncio.to_thread(service.tracing.record, metadata, node=node, status="completed")
                                yield event("progress", node, "completed")
                final = await graph.aget_state(config)
                interrupted = [i for task in final.tasks for i in task.interrupts]
                if interrupted:
                    payload = interrupted[0].value
                    terminal = event(payload["status"], "review_request", payload["status"], payload)
                else:
                    version = final.values.get("current_version")
                    version_id = version["version_id"] if version else None
                    terminal = event("result", "save_result", final.values.get("status", "failed"),
                        {"result": final.values.get("result"), "current_version": version,
                         **({"booking_options": final.values["booking_options"]}
                            if final.values.get("booking_options") else {})}, version_id)
                    await asyncio.to_thread(service.tracing.record,
                        build_trace_metadata(run_id=receipt["run_id"], trip_id=view.trip_id,
                            thread_id=view.thread_id, version_id=version_id), node="terminal", status=terminal.status)
                # 先落收据再发送终态；发送时断线也不会重复写业务版本。
                await repo.finish_command(user_id, view.trip_id, command.command_id, terminal.model_dump(mode="json"))
                yield terminal
                yield event("done", "api", terminal.status, version_id=terminal.version_id)
            except asyncio.CancelledError:
                raise  # 留 running 收据，原 command_id 重试可恢复。
            except Exception as exc:
                failed = await graph.aget_state(config)
                node = next((t.name for t in failed.tasks if t.error), node)
                await asyncio.to_thread(service.tracing.record, metadata, node=node, status="failed",
                                        error_type=type(exc).__name__)
                # 未推进检查点的预检失败无需恢复，可作为终态存储。
                if failed.config == checkpoint.config and not has_pending_work(checkpoint):
                    terminal = event("error", node, "failed", {"code": "command_failed"})
                    await repo.finish_command(user_id, view.trip_id, command.command_id, terminal.model_dump(mode="json"))
                raise


@asynccontextmanager
async def _closing(generator):
    try:
        yield generator
    finally:
        with anyio.CancelScope(shield=True):
            await generator.aclose()


@asynccontextmanager
async def create_service(settings):
    pool = await open_pool(settings)
    tracing = None
    try:
        tracing = configure_tracing(settings)
        # 初始化必须显式执行。这里只检查表是否存在，不偷偷执行 DDL。
        async with pool.connection() as conn:
            await conn.execute("SELECT t.trip_id FROM trips t LEFT JOIN trip_versions v ON false LIMIT 0")
            await conn.execute("SELECT user_id FROM user_preferences LIMIT 0")
            cur = await conn.execute("SELECT max(v) AS v FROM checkpoint_migrations")
            if (await cur.fetchone())["v"] != len(create_checkpointer(pool).MIGRATIONS) - 1:
                raise RuntimeError("检查点 schema 需要显式初始化/升级")
        async with AsyncExitStack() as resources:
            repo = Repository(pool)
            # 未启用模型时不构造 SDK 客户端；启用时由同一生命周期复用并关闭。
            interpreter = None
            if settings.model_enabled:
                client = await resources.enter_async_context(create_model_client(settings))
                interpreter = Interpreter(client, settings)
            context = WorkflowContext(repo, interpreter)
            if settings.candidate_mode == "live":
                context.candidates = LiveCandidates(settings, client)
            yield EventService(repo, build_graph(create_checkpointer(pool)), context, tracing)
    finally:
        await close_pool(pool)
        if tracing and tracing.client:
            await asyncio.to_thread(tracing.client.flush)
            await asyncio.to_thread(tracing.client.close)
