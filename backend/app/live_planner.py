"""Directed route and feasibility rules for bounded live candidate searches."""
import json
from datetime import datetime, timedelta
from itertools import pairwise
from uuid import NAMESPACE_URL, uuid5

from .preferences import merge_preferences
from .schemas import CandidateSnapshot, HotelCandidate, Plan, PlanResult, PlanStatus, TransportCandidate, TripRequest, TripVersion


def route_key(leg: tuple[str, str, str, str]) -> str:
    return json.dumps(leg, ensure_ascii=False, separators=(",", ":"))


def travel_legs(request: TripRequest, outbound: TransportCandidate, returning: TransportCandidate,
                hotel: HotelCandidate | None) -> dict[str, tuple[tuple[str, str, str, str], int]]:
    origin_city, destination, return_city = outbound.from_city or "", request.destination, returning.to_city or ""
    legs = {
        "depart": ((request.origin, origin_city, outbound.from_location, origin_city), 1),
        "back": ((request.work_address, destination, returning.from_location, destination), 1),
        "home": ((returning.to, return_city, request.return_to, return_city), 1),
    }
    if hotel:
        days = len({slot.start.date() for slot in request.work_slots})
        legs["checkin"] = ((outbound.to, destination, hotel.address, destination), 1)
        legs["work"] = ((hotel.address, destination, request.work_address, destination), days)
        if days > 1:
            legs["hotel"] = ((request.work_address, destination, hotel.address, destination), days - 1)
    else:
        legs["work"] = ((outbound.to, destination, request.work_address, destination), 1)
    return legs


def seat_comfort(ticket: TransportCandidate) -> int:
    label = ticket.seat_class
    if any(name in label for name in ("商务", "公务", "头等", "高级软卧")):
        return 3
    if any(name in label for name in ("一等", "软卧", "超级经济")):
        return 2
    return int(any(name in label for name in ("二等", "经济", "硬卧", "硬座")))


