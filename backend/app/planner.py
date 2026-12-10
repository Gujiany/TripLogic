"""可审计的有限枚举规划器；无模型、网络、数据库或 P0 oracle 依赖。

P1 仅支持 fixture-v1 的对称接驳与酒店接待约定。所有等号边界允许通过。
真实市内路线接入前，不将这里的对称路线与 uses 计费推广到真实城市。
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from itertools import product

from pydantic import ValidationError

from .preferences import merge_preferences
from .schemas import (CandidateSnapshot, HotelCandidate, Plan, PlanResult, PlanStatus,
                      TransportCandidate, TripRequest, TripVersion)


@dataclass(frozen=True)
class Combination:
    outbound: TransportCandidate
    returning: TransportCandidate
    hotel: HotelCandidate | None


def validate_request(request: TripRequest | dict) -> TripRequest | PlanResult:
    try:
        request = TripRequest.model_validate(request)
    except ValidationError:
        return PlanResult(status=PlanStatus.INVALID_INPUT, conflicts=["invalid_request"])
    missing = request.missing_fields()
    if missing:
        return PlanResult(status=PlanStatus.NEEDS_INPUT, missing=missing)
    return request


def enumerate_plans(request: TripRequest, snapshot: CandidateSnapshot):
    """只枚举匹配去返站点组合；交通软偏好不得在此剔除候选。"""
    outs = [x for x in snapshot.transport if x.direction == "outbound"]
    backs = [x for x in snapshot.transport if x.direction == "return"]
    last_work_day = request.work_slots[-1].end.date()
    for out, back in product(outs, backs):
        if out.to != back.from_location or out.from_location != back.to:
            continue
        arrival = out.arrive + timedelta(minutes=getattr(request.buffers, out.mode + "_exit"))
        hotels = [h for h in snapshot.hotels if h.checkin == arrival.date() and h.checkout == last_work_day] if arrival.date() < last_work_day else [None]
        for hotel in hotels:
            yield Combination(out, back, hotel)


def _nights(hotel: HotelCandidate):
    return [hotel.checkin + timedelta(days=i)
            for i in range((hotel.checkout - hotel.checkin).days)]


def _used_routes(combo: Combination, snapshot: CandidateSnapshot):
    keys = ("origin_station", "station_work", "station_hotel", "hotel_work") if combo.hotel else (
        "origin_station", "station_work")
    return [snapshot.routes[key] for key in keys]


def check_constraints(request: TripRequest, snapshot: CandidateSnapshot, combo: Combination,
                      previous: TripVersion | None = None) -> list[str]:
    """仅检查硬条件；成本完整性和政策待批由结果分类处理。"""
    out, back, hotel = combo.outbound, combo.returning, combo.hotel
    routes, buffers, slots = snapshot.routes, request.buffers, request.work_slots
    conflicts = []
    minutes = lambda value: timedelta(minutes=value)
    ids = {out.id, back.id} | ({hotel.id} if hotel else set())
    if not set(request.locked_ids) <= ids:
        conflicts.append("locked_ids")
    if previous:
        selected = next(p for p in previous.result.plans if p.id == previous.selected_plan_id)
        allowed = set(selected.transport_ids) | ({selected.hotel_id} if selected.hotel_id else set())
        old = {x.id: x for x in [*previous.snapshot.transport, *previous.snapshot.hotels]}
        current = {x.id: x for x in [out, back, *([hotel] if hotel else [])]}
        if any(key not in allowed or current.get(key) != old.get(key) for key in request.locked_ids):
            conflicts.append("locked_content")
    elif request.locked_ids:
        conflicts.append("locked_ids")
    arrival = out.arrive + minutes(getattr(buffers, out.mode + "_exit"))
    home = back.arrive + minutes(getattr(buffers, back.mode + "_exit") + routes["origin_station"].minutes)
    if request.earliest_departure + minutes(routes["origin_station"].minutes + getattr(buffers, out.mode + "_entry")) > out.depart:
        conflicts.append("departure_buffer")
    if slots[-1].end + minutes(routes["station_work"].minutes + getattr(buffers, back.mode + "_entry")) > back.depart:
        conflicts.append("return_buffer")
    if home > request.latest_return:
        conflicts.append("latest_return")
    if hotel:
        if hotel.checkin != arrival.date() or hotel.checkout != slots[-1].end.date():
            conflicts.append("hotel_dates")
        at_hotel = arrival + minutes(routes["station_hotel"].minutes)
        checkin_from = hotel.checkin_from if hotel.provider == "flyai" else time(14)
        checkout_by = hotel.checkout_by if hotel.provider == "flyai" else time(12)
        # 真实酒店未知接待条件不使用样本规则；费用阶段将其列为未核实。
        ready = max(at_hotel, datetime.combine(hotel.checkin, checkin_from or time(0), tzinfo=arrival.tzinfo))
        if ready.date() != hotel.checkin or ready.time() > time(23, 59):
            conflicts.append("hotel_checkin")
        commute = minutes(routes["hotel_work"].minutes)
        if ready + commute + minutes(buffers.work) > slots[0].start:
            conflicts.append("work_buffer")
        if any(a.end + commute * 2 + minutes(buffers.work) > b.start for a, b in zip(slots, slots[1:])):
            conflicts.append("work_buffer")
        # 最后工作前退房，且不晚于 12:00。早上退房允许，不强迫等到中午。
        checkout_at = min(datetime.combine(hotel.checkout, checkout_by or time(23, 59), tzinfo=arrival.tzinfo),
                          slots[-1].start - commute - minutes(buffers.work))
        if checkout_at.date() != hotel.checkout:
            conflicts.append("hotel_checkout")
        if request.hotel_cap_cents is not None and any(
            hotel.nightly_cents.get(n) is not None and hotel.nightly_cents[n] > request.hotel_cap_cents
            for n in _nights(hotel)
        ):
            conflicts.append("hotel_cap")
    elif arrival + minutes(routes["station_work"].minutes + buffers.work) > slots[0].start:
        conflicts.append("work_buffer")
    return conflicts


def calculate_costs(combo: Combination, snapshot: CandidateSnapshot) -> tuple[int, int | None, list[str]]:
    """已知小计可证明超预算；缺一晚价或税费时完整总价仍为 None。"""
    prices = [combo.outbound.price_cents, combo.returning.price_cents]
    unknown = [*combo.outbound.unknown_costs, *combo.returning.unknown_costs]
    if combo.hotel:
        hotel = combo.hotel
        nights = [hotel.nightly_cents.get(n) for n in _nights(hotel)]
        if hotel.stay_total_cents is not None:
            prices.append(hotel.stay_total_cents)
            if None in nights:
                unknown.append("hotel_nightly_price_unknown")
        else:
            prices.extend(nights)
        unknown.extend(hotel.unknown_costs)
        if hotel.provider == "flyai":
            if hotel.price_kind != "quoted" or hotel.tax_included is not True:
                unknown.append("hotel_quote_tax_unverified")
            if hotel.checkin_from is None or hotel.checkout_by is None:
                unknown.append("hotel_reception_times_unknown")
            if not hotel.room_id or not hotel.quote_id:
                unknown.append("hotel_product_identity_unknown")
    prices.extend(None if r.cost_cents is None else r.cost_cents * r.uses
                  for r in _used_routes(combo, snapshot))
    if None in prices:
        unknown.append("missing_price")
    subtotal = sum(p for p in prices if p is not None)
    return subtotal, None if unknown else subtotal, sorted(set(unknown))


def rank_plans(plans: list[Plan], request: TripRequest, snapshot: CandidateSnapshot) -> list[Plan]:
    prefs = merge_preferences(request.preferences, request.trip_overrides)
    transports = {x.id: x for x in snapshot.transport}
    metric = {"time": "door_minutes", "commute": "commute_minutes"}.get(prefs.ranking, "total_cents")
    hotels = {x.id: x for x in snapshot.hotels}

    def key(plan):
        penalty = sum(transports[x].mode != prefs.transport for x in plan.transport_ids) if prefs.transport in ("rail", "air") else 0
        value = getattr(plan, metric)
        # 完整价和酒店参考价分别排序，不以部分小计冒充完整总价。
        if metric == "total_cents" and value is None:
            value = hotels[plan.hotel_id].reference_price_cents
        return metric == "total_cents" and plan.total_cents is None, penalty, value, plan.id
    # 成本排序区分完整总价与参考价；时间／通勤排序继续按实际指标。
    return sorted(plans, key=key)


def plan_trip(request: TripRequest | dict, snapshot: CandidateSnapshot,
              previous_version: TripVersion | None = None, *, now: datetime | None = None) -> PlanResult:
    checked = validate_request(request)
    if isinstance(checked, PlanResult):
        return checked
    request = checked
    # 真实报价未接入。拒绝将合成算法套用 live 数据，避免声称已验证真实可售性。
    if snapshot.data_kind == "live":
        return PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["live_candidates_not_supported"])
    if not snapshot.complete or (snapshot.valid_until and (now is None or now > snapshot.valid_until)):
        return PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["incomplete_or_expired_snapshot"])
    required_routes = {"origin_station", "station_work"}
    if snapshot.hotels:
        required_routes |= {"station_hotel", "hotel_work"}
    if not required_routes <= snapshot.routes.keys():
        return PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["missing_routes"])
    outbound = [t for t in snapshot.transport if t.direction == "outbound"]
    if outbound and all((t.arrive + timedelta(minutes=getattr(request.buffers, t.mode + "_exit"))).date()
           < request.work_slots[-1].end.date() for t in outbound) and not snapshot.hotels:
        return PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=["missing_hotel_candidates"])
    feasible, recommended, uncertain, approval, conflicts = [], [], [], [], set()
    for combo in enumerate_plans(request, snapshot):
        violated = check_constraints(request, snapshot, combo, previous_version)
        if violated:
            conflicts.update(violated)
            continue
        subtotal, total, unknown = calculate_costs(combo, snapshot)
        if combo.hotel and combo.hotel.provider == "flyai" and (
            combo.hotel.queried_at is None or now is None or
            (combo.hotel.valid_until is not None and now > combo.hotel.valid_until)):
            unknown.append("hotel_quote_freshness_unknown")
            total = None
        if request.budget_hard and request.budget_cents is not None and subtotal > request.budget_cents:
            conflicts.add("budget")
            continue
        out, back, hotel = combo.outbound, combo.returning, combo.hotel
        home = back.arrive + timedelta(minutes=getattr(request.buffers, back.mode + "_exit") + snapshot.routes["origin_station"].minutes)
        plan = Plan(id="|".join((out.id, back.id, hotel.id if hotel else "-")),
                    transport_ids=[out.id, back.id], hotel_id=hotel.id if hotel else None,
                    known_subtotal_cents=subtotal, total_cents=total, unknown_costs=unknown,
                    arrival_home=home,
                    door_minutes=int(((request.work_slots[0].start-request.earliest_departure) +
                                      (home-request.work_slots[-1].end)).total_seconds() / 60),
                    commute_minutes=snapshot.routes["hotel_work" if hotel else "station_work"].minutes)
        # 仅放行酒店参考信息的缺口；交通费用、路线、政策及硬约束仍按原规则检查。
        reference_hotel = bool(hotel and hotel.provider == "flyai" and
            hotel.reference_price_cents is not None and hotel.queried_at is not None and
            now is not None and (hotel.valid_until is None or now <= hotel.valid_until) and
            out.price_cents is not None and back.price_cents is not None and
            not out.unknown_costs and not back.unknown_costs and
            all(r.cost_cents is not None for r in _used_routes(combo, snapshot)) and
            request.policy.status != "unknown")
        if reference_hotel:
            if request.policy.hotel_cap_cents is not None and any(
                p is not None and p > request.policy.hotel_cap_cents for p in hotel.nightly_cents.values()
            ):
                approval.append(plan)
                conflicts.add("policy")
                continue
            if request.hotel_cap_cents is not None and hotel.reference_price_cents > request.hotel_cap_cents:
                conflicts.add("hotel_reference_cap")
                continue
            plan.warnings = ["酒店为参考价，最终房型、含税价、库存及接待时段以飞猪页面为准"]
            if request.budget_hard and request.budget_cents is not None and total is None:
                plan.warnings.append("完整费用未知，尚不能证明满足总预算")
            if request.hotel_cap_cents is not None:
                plan.warnings.append("酒店参考价符合筛选上限，不代表每晚含税价已验证")
            if request.policy.hotel_cap_cents is not None:
                plan.warnings.append("酒店逐晚政策合规性未验证")
            recommended.append(plan)
        elif unknown or request.policy.status == "unknown":
            uncertain.append(plan)
            if request.policy.status == "unknown":
                conflicts.add("policy_unknown")
        elif hotel and request.policy.hotel_cap_cents is not None and any(
            hotel.nightly_cents[n] > request.policy.hotel_cap_cents for n in _nights(hotel)
        ):
            approval.append(plan)
            conflicts.add("policy")
        else:
            feasible.append(plan)
    status = (PlanStatus.RECOMMENDED if recommended else PlanStatus.FEASIBLE if feasible else PlanStatus.DATA_UNAVAILABLE if uncertain
              else PlanStatus.AWAITING_APPROVAL if approval else PlanStatus.INFEASIBLE)
    return PlanResult(status=status, plans=rank_plans(feasible + recommended, request, snapshot),
                      uncertain=uncertain, approval=approval, conflicts=sorted(conflicts))
