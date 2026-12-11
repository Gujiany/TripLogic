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
from .interpreter import Interpreter
from .mcp_tools import MCPSetupError
from .react import ReActError
from .schemas import (BookingOptions, CandidateSnapshot, CommandType, MapPlace, PlaceLookup, PlanResult, PlanStatus, Preferences,
                      QuestionDraft, QuestionOption, TripCommand, TripQuestion,
                      TripRequest, TripVersion, TripView)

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


class CandidateProvider(Protocol):
    async def search_places(self, query: PlaceLookup) -> list[MapPlace]: ...
    async def search(self, request: TripRequest, *, previous: TripVersion | None,
                     changed_fields: set[str], now: datetime,
                     on_progress: Callable[[str], None] | None = None,
                     relaxable_time_fields: frozenset[str] = frozenset()) -> tuple[CandidateSnapshot | None, PlanResult]: ...
    async def booking_options(self, version: TripVersion, plan_id: str, now: datetime) -> BookingOptions: ...


@dataclass
class WorkflowContext:
    repository: TripRepository
    interpreter: Interpreter | None = None
    candidates: CandidateProvider | None = None


QUESTION_OPTIONS = {
    "priority": {"comfort": "尽量舒适", "time": "门到门更快", "reliability": "到会更稳妥",
                 "cost": "尽量省钱", "any": "不限"},
    "reimbursement": {"cap": "有明确上限，填写金额", "unknown": "暂不清楚"},
    "stay": {"same_day": "当天往返", "overnight_allowed": "可以提前一晚", "any": "由方案决定"},
}


def _trip_questions(drafts: list[QuestionDraft], request: TripRequest, run_id: str) -> list[dict]:
    known = {"priority": request.trip_overrides.ranking is not None,
             "reimbursement": request.reimbursement_cap_cents is not None,
             "stay": request.trip_overrides.stay is not None}
    relevant = [draft for draft in drafts if not known[draft.kind]]
    if not relevant and not known["priority"]:
        relevant.append(QuestionDraft(kind="priority", prompt="这趟出差最看重什么？"))
    return [TripQuestion(id=f"{run_id}:{draft.kind}", kind=draft.kind, prompt=draft.prompt,
                         optional=draft.kind != "reimbursement",
                         options=[QuestionOption(id=key, label=label,
                                                 requires_amount=(key == "cap"))
                                  for key, label in QUESTION_OPTIONS[draft.kind].items()]).model_dump(mode="json")
            for draft in relevant]


def _return_location_question(request: TripRequest, run_id: str) -> TripQuestion | None:
    if "return_to" in request.map_places:
        return None
    origin, returned = request.origin, request.return_to
    if not origin or not returned or not 2 <= len(returned) < len(origin):
        return None
    # 字符顺序只用于发现可能的简称，是否指同一地点由用户确认。
    letters = iter(origin.casefold())
    if not all(char in letters for char in returned.casefold()):
        return None
    return TripQuestion(id=f"{run_id}:return_location", kind="return_location", optional=False,
                        prompt=f"你说的「{returned[:48]}」是本次出发的「{origin[:80]}」吗？",
                        options=[QuestionOption(id="origin", label="是，返回出发地"),
                                 QuestionOption(id="other", label="否，返回其他地点")])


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
    data["map_places"] = {field: place for field, place in data["map_places"].items()
                          if data[field] == place["label"]}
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
    if (previous is None and command.type == CommandType.GENERATE and command.request_patch is not None
            and state.get("status") == "failed" and state.get("request")):
        request = TripRequest.model_validate(state["request"])
    # 长期偏好按轮读取，只注入当次工作副本，绝不在这里写回。
    request.preferences = prefs
    return {"request": request.model_dump(mode="json"), "pending_request": None,
            "previous_version": previous.model_dump(mode="json") if previous else None,
            "current_version": previous.model_dump(mode="json") if previous else None,
            "snapshot": None, "result": None, "booking_options": None, "changed_fields": [],
            "requires_review": False, "clarifications": [], "questions": [], "suggested_fields": [],
            "relaxable_time_fields": [], "accepted_input_id": None, "status": "running"}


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
    questions, suggested_fields = [], []
    if command.message:
        if runtime.context.interpreter is None:
            raise ServiceError(503, "model_not_configured", "自然语言抽取服务尚未配置")
        runtime.stream_writer({"node": "interpret_command", "stage": "interpreting"})
        options = {}
        if command.type == CommandType.MESSAGE and not state.get("previous_version"):
            options["on_reasoning"] = lambda delta: runtime.stream_writer({
                "node": "interpret_command", "reasoning_delta": delta,
            })
        extracted = await runtime.context.interpreter.extract(command.message, request,
            now=datetime.fromisoformat(state["started_at"]), **options)
        patch, review, clarifications = extracted.patch, True, extracted.clarifications
        suggested_fields = [field for field in extracted.suggested_fields if getattr(patch, field)]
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
    if command.type == CommandType.MESSAGE and not state.get("previous_version"):
        questions = _trip_questions(extracted.questions, request, state["run_id"])
    if not state.get("previous_version") or changed & {"origin", "return_to"}:
        if return_question := _return_location_question(request, state["run_id"]):
            questions.insert(0, return_question.model_dump(mode="json"))
    return {"operation": "plan", "pending_request": request.model_dump(mode="json"),
            "requires_review": review, "clarifications": clarifications, "questions": questions,
            "suggested_fields": suggested_fields, "changed_fields": sorted(changed)}


