"""Live supplier normalization, scoped follow-up queries and booking checks."""
import json
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import product
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError

from .live_planner import check_live_combination, route_key, seat_comfort, select_live_plans, travel_legs
from .mcp_tools import open_mcp_tools
from .preferences import merge_preferences
from .providers import BEIJING
from .react import run_travel_query
from .schemas import BookingCheck, BookingOptions, CandidateSnapshot, HotelCandidate, RouteCandidate, TransportCandidate


RAIL = "variflight__searchTrainTickets"
AIR = "variflight__getFlightPriceByCities"
HOTEL = "flyai__search_hotels"
HOTEL_CHANGES = {"hotel_cap_cents", "policy", "reimbursement_cap_cents", "locked_ids"}
QUERY_LIMIT = 36


def _money(value) -> int | None:
    try:
        amount = Decimal(str(value)) * 100
        if amount.is_finite() and 0 <= amount == amount.to_integral_value():
            return int(amount)
    except (InvalidOperation, ValueError):
        pass
    return None


def _city(value) -> str:
    return value.removesuffix("市") if isinstance(value, str) else ""


def _tickets(name, rows, direction, origin, destination, now):
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            if name == RAIL:
                number, depart, arrive = row["trainNumber"], row["fromTimeStamp"], row["toTimeStamp"]
                start, end = row["fromStation"], row["toStation"]
                start = start if start.endswith("站") else start + "站"
                end = end if end.endswith("站") else end + "站"
                start_code, end_code = row.get("fromTccode"), row.get("toTccode")
                fares = row.get("seatLists") or []
                mode = "rail"
            else:
                if _city(row.get("depaptccity")) != origin or _city(row.get("arraptccity")) != destination:
                    continue
                if row.get("stopflag") not in (0, "0", None):
                    continue
                number, depart, arrive = row["flightno"], row["flightdeptimeplandate"], row["flightarrtimeplandate"]
                start, end = row["depaptcname"], row["arraptcname"]
                start_code, end_code = row.get("flightdepcode"), row.get("flightarrcode")
                fares = row.get("cabins") or []
                mode = "air"
            depart, arrive = (datetime.fromtimestamp(int(value), BEIJING) for value in (depart, arrive))
        except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        for fare in fares:
            if not isinstance(fare, dict):
                continue
            if name == RAIL:
                seat, fare_code, available = fare.get("seatName"), fare.get("seatName"), fare.get("ticketLeft")
                amounts = [_money(fare.get("seatPrice"))]
            else:
                seat, fare_code, available = fare.get("classname"), fare.get("cabincode"), fare.get("seatnum")
                amounts = [_money(fare.get("price")), _money(row.get("tax")), _money(row.get("oilfee"))]
            if available in (0, "0") or not seat or not fare_code or not number:
                continue
            inventory = "reported" if isinstance(available, int) and 0 < available < 99 else "unknown"
            price = sum(amount for amount in amounts if amount is not None) if amounts[0] is not None else None
            try:
                yield TransportCandidate(
                    id=str(uuid5(NAMESPACE_URL, f"{direction}|{mode}|{number}|{depart}|{start}|{end}|{fare_code}")),
                    direction=direction, mode=mode, from_location=start, to=end, depart=depart, arrive=arrive,
                    seat_class=seat, fare_code=fare_code, number=number, from_city=origin, to_city=destination,
                    cabin_class=fare.get("cabinclass") if name == AIR else None,
                    from_city_code=row.get("depcitycode") if name == AIR else None,
                    to_city_code=row.get("arrcitycode") if name == AIR else None,
                    from_code=start_code, to_code=end_code, queried_at=now, inventory=inventory, price_cents=price,
                    unknown_costs=["transport_fare_or_tax_unknown"] if None in amounts else [],
                )
            except ValidationError:
                continue


