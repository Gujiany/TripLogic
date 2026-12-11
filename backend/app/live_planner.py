"""Directed route and feasibility rules for bounded live candidate searches."""
import json
from datetime import datetime, timedelta
from itertools import groupby, pairwise
from uuid import NAMESPACE_URL, uuid5

from .preferences import merge_preferences
from .schemas import (Buffers, CandidateSnapshot, HotelCandidate, ItineraryStep, Plan, PlanResult, PlanStatus,
                      TransportCandidate, TripRequest, TripVersion)


def route_key(leg: tuple[str, str, str, str]) -> str:
    return json.dumps(leg, ensure_ascii=False, separators=(",", ":"))


def stay_dates(request, outbound, returning):
    first, last = request.work_slots[0].start.date(), request.work_slots[-1].end.date()
    arrival = outbound.arrive + timedelta(minutes=getattr(request.buffers, f"{outbound.mode}_exit"))
    return min(arrival.date(), first), max(last, returning.depart.date())


def _stay_after_work(request, hotel):
    return hotel is not None and hotel.checkin == request.work_slots[-1].end.date()


def travel_legs(request: TripRequest, outbound: TransportCandidate, returning: TransportCandidate,
                hotel: HotelCandidate | None) -> dict[str, tuple[tuple[str, str, str, str], int]]:
    origin_city, destination, return_city = outbound.from_city or "", request.destination, returning.to_city or ""
    legs = {
        "depart": ((request.origin, origin_city, outbound.from_location, origin_city), 1),
        "back": ((request.work_address, destination, returning.from_location, destination), 1),
        "home": ((returning.to, return_city, request.return_to, return_city), 1),
    }
    if _stay_after_work(request, hotel):
        legs["work"] = ((outbound.to, destination, request.work_address, destination), 1)
        legs["checkin"] = ((request.work_address, destination, hotel.address, destination), 1)
        legs["back"] = ((hotel.address, destination, returning.from_location, destination), 1)
    elif hotel:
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


def door_times(ticket: TransportCandidate, buffers: Buffers, before: int, after: int) -> tuple[datetime, datetime]:
    entry = timedelta(minutes=getattr(buffers, f"{ticket.mode}_entry") + before)
    exit_time = timedelta(minutes=getattr(buffers, f"{ticket.mode}_exit") + after)
    return ticket.depart - entry, ticket.arrive + exit_time


def _build_itinerary(request, outbound, returning, hotel, legs, routes, depart_home, leave_work):
    steps = []
    buffers = request.buffers
    work_buffer = timedelta(minutes=buffers.work)

    def add(kind, title, start, end, **references):
        if end > start:
            steps.append(ItineraryStep(kind=kind, title=title, start=start, end=end, **references))

    def transfer(name, start):
        leg, _ = legs[name]
        end = start + timedelta(minutes=routes[name].minutes)
        add("transfer", f"{leg[0]} → {leg[2]}", start, end, transfer_key=route_key(leg))
        return end

    def main_transport(ticket, reached_station):
        station_type = "站" if ticket.mode == "rail" else "机场"
        add("buffer", f"进{station_type}预留", reached_station, ticket.depart)
        add("transport", f"{ticket.from_location} → {ticket.to}", ticket.depart, ticket.arrive, transport_id=ticket.id)
        exit_at = ticket.arrive + timedelta(minutes=getattr(buffers, f"{ticket.mode}_exit"))
        add("buffer", f"出{station_type}预留", ticket.arrive, exit_at)
        return exit_at

    def check_in(start):
        reached = transfer("checkin", start)
        if not hotel.checkin_from:
            return reached
        ready = max(reached, datetime.combine(hotel.checkin, hotel.checkin_from, tzinfo=reached.tzinfo))
        add("buffer", "等候酒店入住", reached, ready)
        return ready

    arrival = main_transport(outbound, transfer("depart", depart_home))
    after_work = _stay_after_work(request, hotel)
    hotel_arrival = check_in(arrival) if hotel and not after_work else arrival
    for index, (day, day_slots) in enumerate(groupby(request.work_slots, key=lambda slot: slot.start.date())):
        slots = list(day_slots)
        if index:
            hotel_arrival = transfer("hotel", previous_end)
        if hotel and not after_work:
            leave_hotel = slots[0].start - work_buffer - timedelta(minutes=routes["work"].minutes)
            add("stay", hotel.name or "住宿", hotel_arrival, leave_hotel)
            arrival = leave_hotel
        reached_work = transfer("work", arrival)
        add("buffer", "到会预留", reached_work, reached_work + work_buffer)
        for slot in slots:
            add("work", request.work_address, slot.start, slot.end)
        previous_end = slots[-1].end
    if after_work:
        hotel_arrival = check_in(previous_end)
        add("stay", hotel.name or "住宿", hotel_arrival, leave_work)
    transfer("home", main_transport(returning, transfer("back", leave_work)))
    return steps