def apply_review_answer(pending: dict, answer: TripCommand) -> tuple[TripRequest, set[str]]:
    if answer.type != CommandType.ACCEPT_INPUT:
        raise ServiceError(422, "accept_input_required", "请核对需求后提交 accept_input")
    questions = {q["id"]: TripQuestion.model_validate(q) for q in pending.get("questions", [])}
    if answer.answers.keys() - questions.keys():
        raise ServiceError(422, "unknown_question", "答案中包含当前待答批次之外的题目")
    patch = answer.request_patch.model_dump(mode="json", exclude_unset=True)
    for question_id, question in questions.items():
        selection = answer.answers.get(question_id)
        if selection is None:
            if question.kind == "return_location":
                raise ServiceError(422, "answer_required", "请选择是否返回出发地")
            if not question.optional:
                raise ServiceError(422, "answer_required", "请选择报销标准或暂不清楚")
            continue
        option = next((item for item in question.options if item.id == selection.option_id), None)
        if option is None:
            raise ServiceError(422, "unknown_option", "所选答案不属于该题的选项")
        if option.requires_amount != (selection.amount_cents is not None):
            raise ServiceError(422, "invalid_answer_amount", "请仅在选择明确报销上限时填写金额")
        if question.kind == "return_location":
            if option.id == "origin":
                patch["return_to"] = patch.get("origin", pending["request"]["origin"])
            elif not patch.get("return_to"):
                raise ServiceError(422, "return_location_required", "请填写具体的其他返程地点")
        elif question.kind == "reimbursement":
            patch["reimbursement_cap_cents"] = selection.amount_cents
        else:
            field = "ranking" if question.kind == "priority" else "stay"
            patch.setdefault("trip_overrides", {})[field] = option.id
    try:
        updated = _patch_request(TripRequest.model_validate(pending["request"]),
                                 TripRequest.model_validate(patch), accepted=True)
    except ValidationError:
        raise ServiceError(422, "invalid_input_patch", "补充的行程字段与当前需求不一致") from None
    return updated, set(patch) - {"confirmed_fields"}


def review_request(state: TripState) -> dict:
    request = TripRequest.model_validate(state["pending_request"])
    # 已存在但未经确认的字段也展示；不能只检查缺失值就直接生成。
    required = {"origin", "return_to", "destination", "work_address", "earliest_departure",
                "latest_return", "work_slots", "budget_cents", "budget_hard", "buffers"}
    missing = request.missing_fields()
    questions = state.get("questions", [])
    needs_review = bool(state["requires_review"] or missing or required - request.confirmed_fields
                        or state.get("clarifications") or questions)
    if not needs_review:
        return {"request": request.model_dump(mode="json"), "status": "running"}
    # 每次节点执行只有一个 interrupt；不足信息通过图的条件边返回本节点，
    # 不在节点内建立依赖动态顺序的 interrupt 循环，也不 catch 中断异常。
    pending = {"status": "needs_input" if missing else "needs_review",
               "request": request.model_dump(mode="json"), "missing": missing,
               "unconfirmed": sorted(required-request.confirmed_fields),
               "suggested_fields": state.get("suggested_fields", []),
               "clarifications": state.get("clarifications", []),
               "questions": questions}
    answer = TripCommand.model_validate(interrupt(pending, response_schema=TripCommand))
    updated, changed = apply_review_answer(pending, answer)
    relaxable = set(state.get("relaxable_time_fields", []))
    if answer.allow_time_relaxation:
        relaxable.update({"earliest_departure", "latest_return"} & set(pending["suggested_fields"]))
    relaxable = {field for field in relaxable if getattr(updated, field) == getattr(request, field)}
    # 接受当前展示的非空字段；null 预算须显式提交或声明确认，不默认不限。
    present = {name for name in required if getattr(updated, name) is not None}
    updated.confirmed_fields |= present
    pending_return = None
    if ((changed & {"origin", "return_to"} or "return_to" not in request.confirmed_fields)
            and not any(question["kind"] == "return_location" for question in questions)):
        pending_return = _return_location_question(updated, state["run_id"])
    if pending_return:
        updated.confirmed_fields.discard("return_to")
    remaining = updated.missing_fields()
    return {"pending_request": updated.model_dump(mode="json"),
            "request": updated.model_dump(mode="json"), "requires_review": False,
            "clarifications": [], "questions": [pending_return.model_dump(mode="json")] if pending_return else [],
            "suggested_fields": [], "accepted_input_id": answer.command_id,
            "relaxable_time_fields": sorted(relaxable),
            "status": "needs_input" if remaining or pending_return else "running",
            "changed_fields": sorted(set(state["changed_fields"]) | changed)}