class SearchCalls:
    def __init__(self, catalog, now):
        self.catalog, self.now = catalog, now
        self.remaining = QUERY_LIMIT
        self.cache = {}

    async def call(self, tool, **parameters):
        key = tool, json.dumps(parameters, sort_keys=True)
        if key not in self.cache:
            if self.remaining <= 0:
                return None
            self.remaining -= 1
            result = await self.catalog.call(tool, parameters)
            self.cache[key] = result.get("data") if result["ok"] else None
        return self.cache[key]

    async def geocode(self, address, city):
        data = await self.call("amap__maps_geo", address=address, **({"city": city} if city else {}))
        rows = data.get("results", []) if isinstance(data, dict) else []
        for item in rows:
            if not isinstance(item, dict):
                continue
            found_city = _city(item.get("city")) or _city(item.get("province"))
            if item.get("location") and (not city or found_city == _city(city)):
                return item["location"], found_city
        return None, ""

    async def route(self, leg):
        start, first_city, end, second_city = leg
        if start == end and first_city == second_city:
            return RouteCandidate(minutes=0, cost_cents=0, uses=1, cost_kind="estimated", queried_at=self.now)
        origin, _ = await self.geocode(start, first_city)
        destination, _ = await self.geocode(end, second_city)
        if not origin or not destination:
            return None
        data = await self.call("amap__maps_direction_driving", origin=origin, destination=destination)
        if not isinstance(data, dict) or not data.get("paths"):
            return None
        try:
            path = min(data["paths"], key=lambda item: int(item["duration"]))
            seconds = int(path["duration"])
            if seconds < 0:
                return None
            return RouteCandidate(minutes=(seconds + 59) // 60, cost_cents=_money(data.get("taxi_cost")),
                                  uses=1, cost_kind="estimated", queried_at=self.now)
        except (KeyError, ValueError, TypeError):
            return None

    async def hotels(self, city, checkin, checkout, *, cap=None, keyword=None, sort=None):
        args = {"city": city, "checkin": str(checkin), "checkout": str(checkout)}
        if cap is not None:
            args["max_price_cents"] = cap
        if keyword:
            args["keywords"] = keyword
        if sort:
            args["sort"] = sort
        data = await self.call(HOTEL, **args)
        if not isinstance(data, dict):
            return []
        return [HotelCandidate.model_validate(row) for row in data.get("hotels", [])]

    async def recheck_hotel(self, hotel, city):
        fresh = await self.hotels(hotel.search_city or city, hotel.checkin, hotel.checkout, keyword=hotel.name)
        current = next((item for item in fresh if item.provider_id == hotel.provider_id), None)
        status = "changed" if current and (current.reference_price_cents, current.address) != (
            hotel.reference_price_cents, hotel.address) else "unverified"
        kind, url = "none", None
        if status != "changed":
            if (current and current.booking_url and current.booking_kind == "candidate"
                    and current.recheck_status == "verified" and current.room_id == hotel.room_id
                    and current.quote_id == hotel.quote_id and current.checkin == hotel.checkin
                    and current.checkout == hotel.checkout):
                kind, url, status = "candidate", current.booking_url, "verified"
            else:
                entry = next((item for item in (current, hotel) if item and item.booking_kind == "entry" and item.booking_url), None)
                if entry:
                    kind, url = "entry", entry.booking_url
        return BookingCheck(candidate_id=hotel.id, label=hotel.name or hotel.room, status=status,
                            booking_url=url, booking_kind=kind)

    async def flight_evidence(self, ticket):
        rows = await self.call("variflight__flightHappinessIndex", fnum=ticket.number,
                               date=str(ticket.depart.date()), dep=ticket.from_code, arr=ticket.to_code)
        if not isinstance(rows, list):
            return ticket
        matching = [row for row in rows if isinstance(row, dict) and row.get("FlightNo") == ticket.number
                    and row.get("FlightDate") == str(ticket.depart.date())
                    and row.get("FlightDepcode") == ticket.from_code and row.get("FlightArrcode") == ticket.to_code]
        if not matching:
            return ticket
        cabin = next((row for row in matching if row.get("Cabin") == ticket.cabin_class), {})
        data = ticket.model_dump(mode="json")
        arrival_rate = matching[0].get("ArrOntimeRate")
        if isinstance(arrival_rate, str) and arrival_rate.endswith("%"):
            data["punctuality_pct"] = arrival_rate.removesuffix("%")
        if cabin.get("Comfort") not in (None, ""):
            data["comfort_score"] = cabin["Comfort"]
        try:
            return TransportCandidate.model_validate(data)
        except ValidationError:
            return ticket