def journey_key(plan: Plan, tickets: dict[str, TransportCandidate]):
    return tuple((t.mode, t.number, t.from_location, t.to, t.depart, t.arrive)
                 for t in (tickets[key] for key in plan.transport_ids)), plan.hotel_id


def _summarize_itinerary(request, outbound, returning, hotel, itinerary, depart_home, home) -> str:
    def when(value):
        time = value.strftime("%H:%M")
        return time if value.date() == depart_home.date() else f"{value.month}月{value.day}日 {time}"

    meeting_index = next(index for index, step in enumerate(itinerary) if step.kind == "work")
    meeting = itinerary[meeting_index]
    preceding = itinerary[meeting_index - 1]
    reached_work = preceding.start if preceding.kind == "buffer" and preceding.title == "到会预留" else preceding.end
    outbound_name = outbound.number or ("高铁" if outbound.mode == "rail" else "航班")
    return_name = returning.number or ("高铁" if returning.mode == "rail" else "航班")
    after_work = _stay_after_work(request, hotel)
    staying = f"抵达后在{hotel.name or hotel.address}住宿。" if hotel and not after_work else ""
    after_meeting = f"会后在{hotel.name or hotel.address}住宿。" if after_work else ""
    remaining_work = "后续工作安排见时间线。" if len(request.work_slots) > 1 else ""
    return (f"{when(depart_home)} 从{request.origin}出门，{when(outbound.depart)} 在{outbound.from_location}乘坐 {outbound_name}，"
            f"{when(outbound.arrive)} 到{outbound.to}。{staying}预计 {when(reached_work)} 到会场，"
            f"{when(meeting.start)}–{when(meeting.end)} 开会。{remaining_work}{after_meeting}"
            f"{when(returning.depart)} 从{returning.from_location}乘坐 {return_name} 返程，"
            f"预计 {when(home)} 抵达{request.return_to}。")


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
    depart_home, arrival = door_times(outbound, buffers, routes["depart"].minutes, 0)
    leave_work, home = door_times(returning, buffers, routes["back"].minutes, routes["home"].minutes)
    if depart_home < request.earliest_departure:
        return None, "departure_buffer"
    if slots[-1].end > leave_work:
        return None, "return_buffer"
    if home > request.latest_return:
        return None, "latest_return"
    if merge_preferences(request.preferences, request.trip_overrides).stay == "same_day" and (
            hotel or depart_home.date() != slots[0].start.date() or home.date() != slots[0].start.date()):
        return None, "same_day"
    work_buffer = timedelta(minutes=buffers.work)
    hotel_unknown = []
    if hotel:
        after_work = _stay_after_work(request, hotel)
        checkin, checkout = stay_dates(request, outbound, returning)
        if (hotel.checkin, hotel.checkout) != (checkin, checkout):
            return None, "hotel_dates"
        if not after_work and returning.depart.date() > slots[-1].end.date():
            return None, "hotel_dates"
        ready = (slots[-1].end if after_work else arrival) + delta("checkin")
        if hotel.checkin_from:
            ready = max(ready, datetime.combine(hotel.checkin, hotel.checkin_from, tzinfo=arrival.tzinfo))
        if ready.date() != hotel.checkin:
            return None, "hotel_checkin"
        if "hotel" in routes and any(a.end + delta("hotel") + delta("work") + work_buffer > b.start
                                    for a, b in pairwise(slots) if a.end.date() != b.start.date()):
            return None, "work_buffer"
        hotel_unknown = ["hotel_reception_times_unknown"] if not (hotel.checkin_from and hotel.checkout_by) else []
        if after_work:
            if hotel.checkout_by:
                leave_work = min(leave_work, datetime.combine(hotel.checkout, hotel.checkout_by, tzinfo=arrival.tzinfo))
            if ready >= leave_work:
                return None, "hotel_checkout"
        else:
            if hotel.checkout_by and datetime.combine(hotel.checkout, hotel.checkout_by, tzinfo=arrival.tzinfo) < ready:
                return None, "hotel_checkout"
            arrival = ready
    elif arrival.date() < slots[-1].end.date() or returning.depart.date() > slots[-1].end.date():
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
    if any(route.mode == "transit" or (route.other_mode and route.other_mode.mode == "transit")
           for route in routes.values()):
        warnings.append("公交耗时为查询时估算，清晨或夜间请核实首末班车及该时段耗时。")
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
    itinerary = _build_itinerary(request, outbound, returning, hotel, legs, routes, depart_home, leave_work)
    plan = Plan(id=plan_id,
                transport_ids=[outbound.id, returning.id], hotel_id=hotel.id if hotel else None,
                known_subtotal_cents=known, total_cents=None if unknown else known, unknown_costs=sorted(unknown),
                arrival_home=home, door_minutes=int(trip_time.total_seconds() // 60),
                commute_minutes=routes["work"].minutes, arrival_margin_minutes=int(margin.total_seconds() // 60),
                punctuality_pct=reported_rate, warnings=warnings,
                transfer_keys=[route_key(leg) for leg, _ in legs.values()],
                itinerary=itinerary,
                summary=_summarize_itinerary(request, outbound, returning, hotel, itinerary, depart_home, home))
    return plan, None


def select_live_plans(request: TripRequest, snapshot: CandidateSnapshot, plans: list[Plan], conflicts: set[str]) -> PlanResult:
    if not plans:
        labels = {"budget": "已知费用超过预算", "reimbursement_cap": "已知费用超过报销上限",
                  "hotel_reference_cap": "酒店参考价筛选无匹配", "hotel_cap": "逐晚酒店报价超过上限",
                  "departure_buffer": "部分交通候选需早于设定时间离开出发地点",
                  "work_buffer": "到会缓冲不足", "return_buffer": "会议结束后到站或进站时间不足",
                  "latest_return": "计入到站后的接驳后，预计抵达返回地点超时",
                  "missing_routes": "部分接驳数据缺失", "missing_transport_candidates": "去程或返程候选不足",
                  "missing_hotel_candidates": "未查到匹配住宿", "locked_content": "本次候选无法保留已锁定项目",
                  "amap_rate_limited": "高德接驳查询受限，部分路线暂未核实",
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
        if all(journey_key(plan, tickets) != journey_key(old, tickets)
               or plan.punctuality_pct != old.punctuality_pct for old in selected):
            selected.append(plan)
            if len(selected) == 3:
                break
    status = PlanStatus.RECOMMENDED if any(plan.warnings for plan in selected) else PlanStatus.FEASIBLE
    return PlanResult(status=status, plans=selected, conflicts=sorted(conflicts),
                      explanation=f"本次查询精选 {len(selected)} 个方案。请核对各方案的费用、余量和待核实事项。")