async def load_candidates(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    provider = runtime.context.candidates
    if provider is None:
        result = PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["candidate_source_not_configured"],
                            explanation="真实候选查询尚未启用。")
        return {"snapshot": None, "result": result.model_dump(mode="json")}
    request = TripRequest.model_validate(state["request"])
    previous = TripVersion.model_validate(state["previous_version"]) if state.get("previous_version") else None
    try:
        snapshot, result = await provider.search(request, previous=previous,
            changed_fields=set(state["changed_fields"]), now=datetime.fromisoformat(state["started_at"]),
            relaxable_time_fields=frozenset(state.get("relaxable_time_fields", [])),
            on_progress=lambda stage: runtime.stream_writer({"node": "load_candidates", "stage": stage}))
    except (MCPSetupError, ReActError, ExceptionGroup, TimeoutError, ValidationError):
        snapshot = None
        result = PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["live_query_failed"],
                            explanation="本次真实查询未能完成，请稍后重试。")
    return {"snapshot": snapshot.model_dump(mode="json") if snapshot else None,
            "result": result.model_dump(mode="json")}


async def save_result(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    if state.get("result") is None:
        # 旧检查点可能停在固定候选查询之后，需要重新发起真实查询。
        result = PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["retired_candidate_source"],
                            explanation="旧固定候选入口已退役，请重新查询。")
        return {"status": "failed", "result": result.model_dump(mode="json")}
    result = PlanResult.model_validate(state["result"])
    if result.status not in (PlanStatus.FEASIBLE, PlanStatus.RECOMMENDED):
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


async def review_confirmation(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    """Checkpoint supplier evidence before the separate idempotent confirmation write."""
    command = TripCommand.model_validate(state["command"])
    version = TripVersion.model_validate(state["previous_version"])
    if command.plan_id not in {p.id for p in version.result.plans}:
        raise ServiceError(409, "plan_not_in_version", "方案不属于当前版本")
    if runtime.context.candidates is None:
        raise ServiceError(409, "live_confirmation_not_supported", "真实候选须通过供应商复查")
    runtime.stream_writer({"node": "review_confirmation", "stage": "checking_booking"})
    try:
        booking = await runtime.context.candidates.booking_options(
            version, command.plan_id, datetime.fromisoformat(state["started_at"]))
    except (MCPSetupError, ExceptionGroup, TimeoutError, ValidationError):
        booking = None
    if not booking or any(item.status in ("changed", "unavailable") for item in booking.items):
        result = PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["booking_recheck_failed"],
                            explanation="候选已变化或复查未完成，请重新查询后再确认。")
        return {"status": "failed", "result": result.model_dump(mode="json")}
    return {"booking_options": booking.model_dump(mode="json")}


async def confirm_version(state: TripState, runtime: Runtime[WorkflowContext]) -> dict:
    command = TripCommand.model_validate(state["command"])
    previous = state.get("previous_version")
    if previous is None:
        raise ServiceError(409, "no_version", "尚无可确认方案")
    version = TripVersion.model_validate(previous)
    if command.plan_id not in {p.id for p in version.result.plans}:
        raise ServiceError(409, "plan_not_in_version", "方案不属于当前版本")
    if version.snapshot.data_kind == "live" and not state.get("booking_options"):
        raise ServiceError(409, "booking_recheck_required", "真实候选须通过供应商复查")
    saved = await runtime.context.repository.confirm_version(state["user_id"], state["trip_id"],
        command.expected_version_id, command.plan_id, command.command_id)
    return {"current_version": saved.model_dump(mode="json"), "status": "ready"}
