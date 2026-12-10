"""fixture-v1 固定候选适配；绝不读取 expected，也不调用评测判定器。

测试日期和地点都是固定快照的适用范围，不是任意城市的供应商搜索能力。
P2 替换此入口时应提供真实来源/时效，不能将 synthetic 改标为 live。
"""
import json
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

from .schemas import CandidateSnapshot, TripRequest, TripVersion
from .providers import HotelProviderError

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "evals/p0/fixtures.json"
# 固定快照只适用于这两个已验收的地点和工作日范围；不按城市名称猜通勤。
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
    # 仅读候选及来源元信息，不将 defaults、cases 或 expected 注入运行时需求。
    return CandidateSnapshot.model_validate({
        **deepcopy(data["snapshots"][snapshot_id]), "snapshot_id": snapshot_id,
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


def select_affected_candidates(previous: TripVersion, fresh: CandidateSnapshot,
                               changed_fields: set[str], locked_ids: list[str]) -> CandidateSnapshot:
    """酒店约束修改复用原交通。任何锁定项必须来自原选中方案且内容不变。"""
    old = previous.snapshot
    result = fresh.model_copy(deep=True)
    if changed_fields <= {"hotel_cap_cents", "policy", "preferences", "trip_overrides", "locked_ids"}:
        result.transport = deepcopy(old.transport)
    selected = next(p for p in previous.result.plans if p.id == previous.selected_plan_id)
    allowed = set(selected.transport_ids) | ({selected.hotel_id} if selected.hotel_id else set())
    if not set(locked_ids) <= allowed:
        raise CandidateUnavailable("锁定项不属于当前选中的方案")
    for table in ("transport", "hotels"):
        old_items = {item.id: item for item in getattr(old, table)}
        new_items = {item.id: item for item in getattr(result, table)}
        for item_id in set(locked_ids) & old_items.keys():
            if item_id in new_items and new_items[item_id] != old_items[item_id]:
                raise CandidateUnavailable("锁定候选内容发生变化")
            new_items[item_id] = old_items[item_id].model_copy(deep=True)
        setattr(result, table, list(new_items.values()))
    return result


def plan_refresh(request: TripRequest, previous: TripVersion | None, changed_fields: set[str]):
    """网络调用前决定交通是否可复用；未知变更采取重新加载，不猜测影响。"""
    hotel_only = {"hotel_cap_cents", "policy", "preferences", "trip_overrides", "locked_ids"}
    return previous is not None and changed_fields <= hotel_only


async def load_snapshot(request, *, previous=None, changed_fields=None, hotel_provider=None,
                        snapshot_loader=match_snapshot):
    reuse = plan_refresh(request, previous, set(changed_fields or []))
    snapshot = previous.snapshot.model_copy(deep=True) if reuse else snapshot_loader(request)
    if hotel_provider is None:
        return select_affected_candidates(previous, snapshot, set(changed_fields or []), request.locked_ids) if previous else snapshot
    # 住宿日期依据实际到达日；对不同交通组合的同一住宿区间只搜一次。
    checkout = request.work_slots[-1].end.date()
    intervals = sorted({(t.arrive + timedelta(minutes=getattr(request.buffers, t.mode + "_exit"))).date()
                        for t in snapshot.transport if t.direction == "outbound"})
    intervals = [day for day in intervals if day < checkout]
    hotels = []
    caps = [x for x in (request.hotel_cap_cents, request.policy.hotel_cap_cents) if x is not None]
    selected = None
    if previous:
        selected_plan = next(p for p in previous.result.plans if p.id == previous.selected_plan_id)
        selected = next((h for h in previous.snapshot.hotels if h.id == selected_plan.hotel_id), None)
    locked_hotel = selected if selected and selected.id in request.locked_ids else None
    if previous:
        allowed = set(selected_plan.transport_ids) | ({selected_plan.hotel_id} if selected_plan.hotel_id else set())
        if not set(request.locked_ids) <= allowed:
            raise CandidateUnavailable("锁定项不属于当前选中的方案")
    try:
        if locked_hotel:
            hotels = [locked_hotel.model_copy(deep=True)]
        else:
            for checkin in intervals:
                hotels.extend(await hotel_provider.search_hotels(city=request.destination,
                    checkin=checkin, checkout=checkout, max_price_cents=min(caps) if caps else None))
    except HotelProviderError as exc:
        raise CandidateUnavailable(str(exc)) from None
    old_hotels = {h.id: h for h in snapshot.hotels}
    snapshot.hotels = hotels
    if any(h.provider == "flyai" for h in hotels) or intervals:
        snapshot.data_kind = "mixed"  # 交通／路线仍是原快照来源，不能宣称全链路 live。
        snapshot.source = "fixture-v1 transport/routes + flyai hotels"
        # 样本酒店的接驳不适用于真实酒店；待真实高德路线接入后按酒店 ID 关联。
        if any(h.id not in old_hotels or h.address != old_hotels[h.id].address for h in hotels):
            for key in ("station_hotel", "hotel_work"):
                snapshot.routes.pop(key, None)
    return select_affected_candidates(previous, snapshot, set(changed_fields or []), request.locked_ids) if previous else snapshot