class LiveCandidates:
    def __init__(self, settings, client, *, open_catalog=open_mcp_tools, react=run_travel_query):
        self.settings, self.client, self.open_catalog, self.react = settings, client, open_catalog, react

    async def _transport(self, calls, request, prefs, now, *, can_search_hotel):
        _, origin = await calls.geocode(request.origin, "")
        _, home = await calls.geocode(request.return_to, "")
        destination = _city(request.destination)
        if not origin or not home or not destination:
            return []
        first, last = request.work_slots[0], request.work_slots[-1]
        caps = [cap for cap in (request.hotel_cap_cents, request.policy.hotel_cap_cents) if cap is not None]
        task = {"出发城市": origin, "目的城市": destination, "返回城市": home,
                "工作地点": request.work_address,
                "去程可出发日期": str(request.earliest_departure.date()), "最晚到会日期": str(first.start.date()),
                "回程工作结束日期": str(last.end.date()), "最晚返回日期": str(request.latest_return.date()),
                "偏好": prefs.model_dump(mode="json"), "预算分": request.budget_cents,
                "酒店参考价上限分": min(caps, default=None)}
        instruction = ('查询去程和回程交通。铁路使用出发到达城市中文名；航班报价使用城市 IATA 三字码。'
                       '先查工作当天，允许提前出发且可能需要时补查最早可出发日期。'
                       '取得交通结果后，可根据实际到达日期和工作安排查询酒店。'
                       '需估算接驳时，取实际到达站、酒店地址或工作地点查坐标，再查询驾车路线。'
                       + json.dumps(task, ensure_ascii=False))
        allowed_tools = {RAIL, AIR, "amap__maps_geo", "amap__maps_direction_driving"}
        if can_search_hotel:
            allowed_tools.add(HOTEL)
        found = await self.react(self.client, self.settings.model_name, calls.catalog, instruction, now=now,
                                 same_day=prefs.stay == "same_day", max_calls=8, allowed_tools=allowed_tools,
                                 keep_partial=True)
        calls.remaining -= len(found.observations)
        tickets = {}
        for observation in found.observations:
            rows = observation.result.get("data")
            if not observation.result.get("ok"):
                continue
            if observation.name not in (RAIL, AIR):
                calls.cache[observation.name, json.dumps(observation.arguments, sort_keys=True)] = rows
                continue
            if not isinstance(rows, list):
                continue
            for direction, start, end in (("outbound", origin, destination), ("return", destination, home)):
                if observation.name == RAIL and (_city(observation.arguments.get("from_city")),
                                                 _city(observation.arguments.get("to_city"))) != (start, end):
                    continue
                for ticket in _tickets(observation.name, rows, direction, start, end, now):
                    entry = timedelta(minutes=getattr(request.buffers, ticket.mode + "_entry"))
                    exit_time = timedelta(minutes=getattr(request.buffers, ticket.mode + "_exit"))
                    work_buffer = timedelta(minutes=request.buffers.work)
                    relevant = (max(request.earliest_departure, now) + entry <= ticket.depart
                                and ticket.arrive + exit_time + work_buffer <= first.start
                                if direction == "outbound" else last.end + entry <= ticket.depart
                                and ticket.arrive + exit_time <= request.latest_return)
                    if prefs.stay == "same_day" and ticket.depart.date() != first.start.date():
                        relevant = False
                    if relevant:
                        tickets[ticket.id] = ticket
        return list(tickets.values())

    async def search(self, request, *, previous, changed_fields, now):
        prefs = merge_preferences(request.preferences, request.trip_overrides)
        if prefs.stay == "same_day" and request.work_slots[0].start.date() != request.work_slots[-1].end.date():
            snapshot = CandidateSnapshot(snapshot_id=str(uuid5(NAMESPACE_URL, str(now))), data_kind="live",
                                         source="行程条件", queried_at=now, complete=True)
            return snapshot, select_live_plans(request, snapshot, [], {"same_day_multi_day_conflict"})
        previous_live = previous and previous.snapshot.data_kind == "live"
        hotel_only = previous_live and bool(request.locked_ids) and changed_fields <= HOTEL_CHANGES
        providers = ["amap"] if hotel_only else ["variflight", "amap"]
        if self.settings.flyai_api_key and prefs.stay != "same_day":
            providers.append("flyai")
        async with self.open_catalog(self.settings, providers) as catalog:
            calls = SearchCalls(catalog, now)
            return await self._search(calls, request, previous, previous_live, hotel_only, prefs, now,
                                      can_search_hotel="flyai" in providers)

    async def _search(self, calls, request, previous, previous_live, hotel_only, prefs, now, *, can_search_hotel):
        snapshot = CandidateSnapshot(snapshot_id=str(uuid5(NAMESPACE_URL, f"{now}|{request.origin}|{request.destination}")),
            data_kind="live", source="飞常准 Tripmatch / 高德 / FlyAI", queried_at=now, complete=True, search_limited=True)
        prior_items = [item for item in previous.snapshot.transport if item.id in request.locked_ids] if previous_live else []
        if hotel_only:
            selected = next(plan for plan in previous.result.plans if plan.id == previous.selected_plan_id)
            candidates = [ticket for ticket in previous.snapshot.transport if ticket.id in selected.transport_ids]
        else:
            candidates = await self._transport(calls, request, prefs, now, can_search_hotel=can_search_hotel)
        candidates = list({ticket.id: ticket for ticket in [*candidates, *prior_items]}.values())
        if hotel_only:
            snapshot.routes = previous.snapshot.routes.copy()
        caps = [cap for cap in (request.hotel_cap_cents, request.policy.hotel_cap_cents) if cap is not None]
        cap = min(caps, default=None)
        locked_hotel = next((hotel for hotel in previous.snapshot.hotels if hotel.id in request.locked_ids), None) if previous_live else None
        last_day = request.work_slots[-1].end.date()
        plans, conflicts, checked, missing_routes = {}, set(), set(), set()

        async def enrich(legs):
            for leg, _ in legs:
                key = route_key(leg)
                if key in missing_routes:
                    return False
                if key not in snapshot.routes:
                    route = await calls.route(leg)
                    if route is None:
                        missing_routes.add(key)
                        conflicts.add("missing_routes")
                        if calls.remaining <= 0:
                            conflicts.add("query_budget_reached")
                        return False
                    snapshot.routes[key] = route
            return True

        def rank(ticket):
            duration = ticket.arrive - ticket.depart
            price = ticket.price_cents if ticket.price_cents is not None else float("inf")
            useful_time = (request.work_slots[0].start - ticket.depart if ticket.direction == "outbound"
                           else ticket.arrive - request.work_slots[-1].end)
            priority = {"time": useful_time.total_seconds(), "comfort": -seat_comfort(ticket),
                        "reliability": ticket.arrive.timestamp()}
            return (ticket.id not in request.locked_ids, prefs.transport in ("rail", "air") and prefs.transport != ticket.mode,
                    priority.get(prefs.ranking, price), price, duration, ticket.id)

        def shortlist(direction):
            primary, other, seen = [], [], set()
            for ticket in sorted((t for t in candidates if t.direction == direction), key=rank):
                schedule = (ticket.mode, ticket.number, ticket.depart, ticket.from_location, ticket.to)
                (other if schedule in seen and ticket.id not in request.locked_ids else primary).append(ticket)
                seen.add(schedule)
            if prefs.ranking == "time" and primary and not request.locked_ids:
                # Preserve room for an unqueried local transfer in the first batch, alongside the fastest option.
                def slack(ticket):
                    if direction == "outbound":
                        buffer = request.buffers.work + getattr(request.buffers, ticket.mode + "_exit")
                        return (request.work_slots[0].start - ticket.arrive).total_seconds() / 60 - buffer
                    buffer = getattr(request.buffers, ticket.mode + "_entry")
                    return (ticket.depart - request.work_slots[-1].end).total_seconds() / 60 - buffer

                diversified = [primary[0]]
                for margin in (25, 50):
                    choice = next((ticket for ticket in primary if slack(ticket) >= margin and ticket not in diversified), None)
                    if choice:
                        diversified.append(choice)
                primary = diversified + [ticket for ticket in primary if ticket not in diversified]
            return primary + other

        outbound, returning = shortlist("outbound"), shortlist("return")
        if not outbound or not returning:
            conflicts.add("missing_transport_candidates")
        for width in (3, 6):
            stage_out, stage_back = outbound[:width], returning[:width]
            if not hotel_only and prefs.ranking in ("reliability", "comfort"):
                stage_out = [await calls.flight_evidence(t) if t.mode == "air" and t.id not in request.locked_ids
                             else t for t in stage_out]
                stage_back = [await calls.flight_evidence(t) if t.mode == "air" and t.id not in request.locked_ids
                              else t for t in stage_back]
            for out, back in product(stage_out, stage_back):
                ticket_cost = (out.price_cents or 0) + (back.price_cents or 0)
                if request.budget_hard and request.budget_cents is not None and ticket_cost > request.budget_cents:
                    conflicts.add("budget")
                    continue
                if request.reimbursement_cap_cents is not None and ticket_cost > request.reimbursement_cap_cents:
                    conflicts.add("reimbursement_cap")
                    continue
                arrival_day = (out.arrive + timedelta(minutes=getattr(request.buffers, out.mode + "_exit"))).date()
                common = travel_legs(request, out, back, None)
                if not await enrich(common[name] for name in ("depart", "back", "home")):
                    continue
                if arrival_day < last_day:
                    choices = ([locked_hotel] if locked_hotel else
                               await calls.hotels(request.destination, arrival_day, last_day, cap=cap,
                                                  sort="price_asc" if prefs.ranking == "cost" else None)
                               if can_search_hotel else [])
                    if not choices:
                        conflicts.add("missing_hotel_candidates")
                    choices = sorted((hotel for hotel in choices if cap is None or
                                      hotel.reference_price_cents is None or hotel.reference_price_cents <= cap),
                                     key=lambda hotel: (hotel.reference_price_cents is None,
                                                        hotel.reference_price_cents or 0, hotel.id))[:width]
                    if not choices and cap is not None:
                        conflicts.add("hotel_reference_cap")
                else:
                    choices = [None]
                for hotel in choices:
                    key = (out.id, back.id, hotel.id if hotel else None)
                    if key in checked:
                        continue
                    checked.add(key)
                    if not await enrich(travel_legs(request, out, back, hotel).values()):
                        continue
                    plan, conflict = check_live_combination(request, snapshot, out, back, hotel, previous)
                    if plan:
                        plans[plan.id] = plan
                        snapshot.transport = list({ticket.id: ticket for ticket in [*snapshot.transport, out, back]}.values())
                        if hotel and all(item.id != hotel.id for item in snapshot.hotels):
                            snapshot.hotels.append(hotel)
                    elif conflict:
                        conflicts.add(conflict)
            if plans or calls.remaining <= 0:
                break
        result = select_live_plans(request, snapshot, list(plans.values()), conflicts)
        tickets = {ticket.id: ticket for ticket in snapshot.transport}
        hotels = {hotel.id: hotel for hotel in snapshot.hotels}
        used_routes = {route_key(leg) for plan in result.plans
                       for leg, _ in travel_legs(request, tickets[plan.transport_ids[0]], tickets[plan.transport_ids[1]],
                                                hotels.get(plan.hotel_id)).values()}
        snapshot.routes = {key: route for key, route in snapshot.routes.items() if key in used_routes}
        snapshot.transport = [ticket for ticket in snapshot.transport if any(ticket.id in p.transport_ids for p in result.plans)]
        snapshot.hotels = [hotel for hotel in snapshot.hotels if any(hotel.id == p.hotel_id for p in result.plans)]
        return snapshot, result

    async def booking_options(self, version, plan_id, now):
        plan = next(p for p in version.result.plans if p.id == plan_id)
        tickets = {item.id: item for item in version.snapshot.transport}
        hotel = next((item for item in version.snapshot.hotels if item.id == plan.hotel_id), None)
        providers = ["variflight"] + (["flyai"] if hotel else [])
        checks = []
        async with self.open_catalog(self.settings, providers) as catalog:
            calls = SearchCalls(catalog, now)
            for ticket_id in plan.transport_ids:
                ticket = tickets[ticket_id]
                day = str(ticket.depart.date())
                if ticket.mode == "rail":
                    rows = await calls.call(RAIL, from_city=ticket.from_city, to_city=ticket.to_city, date=day)
                    name, booking_url = RAIL, "https://www.12306.cn/"
                else:
                    rows = await calls.call(AIR, dep_city=ticket.from_city_code or ticket.from_code,
                                           arr_city=ticket.to_city_code or ticket.to_code, dep_date=day)
                    name, booking_url = AIR, None
                fresh = next((item for item in _tickets(name, rows or [], ticket.direction, ticket.from_city,
                                                        ticket.to_city, now) if item.id == ticket.id), None)
                status = "unverified"
                if ticket.depart <= now or (isinstance(rows, list) and fresh is None):
                    status = "unavailable"
                elif fresh and (fresh.price_cents, fresh.unknown_costs, fresh.arrive) != (
                        ticket.price_cents, ticket.unknown_costs, ticket.arrive):
                    status = "changed"
                elif fresh and fresh.inventory == "reported" and fresh.price_cents is not None and not fresh.unknown_costs:
                    status = "verified"
                checks.append(BookingCheck(candidate_id=ticket.id, label=f"{ticket.number or ticket.seat_class} {ticket.seat_class}",
                    status=status, booking_url=booking_url if status not in ("changed", "unavailable") else None,
                    booking_kind="entry" if booking_url and status not in ("changed", "unavailable") else "none"))
            if hotel:
                checks.append(await calls.recheck_hotel(hotel, version.request.destination))
        return BookingOptions(version_id=version.version_id, plan_id=plan.id, items=checks)
