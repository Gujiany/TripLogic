"""P1 对外契约。金额是整数分；未知费用为 None，不能用 0 补齐。

P0 是业务规则依据；这里校验数据形状与局部不变量，门到门规划留给 planner。
参考：https://docs.pydantic.dev/latest/concepts/validators/
"""
from datetime import date, datetime, timedelta, time
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import (AfterValidator, AwareDatetime, BaseModel, ConfigDict,
                      Field, StrictBool, field_serializer, model_validator)


Identifier = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S+$")]


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("文本不能仅包含空白")
    return value


Text = Annotated[str, Field(min_length=1), AfterValidator(_nonblank)]


Cents = Annotated[int, Field(strict=True, ge=0)]
Minutes = Annotated[int, Field(strict=True, ge=0)]


def _beijing(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(hours=8):
        raise ValueError("时间必须带北京时间 +08:00 时区")
    return value


BeijingTime = Annotated[AwareDatetime, AfterValidator(_beijing)]


class Contract(BaseModel):
    # 拒绝拼错的字段；默认工厂防止不同请求共享列表或字典。
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Preferences(Contract):
    transport: Literal["rail", "air", "any"] | None = None
    ground_transport: Literal["compare", "transit", "transit_only", "driving_only"] | None = None
    ranking: Literal["cost", "time", "commute", "comfort", "reliability", "any"] | None = None
    stay: Literal["same_day", "overnight_allowed", "any"] | None = None
    hotel_brands: list[Text] = Field(default_factory=list)
    airline_brands: list[Text] = Field(default_factory=list)


class Policy(Contract):
    status: Literal["unknown", "none", "provided"] = "unknown"
    hotel_cap_cents: Cents | None = None
    version: Text | None = None
    source: Text | None = None

    @model_validator(mode="after")
    def check_provenance(self):
        if self.status == "provided" and not (self.version and self.source):
            raise ValueError("已提供的政策必须保留版本与出处")
        if self.status != "provided" and any(
            value is not None for value in (self.hotel_cap_cents, self.version, self.source)
        ):
            raise ValueError("政策内容必须与 provided 状态一同提交")
        return self


class Buffers(Contract):
    # 默认值是规划建议；存在默认值不表示用户已经确认。
    work: Minutes = 30
    rail_entry: Minutes = 45
    air_entry: Minutes = 120
    rail_exit: Minutes = 15
    air_exit: Minutes = 30


class WorkSlot(Contract):
    start: BeijingTime
    end: BeijingTime

    @model_validator(mode="after")
    def check_interval(self):
        if self.start >= self.end or self.start.date() != self.end.date():
            raise ValueError("工作时段须在同一天内递增；跨日工作请按日列出")
        return self


SuggestedTimeField = Literal["earliest_departure", "latest_return", "work_slots"]
PlaceField = Literal["origin", "work_address", "return_to"]


class PlaceLookup(Contract):
    keyword: Annotated[Text, Field(max_length=160)]
    city: Annotated[Text, Field(max_length=80)] | None = None


class MapPlace(Contract):
    id: Identifier
    name: Text
    address: str = ""
    label: Text


class TripRequest(Contract):
    """允许部分需求进入补齐流程。PATCH 必须用 exclude_unset=True 合并。

    null=未知；budget_cents 为 null 且该字段已确认=明确不限预算。
    confirmed_fields 由工作流在用户确认之后维护，不由模型自行填充。
    """
    origin: Text | None = None
    return_to: Text | None = None
    destination: Text | None = None
    work_address: Text | None = None
    map_places: dict[PlaceField, MapPlace] = Field(default_factory=dict)
    earliest_departure: BeijingTime | None = None
    latest_return: BeijingTime | None = None
    work_slots: list[WorkSlot] | None = None
    budget_cents: Cents | None = None
    budget_hard: StrictBool | None = None
    policy: Policy = Field(default_factory=Policy)
    preferences: Preferences = Field(default_factory=Preferences)
    trip_overrides: Preferences = Field(default_factory=Preferences)
    buffers: Buffers = Field(default_factory=Buffers)
    hotel_cap_cents: Cents | None = None
    reimbursement_cap_cents: Cents | None = None
    locked_ids: list[Identifier] = Field(default_factory=list)
    confirmed_fields: set[str] = Field(default_factory=set)

    @field_serializer("trip_overrides")
    def serialize_overrides(self, value: Preferences):
        # 检查点往返必须保留“未提交”和“显式 null”的差别；若序列化默认
        # None/[]，恢复时它们会变成显式覆盖，意外抹掉全部长期偏好。
        return value.model_dump(exclude_unset=True)

    @model_validator(mode="after")
    def check_intervals_and_confirmation(self):
        if self.earliest_departure and self.latest_return:
            if self.earliest_departure >= self.latest_return:
                raise ValueError("出发下限必须早于返回上限")
        slots = self.work_slots or []
        for left, right in zip(slots, slots[1:]):
            if left.end > right.start:
                raise ValueError("工作时段必须按时间排序且不能重叠")
        allowed = set(type(self).model_fields) - {"confirmed_fields"}
        if not self.confirmed_fields <= allowed:
            raise ValueError("confirmed_fields 含未知字段")
        if len(self.locked_ids) != len(set(self.locked_ids)):
            raise ValueError("锁定 ID 不能重复")
        return self

    def missing_fields(self) -> list[str]:
        required = ("origin", "return_to", "destination", "work_address",
                    "earliest_departure", "latest_return", "work_slots")
        missing = [name for name in required if not getattr(self, name)]
        # 不把未询问预算等同于明确不限，也不把建议缓冲当作已确认。
        for name in ("budget_cents", "budget_hard", "buffers"):
            if name not in self.confirmed_fields or (name == "budget_hard" and self.budget_hard is None):
                missing.append(name)
        return missing


class TransportCandidate(Contract):
    id: Identifier
    direction: Literal["outbound", "return"]
    mode: Literal["rail", "air"]
    from_location: Text = Field(alias="from")
    to: Text
    depart: BeijingTime
    arrive: BeijingTime
    seat_class: Text = Field(alias="class")
    price_cents: Cents | None
    unknown_costs: list[Text] = Field(default_factory=list)
    number: str | None = None
    fare_code: str | None = None
    cabin_class: str | None = None
    from_city: str | None = None
    to_city: str | None = None
    from_code: str | None = None
    to_code: str | None = None
    from_city_code: str | None = None
    to_city_code: str | None = None
    queried_at: BeijingTime | None = None
    inventory: Literal["reported", "unknown"] = "unknown"
    punctuality_pct: Annotated[float, Field(ge=0, le=100)] | None = None
    comfort_score: Annotated[float, Field(ge=0)] | None = None

    @model_validator(mode="after")
    def check_times(self):
        if self.depart >= self.arrive:
            raise ValueError("候选到达时间必须晚于出发时间")
        return self


class HotelCandidate(Contract):
    id: Identifier
    address: Text
    room: Text
    checkin: date
    checkout: date
    nightly_cents: dict[date, Cents | None]
    unknown_costs: list[Text] = Field(default_factory=list)
    provider: Literal["synthetic", "flyai"] = "synthetic"
    provider_id: Text | None = None
    room_id: Text | None = None
    quote_id: Text | None = None
    name: Text | None = None
    queried_at: BeijingTime | None = None
    valid_until: BeijingTime | None = None
    price_kind: Literal["fixed", "reference", "quoted", "unknown"] = "fixed"
    reference_price_cents: Cents | None = None
    stay_total_cents: Cents | None = None
    tax_included: StrictBool | None = None
    booking_url: Text | None = None
    booking_kind: Literal["none", "entry", "candidate"] = "none"
    recheck_status: Literal["not_checked", "unverified", "changed", "unavailable", "verified"] = "not_checked"
    checkin_from: time | None = None
    checkout_by: time | None = None
    search_city: Text | None = None

    @model_validator(mode="after")
    def check_dates(self):
        if self.checkin >= self.checkout:
            raise ValueError("入住必须早于离店")
        if self.valid_until and (not self.queried_at or self.valid_until < self.queried_at):
            raise ValueError("酒店有效期不能早于查询时间")
        # 缺逐晚价格不能补零；FlyAI 可保留参考价进入推荐流程。
        if any(not self.checkin <= night < self.checkout for night in self.nightly_cents):
            raise ValueError("逐晚价格日期不在入住区间内")
        return self


class TransferEstimate(Contract):
    mode: Literal["driving", "transit"] | None = None
    minutes: Minutes
    cost_cents: Cents | None


class RouteCandidate(TransferEstimate):
    uses: Annotated[int, Field(strict=True, ge=1)]
    cost_kind: Literal["estimated", "quoted", "fixed"]
    queried_at: BeijingTime | None = None
    other_mode: TransferEstimate | None = None


class CandidateSnapshot(Contract):
    snapshot_id: Identifier
    data_kind: Literal["synthetic", "fixed", "live", "mixed"]
    source: Text
    queried_at: BeijingTime
    valid_until: BeijingTime | None = None
    complete: StrictBool
    search_limited: StrictBool = False
    transport: list[TransportCandidate] = Field(default_factory=list)
    hotels: list[HotelCandidate] = Field(default_factory=list)
    routes: dict[str, RouteCandidate] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_snapshot(self):
        ids = [item.id for item in [*self.transport, *self.hotels]]
        if len(ids) != len(set(ids)):
            raise ValueError("快照内候选 ID 必须唯一")
        if self.valid_until is not None and self.valid_until < self.queried_at:
            raise ValueError("有效期不能早于查询时间")
        return self


class ItineraryStep(Contract):
    kind: Literal["transfer", "transport", "buffer", "work", "stay"]
    title: Text
    start: BeijingTime
    end: BeijingTime
    transfer_key: str | None = None
    transport_id: Identifier | None = None


class Plan(Contract):
    id: Identifier
    transport_ids: list[Identifier] = Field(min_length=2, max_length=2)
    hotel_id: Identifier | None = None
    known_subtotal_cents: Cents
    total_cents: Cents | None
    unknown_costs: list[Text] = Field(default_factory=list)
    arrival_home: BeijingTime
    door_minutes: Minutes
    commute_minutes: Minutes
    warnings: list[Text] = Field(default_factory=list)
    arrival_margin_minutes: Minutes | None = None
    punctuality_pct: Annotated[float, Field(ge=0, le=100)] | None = None
    transfer_keys: list[str] = Field(default_factory=list)
    itinerary: list[ItineraryStep] = Field(default_factory=list)
    summary: str | None = None

    @model_validator(mode="after")
    def check_costs(self):
        if self.unknown_costs and self.total_cents is not None:
            raise ValueError("存在未知费用时完整总价必须为 null")
        if self.total_cents is not None and self.total_cents != self.known_subtotal_cents:
            raise ValueError("完整总价必须等于已知小计")
        if self.total_cents is None and not self.unknown_costs:
            raise ValueError("未知总价必须说明缺失费用")
        return self


class PlanStatus(str, Enum):
    NEEDS_INPUT = "needs_input"
    INVALID_INPUT = "invalid_input"
    FEASIBLE = "feasible"
    RECOMMENDED = "recommended"
    AWAITING_APPROVAL = "awaiting_approval"
    INFEASIBLE = "infeasible"
    DATA_UNAVAILABLE = "data_unavailable"


TimeWindowField = Literal["earliest_departure", "latest_return"]


class TimeWindowChange(Contract):
    field: TimeWindowField
    before: BeijingTime
    after: BeijingTime


class TimeAlternative(Contract):
    changes: list[TimeWindowChange]
    snapshot: CandidateSnapshot
    plans: list[Plan]
    comparison_only: bool = False
    stay: Literal["overnight_allowed"] | None = None


class PlanResult(Contract):
    status: PlanStatus
    plans: list[Plan] = Field(default_factory=list)
    uncertain: list[Plan] = Field(default_factory=list)
    approval: list[Plan] = Field(default_factory=list)
    missing: list[Text] = Field(default_factory=list)
    conflicts: list[Text] = Field(default_factory=list)
    explanation: str | None = None
    alternative: TimeAlternative | None = None
    main_transport: list[TransportCandidate] = Field(default_factory=list)
    # Kept for old checkpoints that still contain synthesized address choices.
    location_choices: dict[str, list[Text]] = Field(default_factory=dict, exclude=True)

    @model_validator(mode="after")
    def check_feasible(self):
        if self.status == PlanStatus.FEASIBLE:
            if not self.plans or any(p.total_cents is None for p in self.plans):
                raise ValueError("可行结果必须包含费用完整的方案")
        elif self.status == PlanStatus.RECOMMENDED:
            if not self.plans:
                raise ValueError("推荐结果必须包含可选择方案")
        elif self.plans:
            raise ValueError("非可行结果不能包含可行方案")
        return self


class TripVersion(Contract):
    user_id: Identifier
    thread_id: Identifier
    trip_id: Identifier
    run_id: Identifier
    version_id: Identifier
    version: Annotated[int, Field(strict=True, ge=1)]
    created_at: BeijingTime
    request: TripRequest
    snapshot: CandidateSnapshot
    result: PlanResult
    selected_plan_id: Identifier
    confirmed: StrictBool = False

    @model_validator(mode="after")
    def check_selection(self):
        if self.result.status not in (PlanStatus.FEASIBLE, PlanStatus.RECOMMENDED):
            raise ValueError("只有可行或推荐方案才能提交为行程版本")
        if self.selected_plan_id not in {plan.id for plan in self.result.plans}:
            raise ValueError("选中的方案不属于此版本")
        return self


class BookingCheck(Contract):
    candidate_id: Identifier
    label: Text
    status: Literal["unverified", "changed", "unavailable", "verified"]
    booking_url: Text | None = None
    booking_kind: Literal["none", "entry", "candidate"] = "none"


class BookingOptions(Contract):
    version_id: Identifier
    plan_id: Identifier
    items: list[BookingCheck]


class BookingRequest(Contract):
    expected_version_id: Identifier


class CommandType(str, Enum):
    MESSAGE = "message"
    ACCEPT_INPUT = "accept_input"
    GENERATE = "generate"
    MODIFY = "modify"
    CONFIRM = "confirm"
    RESUME = "resume"


QuestionKind = Literal["priority", "reimbursement", "stay"]


class QuestionDraft(Contract):
    kind: QuestionKind
    prompt: Annotated[str, Field(max_length=160), AfterValidator(_nonblank)]


class QuestionOption(Contract):
    id: Identifier
    label: Text
    requires_amount: bool = False


class TripQuestion(QuestionDraft):
    kind: QuestionKind | Literal["return_location"]
    id: Identifier
    optional: bool
    options: list[QuestionOption]


class QuestionAnswer(Contract):
    option_id: Identifier
    amount_cents: Cents | None = None


class TripCommand(Contract):
    # command_id 是客户端重试幂等键；run_id 由服务为执行分配，两者不混用。
    command_id: Identifier
    type: CommandType
    message: Text | None = None
    request_patch: TripRequest | None = None
    expected_version_id: Identifier | None = None
    plan_id: Identifier | None = None
    answers: dict[Identifier, QuestionAnswer] = Field(default_factory=dict)
    allow_time_relaxation: StrictBool = False

    @field_serializer("request_patch")
    def serialize_request_patch(self, value: TripRequest | None):
        # 命令进入检查点/interrupt 前必须保留补丁的字段存在性；完整 dump
        # 会把默认 null 变成显式清除，导致恢复时抹掉已补齐的地点和时间。
        return value.model_dump(mode="json", exclude_unset=True) if value is not None else None

    @model_validator(mode="after")
    def check_command(self):
        kind = self.type
        if kind == CommandType.MESSAGE and self.message is None:
            raise ValueError("message 命令需要 message")
        if kind == CommandType.ACCEPT_INPUT and self.request_patch is None:
            raise ValueError("accept_input 命令需要已核对的 request_patch")
        if self.allow_time_relaxation and kind != CommandType.ACCEPT_INPUT:
            raise ValueError("只能在需求复核时授权试宽 AI 建议时间")
        if kind == CommandType.MODIFY and not (self.message or self.request_patch):
            raise ValueError("modify 命令需要 message 或 request_patch")
        if kind in (CommandType.MODIFY, CommandType.CONFIRM) and not self.expected_version_id:
            raise ValueError("修改或确认必须指定 expected_version_id")
        if kind == CommandType.CONFIRM and self.plan_id is None:
            raise ValueError("confirm 命令需要 plan_id")
        if kind not in (CommandType.MESSAGE, CommandType.MODIFY) and self.message is not None:
            raise ValueError("此命令不接受 message")
        if kind not in (CommandType.ACCEPT_INPUT, CommandType.GENERATE, CommandType.MODIFY) and self.request_patch is not None:
            raise ValueError("此命令不接受 request_patch")
        if kind != CommandType.CONFIRM and self.plan_id is not None:
            raise ValueError("只有 confirm 命令接受 plan_id")
        if kind != CommandType.ACCEPT_INPUT and self.answers:
            raise ValueError("只有 accept_input 命令接受选择题答案")
        return self


class CreateTrip(Contract):
    request: TripRequest = Field(default_factory=TripRequest)


class TripView(Contract):
    user_id: Identifier
    thread_id: Identifier
    trip_id: Identifier
    status: Literal["created", "running", "needs_input", "needs_review", "ready", "failed"]
    request: TripRequest
    current_version: TripVersion | None = None
    latest_result: PlanResult | None = None
    missing: list[Text] = Field(default_factory=list)
    questions: list[TripQuestion] = Field(default_factory=list)
    clarifications: list[Text] = Field(default_factory=list)
    suggested_fields: list[SuggestedTimeField] = Field(default_factory=list)


class PreferenceView(Contract):
    user_id: Identifier
    scope: Text
    preferences: Preferences


class ErrorDetail(Contract):
    code: Text
    message: Text
    # details 只允许主动选取的公开字段，不放原始异常、请求内容或凭据。
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(Contract):
    error: ErrorDetail


class ProgressEvent(Contract):
    run_id: Identifier
    trip_id: Identifier
    node: Identifier
    event_type: Literal["progress", "reasoning", "needs_input", "needs_review", "result", "error", "done"]
    status: Text
    version_id: Identifier | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
