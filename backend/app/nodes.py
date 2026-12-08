"""工作流节点：编排业务函数，不复制规划规则。

Runtime.context 保存服务依赖，checkpoint 只保存 JSON 数据，不存客户端或凭据。
review_request 在 interrupt 前没有持久化副作用；恢复时节点会从头重跑。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol
from uuid import NAMESPACE_URL, uuid5

from langgraph.runtime import Runtime
from langgraph.types import interrupt
from pydantic import ValidationError

from .api import ServiceError
from .candidates import CandidateUnavailable, match_snapshot, select_affected_candidates
from .interpreter import Interpreter, explain_result, extract_command
from .planner import plan_trip
from .schemas import (CandidateSnapshot, CommandType, PlanResult, PlanStatus, Preferences,
                      TripCommand, TripRequest, TripVersion, TripView)

if TYPE_CHECKING:
    from .workflow import TripState


class TripRepository(Protocol):
    """第三步提供 PostgreSQL 实现。提交必须幂等且检查基准版本。

    commit_version 按 (trip_id, command_id) 去重并拒绝同键不同内容；确认同样
    按 command_id 去重。读写均检查用户归属；不在本模块提供内存生产替代。
    """
    async def load_trip(self, user_id: str, trip_id: str) -> TripView: ...
    async def load_preferences(self, user_id: str, scope: str) -> Preferences: ...
    async def commit_version(self, version: TripVersion, expected_version_id: str | None,
                             command_id: str) -> TripVersion: ...
    async def confirm_version(self, user_id: str, trip_id: str, version_id: str,
                              plan_id: str, command_id: str) -> TripVersion: ...


@dataclass
class WorkflowContext:
    repository: TripRepository
    interpreter: Interpreter | None = None
    snapshot_loader: Callable[[TripRequest], CandidateSnapshot] = match_snapshot


def _patch_request(request: TripRequest, patch: TripRequest, *, accepted: bool) -> TripRequest:
    data = request.model_dump(mode="json")
    changes = patch.model_dump(mode="json", exclude_unset=True)
    confirmed = set(request.confirmed_fields)
    declared = set(changes.pop("confirmed_fields", []))
    for name, value in changes.items():
        if name in ("trip_overrides", "preferences", "buffers"):
            data[name] = {**data[name], **value}
        else:
            data[name] = value
        # 改过的内容不能沿用旧确认标记；仅明确接受后重新确认。
        confirmed.discard(name)
    if accepted:
        confirmed |= set(changes) | declared
    data["confirmed_fields"] = list(confirmed)
    return TripRequest.model_validate(data)


async def load_context(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    view = await runtime.context.repository.load_trip(state["user_id"], state["trip_id"])
    if (view.user_id, view.thread_id, view.trip_id) != (state["user_id"], state["thread_id"], state["trip_id"]):
        raise ServiceError(404, "trip_not_found", "行程不存在")
    command = TripCommand.model_validate(state["command"])
    previous = view.current_version
    if command.expected_version_id and (previous is None or previous.version_id != command.expected_version_id):
        raise ServiceError(409, "version_conflict", "行程版本已更新")
    prefs = await runtime.context.repository.load_preferences(state["user_id"], "global")
    request = view.request.model_copy(deep=True)
    # 长期偏好按轮读取，只注入当次工作副本，绝不在这里写回。
    request.preferences = prefs
    return {"request": request.model_dump(mode="json"), "pending_request": None,
            "previous_version": previous.model_dump(mode="json") if previous else None,
            "current_version": previous.model_dump(mode="json") if previous else None,
            "snapshot": None, "result": None, "changed_fields": [],
            "requires_review": False, "clarifications": [], "status": "running"}


async def interpret_command(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    command = TripCommand.model_validate(state["command"])
    request = TripRequest.model_validate(state["request"])
    if command.type == CommandType.CONFIRM:
        return {"operation": "confirm"}
    if command.type == CommandType.RESUME:
        # resume 是检查点操作，不能作为新业务命令重新解释。
        raise ServiceError(409, "nothing_to_resume", "请通过检查点恢复入口继续任务")
    patch = command.request_patch
    review, clarifications = False, []
    if command.message:
        if runtime.context.interpreter is None:
            raise ServiceError(503, "model_not_configured", "自然语言抽取服务尚未配置")
        extracted = await extract_command(runtime.context.interpreter, command.message, request,
                                           now=datetime.fromisoformat(state["started_at"]))
        patch, review, clarifications = extracted.patch, True, extracted.clarifications
        if extracted.lock_transport:
            previous = state.get("previous_version")
            if previous is None:
                raise ServiceError(409, "no_transport_to_lock", "尚无可锁定的车票")
            version = TripVersion.model_validate(previous)
            selected = next(p for p in version.result.plans if p.id == version.selected_plan_id)
            data = patch.model_dump(mode="json", exclude_unset=True)
            data["locked_ids"] = sorted(set(request.locked_ids) | set(selected.transport_ids))
            patch = TripRequest.model_validate(data)
    changed = set(patch.model_fields_set) - {"confirmed_fields"} if patch else set()
    # 不允许绕过 modify 的版本检查，用普通消息悄悄改写已有行程。
    if state.get("previous_version") and changed and command.type != CommandType.MODIFY:
        raise ServiceError(409, "modify_command_required", "修改已有行程请使用 modify 并指定版本")
    if patch:
        request = _patch_request(request, patch, accepted=not review)
    return {"operation": "plan", "pending_request": request.model_dump(mode="json"),
            "requires_review": review, "clarifications": clarifications,
            "changed_fields": sorted(changed)}


def review_request(state: TripState) -> dict:
    request = TripRequest.model_validate(state["pending_request"])
    # 已存在但未经确认的字段也展示；不能只检查缺失值就直接生成。
    required = {"origin", "return_to", "destination", "work_address", "earliest_departure",
                "latest_return", "work_slots", "budget_cents", "budget_hard", "buffers"}
    missing = request.missing_fields()
    needs_review = bool(state["requires_review"] or missing or required - request.confirmed_fields
                        or state.get("clarifications"))
    if not needs_review:
        return {"request": request.model_dump(mode="json"), "status": "running"}
    # 每次节点执行只有一个 interrupt；不足信息通过图的条件边返回本节点，
    # 不在节点内建立依赖动态顺序的 interrupt 循环，也不 catch 中断异常。
    answer = interrupt({"status": "needs_input" if missing else "needs_review",
                        "request": request.model_dump(mode="json"), "missing": missing,
                        "unconfirmed": sorted(required-request.confirmed_fields),
                        "clarifications": state.get("clarifications", [])},
                       response_schema=TripCommand)
    answer = TripCommand.model_validate(answer)
    if answer.type != CommandType.ACCEPT_INPUT:
        raise ServiceError(422, "accept_input_required", "请核对需求后提交 accept_input")
    updated = _patch_request(request, answer.request_patch, accepted=True)
    # 接受当前展示的非空字段；null 预算须显式提交或声明确认，不默认不限。
    present = {name for name in required if getattr(updated, name) is not None}
    updated.confirmed_fields |= present
    remaining = updated.missing_fields()
    return {"pending_request": updated.model_dump(mode="json"),
            "request": updated.model_dump(mode="json"), "requires_review": False,
            "clarifications": [], "status": "needs_input" if remaining else "running",
            "changed_fields": sorted(set(state["changed_fields"]) |
                                     (answer.request_patch.model_fields_set-{"confirmed_fields"}))}


def load_candidates(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    request = TripRequest.model_validate(state["request"])
    try:
        snapshot = runtime.context.snapshot_loader(request)
        if state.get("previous_version"):
            snapshot = select_affected_candidates(TripVersion.model_validate(state["previous_version"]),
                snapshot, set(state["changed_fields"]), request.locked_ids)
    except CandidateUnavailable as exc:
        result = PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=[str(exc)])
        return {"result": result.model_dump(mode="json"), "snapshot": None}
    return {"snapshot": snapshot.model_dump(mode="json")}


def generate_plans(state: TripState) -> dict:
    if state.get("result") is not None:
        return {}
    previous = TripVersion.model_validate(state["previous_version"]) if state.get("previous_version") else None
    result = plan_trip(TripRequest.model_validate(state["request"]),
                       CandidateSnapshot.model_validate(state["snapshot"]), previous,
                       now=datetime.fromisoformat(state["started_at"]))
    result.explanation = explain_result(result, previous)
    return {"result": result.model_dump(mode="json")}


async def save_result(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    result = PlanResult.model_validate(state["result"])
    if result.status != PlanStatus.FEASIBLE:
        # 失败只在检查点留本次结果，绝不提交版本或撤销旧确认。
        return {"status": "failed"}
    previous = TripVersion.model_validate(state["previous_version"]) if state.get("previous_version") else None
    command = TripCommand.model_validate(state["command"])
    version = TripVersion(user_id=state["user_id"], thread_id=state["thread_id"],
        trip_id=state["trip_id"], run_id=state["run_id"],
        version_id=str(uuid5(NAMESPACE_URL, state["trip_id"] + ":" + command.command_id)),
        version=previous.version+1 if previous else 1,
        created_at=state["started_at"], request=state["request"], snapshot=state["snapshot"],
        result=result, selected_plan_id=result.plans[0].id, confirmed=False)
    # 节点可能在写库后、checkpoint 前崩溃，repository 必须按 command_id 幂等。
    saved = await runtime.context.repository.commit_version(
        version, previous.version_id if previous else None, command.command_id)
    return {"current_version": saved.model_dump(mode="json"), "status": "ready"}


async def confirm_version(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    command = TripCommand.model_validate(state["command"])
    previous = state.get("previous_version")
    if previous is None:
        raise ServiceError(409, "no_version", "尚无可确认方案")
    version = TripVersion.model_validate(previous)
    if command.plan_id not in {p.id for p in version.result.plans}:
        raise ServiceError(409, "plan_not_in_version", "方案不属于当前版本")
    # P1 只有固定候选，确认仅表示评审选择；live 数据必须等 P2 复查接入。
    if version.snapshot.data_kind == "live":
        raise ServiceError(409, "live_confirmation_not_supported", "真实候选尚未接入确认复查")
    saved = await runtime.context.repository.confirm_version(state["user_id"], state["trip_id"],
        command.expected_version_id, command.plan_id, command.command_id)
    return {"current_version": saved.model_dump(mode="json"), "status": "ready"}
