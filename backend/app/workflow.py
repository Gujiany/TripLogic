"""显式状态图与恢复入口。

官方依据：https://docs.langchain.com/oss/python/langgraph/interrupts
https://docs.langchain.com/oss/python/langgraph/graph-api
检查点必须由调用方提供；本模块不偷偷选择 InMemorySaver 作为生产存储。
"""
from datetime import datetime, timedelta, timezone
from typing import TypedDict
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from . import nodes
from .api import ServiceError
from .schemas import CommandType, TripCommand


class TripState(TypedDict, total=False):
    # 所有状态字段都是 JSON；Runtime.context 的连接池/模型客户端不进入快照。
    user_id: str
    thread_id: str
    trip_id: str
    run_id: str
    started_at: str
    command: dict
    request: dict
    pending_request: dict | None
    previous_version: dict | None
    current_version: dict | None
    snapshot: dict | None
    result: dict | None
    booking_options: dict | None
    operation: str
    changed_fields: list[str]
    requires_review: bool
    clarifications: list[str]
    suggested_fields: list[str]
    relaxable_time_fields: list[str]
    questions: list[dict]
    accepted_input_id: str | None
    status: str


def route_next_step(state: TripState) -> str:
    if state.get("operation") == "confirm":
        previous = state.get("previous_version") or {}
        return "review_confirmation" if previous.get("snapshot", {}).get("data_kind") == "live" else "confirm_version"
    return "review_request"


def build_graph(checkpointer: BaseCheckpointSaver):
    if checkpointer is None:
        raise ValueError("需要显式提供 checkpointer，不能无检查点运行人工确认流程")
    graph = StateGraph(TripState, context_schema=nodes.WorkflowContext)
    for name in ("load_context", "interpret_command", "review_request", "load_candidates",
                 "save_result", "review_confirmation", "confirm_version"):
        graph.add_node(name, getattr(nodes, name))
    # 历史检查点可能已进入这个节点。已有规划结果可直接提交。
    graph.add_node("generate_plans", nodes.save_result)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "interpret_command")
    graph.add_conditional_edges("interpret_command", route_next_step,
                               ["confirm_version", "review_confirmation", "review_request"])
    graph.add_conditional_edges("review_request", lambda state:
        "review_request" if state["status"] == "needs_input" else "load_candidates",
        ["review_request", "load_candidates"])
    graph.add_edge("load_candidates", "save_result")
    graph.add_edge("generate_plans", END)
    graph.add_edge("save_result", END)
    graph.add_conditional_edges("review_confirmation", lambda state:
        END if state["status"] == "failed" else "confirm_version", [END, "confirm_version"])
    graph.add_edge("confirm_version", END)
    return graph.compile(checkpointer=checkpointer)


def has_pending_work(checkpoint) -> bool:
    # 断流可以发生在一个节点的写入落库之后、下一步 checkpoint 建立之前。
    # 此时 LangGraph 的 next 为空，tasks 仍保留该步，恢复会继续推进已保存的写入。
    return bool(checkpoint.next or (
        checkpoint.tasks and checkpoint.values.get("status") not in ("ready", "failed")
    ))


async def start_trip(graph, context: nodes.WorkflowContext, *, user_id: str, trip_id: str,
                     thread_id: str, command: TripCommand, run_id: str | None = None, stream: bool = False):
    """新命令用普通输入字典，不能用 Command(update=...) 绕过图入口。"""
    config = {"configurable": {"thread_id": thread_id}}
    checkpoint = await graph.aget_state(config)
    if checkpoint.values:
        _check_owner(checkpoint.values, user_id, trip_id, thread_id)
    if has_pending_work(checkpoint):
        raise ServiceError(409, "pending_execution", "已有待恢复任务，请先补齐或恢复")
    # 从服务端分配各自独立 ID，时间只分配一次并进入检查点，重放不改变版本内容。
    initial = TripState(user_id=user_id, trip_id=trip_id, thread_id=thread_id,
        run_id=run_id or str(uuid4()), started_at=datetime.now(timezone(timedelta(hours=8))).isoformat(),
        command=command.model_dump(mode="json"))
    if stream:
        return graph.astream(initial, config=config, context=context, stream_mode=["updates", "custom"])
    return await graph.ainvoke(initial, config=config, context=context)


def _check_owner(values: dict, user_id: str, trip_id: str, thread_id: str):
    if (values.get("user_id"), values.get("trip_id"), values.get("thread_id")) != (user_id, trip_id, thread_id):
        raise ServiceError(404, "trip_not_found", "行程不存在")


async def resume_trip(graph, context: nodes.WorkflowContext, *, user_id: str, trip_id: str,
                      thread_id: str, answer: TripCommand | None = None, stream: bool = False):
    """有人工暂停时用 Command(resume=...)；节点失败时用 None 重试待执行节点。

    同一 thread 的并发互斥由第三步服务/数据库负责；检查点不代替写入锁。
    """
    config = {"configurable": {"thread_id": thread_id}}
    checkpoint = await graph.aget_state(config)
    _check_owner(checkpoint.values, user_id, trip_id, thread_id)
    if not has_pending_work(checkpoint):
        raise ServiceError(409, "nothing_to_resume", "没有待恢复任务")
    pending = next((item.value for task in checkpoint.tasks for item in task.interrupts), None)
    interrupted = pending is not None
    if interrupted and (answer is None or answer.type != CommandType.ACCEPT_INPUT):
        raise ServiceError(422, "accept_input_required", "人工暂停需要 accept_input 回答")
    if not interrupted and answer is not None:
        raise ServiceError(409, "not_waiting_for_input", "当前是失败重试，不能提交新的确认内容")
    if interrupted:
        nodes.apply_review_answer(pending, answer)
    payload = Command(resume=answer.model_dump(mode="json")) if interrupted else None
    if stream:
        return graph.astream(payload, config=config, context=context, stream_mode=["updates", "custom"])
    return await graph.ainvoke(payload, config=config, context=context)