def check_live_combination(request: TripRequest, snapshot: CandidateSnapshot,
                           outbound: TransportCandidate, returning: TransportCandidate,
                           hotel: HotelCandidate | None, previous: TripVersion | None) -> tuple[Plan | None, str | None]:
    legs = travel_legs(request, outbound, returning, hotel)
    routes = {name: snapshot.routes.get(route_key(leg)) for name, (leg, _) in legs.items()}
    if any(route is None for route in routes.values()):
        return None, "missing_routes"
    selected = {item.id: item for item in (outbound, returning, hotel) if item}
    if request.locked_ids:
        old_plan = next((p for p in previous.result.plans if p.id == previous.selected_plan_id), None) if previous else None
        allowed = set([*old_plan.transport_ids, old_plan.hotel_id]) if old_plan else set()
        old_items = {item.id: item for item in [*previous.snapshot.transport, *previous.snapshot.hotels]} if previous else {}
        if any(item_id not in allowed or item_id not in selected or selected[item_id] != old_items.get(item_id)
               for item_id in request.locked_ids):
            return None, "locked_content"
    slots, buffers = request.work_slots, request.buffers
    delta = lambda name: timedelta(minutes=routes[name].minutes)
    buffer = lambda ticket, suffix: timedelta(minutes=getattr(buffers, f"{ticket.mode}_{suffix}"))
    arrival = outbound.arrive + buffer(outbound, "exit")
    depart_home = outbound.depart - buffer(outbound, "entry") - delta("depart")
    back_entry = returning.depart - buffer(returning, "entry")
    home = returning.arrive + buffer(returning, "exit") + delta("home")
    if depart_home < request.earliest_departure:
        return None, "departure_buffer"
    if slots[-1].end + delta("back") > back_entry:
        return None, "return_buffer"
    if home > request.latest_return:
        return None, "latest_return"
    if merge_preferences(request.preferences, request.trip_overrides).stay == "same_day" and (
            hotel or depart_home.date() != slots[0].start.date() or home.date() != slots[0].start.date()):
        return None, "same_day"
    work_buffer = timedelta(minutes=buffers.work)
    hotel_unknown = []
    if hotel:
        if hotel.checkin != arrival.date() or hotel.checkout != slots[-1].end.date():
            return None, "hotel_dates"
        ready = arrival + delta("checkin")
        if hotel.checkin_from:
            ready = max(ready, datetime.combine(hotel.checkin, hotel.checkin_from, tzinfo=arrival.tzinfo))
        if ready.date() != hotel.checkin:
            return None, "hotel_checkin"
        if "hotel" in routes and any(a.end + delta("hotel") + delta("work") + work_buffer > b.start
                                    for a, b in pairwise(slots) if a.end.date() != b.start.date()):
            return None, "work_buffer"
        hotel_unknown = ["hotel_reception_times_unknown"] if not (hotel.checkin_from and hotel.checkout_by) else []
        if hotel.checkout_by and datetime.combine(hotel.checkout, hotel.checkout_by, tzinfo=arrival.tzinfo) < ready:
            return None, "hotel_checkout"
        arrival = ready
    elif arrival.date() < slots[-1].end.date():
        return None, "missing_hotel_candidates"
    margin = slots[0].start - arrival - delta("work") - work_buffer
    if margin < timedelta(0):
        return None, "work_buffer"

    unknown = set([*outbound.unknown_costs, *returning.unknown_costs])
    prices = [outbound.price_cents, returning.price_cents]
    if hotel:
        nights = [hotel.nightly_cents.get(hotel.checkin + timedelta(days=day))
                  for day in range((hotel.checkout - hotel.checkin).days)]
        verified_price = hotel.price_kind == "quoted" and hotel.tax_included is True
        if verified_price:
            prices.extend([hotel.stay_total_cents] if hotel.stay_total_cents is not None else nights)
        else:
            unknown.add("hotel_final_price_unknown")
        unknown.update(hotel.unknown_costs)
        if not verified_price or None in nights:
            unknown.add("hotel_nightly_price_unknown")
        caps = (request.hotel_cap_cents, request.policy.hotel_cap_cents)
        limit = min((cap for cap in caps if cap is not None), default=None)
        if limit is not None:
            if verified_price and any(price is not None and price > limit for price in nights):
                return None, "hotel_cap"
            if not verified_price and hotel.reference_price_cents is not None and hotel.reference_price_cents > limit:
                return None, "hotel_reference_cap"
    for name, (_, uses) in legs.items():
        fare = routes[name].cost_cents
        if fare is None:
            unknown.add("ground_transport_cost_unknown")
        prices.append(fare * uses if fare is not None else None)
    if None in prices:
        unknown.add("missing_price")
    known = sum(price for price in prices if price is not None)
    if request.budget_hard and request.budget_cents is not None and known > request.budget_cents:
        return None, "budget"
    if request.reimbursement_cap_cents is not None and known > request.reimbursement_cap_cents:
        return None, "reimbursement_cap"

    warnings = []
    if unknown:
        warnings.append("完整费用待核实；已知小计仅包含有明确金额的项目。")
    if unknown and (request.budget_hard or request.reimbursement_cap_cents is not None):
        warnings.append("完整费用待核实，预算和报销限额尚未确认满足。")
    if hotel and hotel.price_kind == "reference":
        warnings.append("酒店为参考价，逐晚含税价、房型和库存以飞猪页面为准。")
    if hotel_unknown:
        warnings.append("酒店可入住及退房时间待核实。")
    if request.policy.status == "unknown":
        warnings.append("差旅政策待核对。")
    rates = (outbound.punctuality_pct, returning.punctuality_pct)
    reported_rate = min(rates) if all(rate is not None for rate in rates) else None
    if reported_rate is None and merge_preferences(request.preferences, request.trip_overrides).ranking == "reliability":
        warnings.append("供应商准点率缺失时按到会余量排序。")
    trip_time = (slots[0].start - depart_home) + (home - slots[-1].end)
    plan_id = str(uuid5(NAMESPACE_URL, "|".join((outbound.id, returning.id, hotel.id if hotel else "-"))))
    plan = Plan(id=plan_id,
                transport_ids=[outbound.id, returning.id], hotel_id=hotel.id if hotel else None,
                known_subtotal_cents=known, total_cents=None if unknown else known, unknown_costs=sorted(unknown),
                arrival_home=home, door_minutes=int(trip_time.total_seconds() // 60),
                commute_minutes=routes["work"].minutes, arrival_margin_minutes=int(margin.total_seconds() // 60),
                punctuality_pct=reported_rate, warnings=warnings)
    return plan, None


def select_live_plans(request: TripRequest, snapshot: CandidateSnapshot, plans: list[Plan], conflicts: set[str]) -> PlanResult:
    if not plans:
        labels = {"budget": "已知费用超过预算", "reimbursement_cap": "已知费用超过报销上限",
                  "hotel_reference_cap": "酒店参考价筛选无匹配", "hotel_cap": "逐晚酒店报价超过上限",
                  "departure_buffer": "出发接驳或进站时间不足", "work_buffer": "到会缓冲不足",
                  "return_buffer": "返程接驳或进站时间不足", "latest_return": "预计返回超过最晚时间",
                  "missing_routes": "部分接驳数据缺失", "missing_transport_candidates": "去程或返程候选不足",
                  "missing_hotel_candidates": "未查到匹配住宿", "locked_content": "本次候选无法保留已锁定项目",
                  "query_budget_reached": "已达到查询上限", "same_day_multi_day_conflict": "当天往返与多日工作冲突"}
        reasons = "、".join(labels[code] for code in sorted(conflicts) if code in labels)
        return PlanResult(status=PlanStatus.DATA_UNAVAILABLE, conflicts=sorted(conflicts),
                          explanation="本次查询未找到满足条件的方案。" + (f"查询中遇到：{reasons}。" if reasons else ""))
    prefs = merge_preferences(request.preferences, request.trip_overrides)
    tickets = {ticket.id: ticket for ticket in snapshot.transport}
    hotels = {hotel.id: hotel for hotel in snapshot.hotels}

    def price(plan):
        hotel = hotels.get(plan.hotel_id)
        return plan.total_cents if plan.total_cents is not None else plan.known_subtotal_cents + (
            (hotel.reference_price_cents or 0) if hotel else 0)

    def comfort(plan):
        return sum(seat_comfort(tickets[key]) for key in plan.transport_ids)

    def comfort_order(plan):
        scores = [tickets[key].comfort_score for key in plan.transport_ids]
        return (any(score is None for score in scores), -sum(score or 0 for score in scores), -comfort(plan))

    def reliability(plan):
        return (plan.punctuality_pct is None, -(plan.punctuality_pct or 0), -(plan.arrival_margin_minutes or 0))

    def cost_order(plan):
        return (plan.total_cents is None, price(plan))

    criteria = {"cost": cost_order, "time": lambda plan: plan.door_minutes,
                "commute": lambda plan: plan.commute_minutes, "comfort": comfort_order,
                "reliability": reliability}
    key = criteria.get(prefs.ranking, cost_order)
    ordered = sorted(plans, key=lambda plan: (
        sum(tickets[ticket].mode != prefs.transport for ticket in plan.transport_ids)
        if prefs.transport in ("air", "rail") else 0, key(plan), price(plan), plan.id))
    selected = [ordered[0]]
    for plan in ordered[1:]:
        if all(abs(price(plan) - price(old)) >= 3000 or abs(plan.door_minutes - old.door_minutes) >= 15
               or comfort(plan) != comfort(old) or plan.hotel_id != old.hotel_id
               or plan.punctuality_pct != old.punctuality_pct for old in selected):
            selected.append(plan)
            if len(selected) == 3:
                break
    status = PlanStatus.RECOMMENDED if any(plan.warnings for plan in selected) else PlanStatus.FEASIBLE
    return PlanResult(status=status, plans=selected, conflicts=sorted(conflicts),
                      explanation=f"本次查询精选 {len(selected)} 个方案。请核对各方案的费用、余量和待核实事项。")
