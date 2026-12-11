"""向离线工作流测试提供 fixture-v1 候选快照。"""
import json
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from backend.app.preferences import merge_preferences
from backend.app.schemas import CandidateSnapshot, PlanResult, PlanStatus, TripRequest
from .verify import evaluate

FIXTURE_PATH = Path(__file__).with_name("fixtures.json")
_SCOPES = {
    "day": (("上海人民广场地铁站", "上海人民广场地铁站", "杭州", "杭州测试会议中心"),
            {date(2026, 12, 10)}),
    "overnight": (("北京国贸", "北京国贸", "上海", "上海测试办公室"),
                  {date(2026, 12, 10), date(2026, 12, 11)}),
}


class CandidateUnavailable(ValueError):
    """固定数据不适用；属于数据不可用，不代表现实世界无解。"""


def load_fixed_snapshot(snapshot_id: str, path: Path = FIXTURE_PATH) -> CandidateSnapshot:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["version"] != "fixture-v1" or data["data_kind"] != "synthetic":
        raise CandidateUnavailable("固定候选版本或数据类型不匹配")
    if snapshot_id not in data["snapshots"]:
        raise CandidateUnavailable("未找到固定快照")
    return CandidateSnapshot.model_validate({
        **data["snapshots"][snapshot_id], "snapshot_id": snapshot_id,
        **{key: data[key] for key in ("data_kind", "source", "queried_at", "valid_until")},
    })


def match_snapshot(request: TripRequest) -> CandidateSnapshot:
    locations = tuple(getattr(request, key) for key in
                      ("origin", "return_to", "destination", "work_address"))
    days = {slot.start.date() for slot in request.work_slots or []}
    for snapshot_id, (scope, work_days) in _SCOPES.items():
        if locations == scope and days == work_days:
            return load_fixed_snapshot(snapshot_id)
    raise CandidateUnavailable("地点或工作日期超出 fixture-v1 的适用范围")


def plan_trip(request, snapshot, previous=None):
    try:
        request = TripRequest.model_validate(request)
    except ValidationError:
        return PlanResult(status=PlanStatus.INVALID_INPUT, conflicts=["invalid_request"])
    required_routes = {"origin_station", "station_work"}
    if snapshot.hotels:
        required_routes |= {"station_hotel", "hotel_work"}
    if not required_routes <= snapshot.routes.keys():
        return PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["missing_routes"])
    if previous and request.locked_ids:
        old = {item.id: item for item in (*previous.snapshot.transport, *previous.snapshot.hotels)}
        current = {item.id: item for item in (*snapshot.transport, *snapshot.hotels)}
        if any(old.get(key) != current.get(key) for key in request.locked_ids):
            return PlanResult(status=PlanStatus.INFEASIBLE, conflicts=["locked_content"])
    data = request.model_dump(mode="json")
    data["preferences"] = merge_preferences(request.preferences, request.trip_overrides).model_dump(mode="json")
    data["trip_overrides"] = {}
    result = evaluate(data, snapshot.model_dump(mode="json", by_alias=True))
    for section in ("plans", "uncertain", "approval"):
        for plan in result.get(section, []):
            plan.pop("preference_penalty")
    return PlanResult.model_validate({key: result[key] for key in PlanResult.model_fields if key in result})


class FixtureCandidates:
    def __init__(self, load=match_snapshot):
        self.load = load

    async def search(self, request, *, previous, changed_fields, now, on_progress=None, relaxable_time_fields=frozenset()):
        try:
            snapshot = self.load(request)
        except CandidateUnavailable as exc:
            return None, PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=[str(exc)])
        return snapshot, plan_trip(request, snapshot, previous)

    async def booking_options(self, version, plan_id, now):
        raise AssertionError("固定回归候选没有供应商预订入口")
