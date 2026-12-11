"""Live supplier normalization, scoped follow-up queries and booking checks."""
import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from itertools import product
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError

from .live_planner import check_live_combination, door_times, journey_key, route_key, seat_comfort, select_live_plans, stay_dates, travel_legs
from .mcp_tools import MCPSetupError, open_mcp_tools
from .preferences import merge_preferences
from .providers import BEIJING
from .react import MAX_COMPARISON_RELAXATION, MAX_TIME_RELAXATION, ReActError, run_travel_query
from .schemas import (BookingCheck, BookingOptions, CandidateSnapshot, HotelCandidate, MapPlace, PlaceLookup, RouteCandidate,
                      TimeAlternative, TimeWindowChange, TransferEstimate, TransportCandidate)


RAIL = "variflight__searchTrainTickets"
AIR = "variflight__getFlightPriceByCities"
HOTEL = "flyai__search_hotels"
DRIVING = "amap__maps_direction_driving"
TRANSIT = "amap__maps_direction_transit_integrated"
PLACE_SEARCH = "amap__maps_text_search"
PLACE_DETAIL = "amap__maps_search_detail"
HOTEL_CHANGES = {"hotel_cap_cents", "policy", "reimbursement_cap_cents", "locked_ids"}
QUERY_LIMIT = 36
SAME_DAY_FALLBACK_CALLS = 20
OVERNIGHT_FALLBACK_CALLS = 24
FALLBACK_CONFLICTS = {"missing_transport_candidates", "missing_routes", "departure_buffer", "latest_return",
                      "return_buffer", "work_buffer", "same_day", "query_budget_reached", "same_day_multi_day_conflict"}
ROUTE_FAILURE_LABELS = {
    "address_not_matched": "未匹配到所属城市的地址坐标",
    "address_ambiguous": "匹配到多个地点，请确认具体校区或入口",
    "place_city_mismatch": "已选地点与本次行程的城市不一致",
    "route_unavailable": "高德未提供有效接驳路线",
    "amap_rate_limited": "高德查询频率受限",
    "tool_timeout": "高德查询超时",
    "tool_transport_error": "高德连接失败",
    "query_budget_reached": "本轮供应商调用预算已用完",
}
TIME_WINDOW_FIELDS = {"depart_earlier_minutes": ("earliest_departure", -1, "departure_buffer"),
                      "return_later_minutes": ("latest_return", 1, "latest_return")}


@lru_cache(maxsize=1)
def _planning_skill() -> str:
    return (Path(__file__).parent / "skills" / "trip_planning" / "SKILL.md").read_text(encoding="utf-8")


def _time_comparison_changes(request, adjusted, snapshot, plan):
    transport = {ticket.id: ticket for ticket in snapshot.transport}
    out, back = (transport[key] for key in plan.transport_ids)
    leg, _ = travel_legs(request, out, back, None)["depart"]
    leave, _ = door_times(out, request.buffers, snapshot.routes[route_key(leg)].minutes, 0)
    arrive = plan.arrival_home
    changes = []
    if leave < request.earliest_departure:
        start = max(adjusted.earliest_departure, leave.replace(second=0, microsecond=0))
        changes.append(TimeWindowChange(field="earliest_departure", before=request.earliest_departure, after=start))
    if arrive > request.latest_return:
        rounded = arrive.replace(second=0, microsecond=0)
        if rounded < arrive:
            rounded += timedelta(minutes=1)
        end = min(adjusted.latest_return, rounded)
        changes.append(TimeWindowChange(field="latest_return", before=request.latest_return, after=end))
    return changes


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


def _window_candidates(tickets, request, prefs, now):
    first, last = request.work_slots[0], request.work_slots[-1]
    work_buffer = timedelta(minutes=request.buffers.work)
    eligible, blocked = [], Counter()
    for ticket in tickets:
        if prefs.stay == "same_day" and ticket.depart.date() != first.start.date():
            continue
        entry = timedelta(minutes=getattr(request.buffers, ticket.mode + "_entry"))
        exit_time = timedelta(minutes=getattr(request.buffers, ticket.mode + "_exit"))
        if ticket.direction == "outbound":
            latest_start = ticket.depart - entry
            if latest_start < now or ticket.arrive + exit_time + work_buffer > first.start:
                continue
            if latest_start < request.earliest_departure:
                blocked["earliest_departure"] += 1
                continue
        else:
            if last.end + entry > ticket.depart:
                continue
            if ticket.arrive + exit_time > request.latest_return:
                blocked["latest_return"] += 1
                continue
        eligible.append(ticket)
    return eligible, blocked


class SearchCalls:
    def __init__(self, catalog, now):
        self.catalog, self.now = catalog, now
        self.remaining = QUERY_LIMIT
        self.cache = {}
        self.rate_limited = set()
        self.slow_routes = set()
        self.rail_stations = set()
        self.place_ids = {}
        self.hotel_catalog = catalog

    async def call_supplier(self, tool, parameters):
        key = tool, json.dumps(parameters, sort_keys=True)
        if key not in self.cache:
            if self.remaining <= 0:
                return {"ok": False, "error": "query_budget_reached"}
            self.remaining -= 1
            supplier = self.hotel_catalog if tool == HOTEL else self.catalog
            result = await supplier.call(tool, parameters)
            if result.get("error") == "amap_rate_limited":
                self.rate_limited.add(key)
                if self.remaining > 0:
                    await asyncio.sleep(1)
                    self.remaining -= 1
                    result = await supplier.call(tool, parameters)
            if not result["ok"]:
                return result
            self.rate_limited.discard(key)
            self.cache[key] = result
        return self.cache[key]

    async def call(self, tool, **parameters):
        return (await self.call_supplier(tool, parameters)).get("data")

    async def geocode(self, address, city, *, city_only=False):
        if place_id := self.place_ids.get(address):
            result = await self.call_supplier(PLACE_DETAIL, {"id": place_id})
            if not result["ok"]:
                return None, "", {"error": result["error"]}
            data = result.get("data")
            if not isinstance(data, dict) or data.get("id") != place_id:
                return None, "", {"error": "address_not_matched"}
            location, found = data.get("location"), _city(data.get("city"))
            if not isinstance(location, str) or not location or not found:
                return None, "", {"error": "address_not_matched"}
            if city and found != _city(city):
                return None, "", {"error": "place_city_mismatch"}
            return location, found, None
        args = {"address": address, **({"city": city} if city else {})}
        result = await self.call_supplier("amap__maps_geo", args)
        if not result["ok"]:
            return None, "", {"error": result["error"]}
        data = result.get("data")
        rows = data.get("results") if isinstance(data, dict) else None
        matches = []
        for item in rows if isinstance(rows, list) else ():
            if not isinstance(item, dict):
                continue
            found_city = _city(item.get("city")) or _city(item.get("province"))
            if isinstance(item.get("location"), str) and item["location"] and found_city and (not city or found_city == _city(city)):
                matches.append((item, found_city))
        if city_only:
            named = [(item, found) for item, found in matches if found in address]
            cities = {found for _, found in named or matches}
            if len(cities) == 1:
                return None, cities.pop(), None
            return None, "", {"error": "address_ambiguous" if cities else "address_not_matched"}
        matches = [(item, found) for item, found in matches if item.get("level") not in ("省", "市", "区县")]
        named = [(item, found) for item, found in matches
                 if isinstance(item.get("district"), str) and item["district"] and item["district"] in address]
        by_location = {item["location"]: (item, found) for item, found in named or matches}
        if len(by_location) > 1 and (address, _city(city)) in self.rail_stations:
            # A rail supplier's station can share its name with a local bus stop.
            station_pois = {location: item for location, item in by_location.items()
                            if item[0].get("level") in ("兴趣点", "门牌号")}
            if len(station_pois) == 1:
                by_location = station_pois
        if len(by_location) == 1:
            location, (_, found_city) = next(iter(by_location.items()))
            return location, found_city, None
        return None, "", {"error": "address_ambiguous" if by_location else "address_not_matched"}

    async def route(self, leg, preference=None):
        start, first_city, end, second_city = leg
        if start == end and first_city == second_city:
            return RouteCandidate(minutes=0, cost_cents=0, uses=1, cost_kind="estimated", queried_at=self.now), None
        origin, _, problem = await self.geocode(start, first_city)
        if problem:
            return None, {**problem, "address": start}
        destination, _, problem = await self.geocode(end, second_city)
        if problem:
            return None, {**problem, "address": end}

        params = {"origin": origin, "destination": destination}
        tools = {"driving": (DRIVING, params), "transit": (TRANSIT, {**params, "city": first_city, "cityd": second_city})}

        async def estimate(mode):
            tool, arguments = tools[mode]
            result = await self.call_supplier(tool, arguments)
            if not result["ok"]:
                return None, result["error"]
            data = result.get("data")
            rows = data.get("paths" if mode == "driving" else "transits") if isinstance(data, dict) else None
            choices = [(int(row["duration"]), row) for row in rows if isinstance(row, dict)
                       and str(row.get("duration")).isdigit()] if isinstance(rows, list) else []
            if not choices:
                return None, "route_unavailable"
            seconds, row = min(choices, key=lambda choice: choice[0])
            cost = data.get("taxi_cost") if mode == "driving" else row.get("cost")
            return TransferEstimate(mode=mode, minutes=(seconds + 59) // 60, cost_cents=_money(cost)), None

        primary = "transit" if preference in {"transit", "transit_only"} else "driving"
        secondary = "driving" if primary == "transit" else "transit"
        chosen, error = await estimate(primary)
        other = None
        tool, arguments = tools[secondary]
        common_failure = error in {"amap_rate_limited", "tool_transport_error", "query_budget_reached"}
        secondary_cached = (tool, json.dumps(arguments, sort_keys=True)) in self.cache
        compare = not common_failure and (not chosen or preference == "compare" or route_key(leg) in self.slow_routes)
        if preference not in {"transit_only", "driving_only"} and (secondary_cached or compare):
            other, _ = await estimate(secondary)
        if other and (not chosen or (preference != "transit" or route_key(leg) in self.slow_routes)
                      and other.minutes < chosen.minutes):
            chosen, other = other, chosen
        if not chosen:
            return None, {"error": error}
        if other and preference != "compare" and abs(other.minutes - chosen.minutes) < 10 and (
                other.cost_cents is None or chosen.cost_cents is None or abs(other.cost_cents - chosen.cost_cents) < 500):
            other = None
        return RouteCandidate(**chosen.model_dump(), other_mode=other, uses=1, cost_kind="estimated", queried_at=self.now), None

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

    async def search_places(self, query: PlaceLookup) -> list[MapPlace]:
        args = {"keywords": query.keyword.strip()}
        if query.city:
            args.update(city=query.city.strip(), citylimit=True)
        async with self.open_catalog(self.settings, ("amap",)) as catalog:
            result = await catalog.call(PLACE_SEARCH, args)
        data = result.get("data")
        if not result.get("ok") or not isinstance(data, dict) or not isinstance(data.get("pois"), list):
            raise MCPSetupError("place_search_failed")
        places = {}
        for row in data["pois"]:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"].strip():
                continue
            name = row["name"].strip()
            address = row["address"].strip() if isinstance(row.get("address"), str) else ""
            try:
                place = MapPlace(id=row.get("id"), name=name, address=address, label=f"{name} · {address}" if address else name)
            except ValidationError:
                continue
            places.setdefault(place.id, place)
            if len(places) == 8:
                break
        return list(places.values())

    async def _complete_itinerary(self, calls, request, previous, prefs, now, *, tickets, cities,
                                  can_search_hotel, on_progress, main_transport):
        origin, destination, home = cities
        first = request.work_slots[0].start.replace(hour=0, minute=0, second=0, microsecond=0)
        last = request.work_slots[-1].end.replace(hour=0, minute=0, second=0, microsecond=0)
        end_of_day = timedelta(hours=23, minutes=59)
        night = timedelta(days=1)

        def coverage(items):
            return len({ticket.direction for ticket in items})

        async def option(out_day, back_day, *, overnight):
            if out_day.date() < now.date() and not any(
                    ticket.depart.date() == out_day.date() for ticket in tickets.values()):
                return None
            stay = "overnight_allowed" if overnight else "same_day"
            adjusted = request.model_copy(update={
                "earliest_departure": max(now, out_day), "latest_return": back_day + end_of_day,
                "trip_overrides": request.trip_overrides.model_copy(update={"stay": stay}),
            })
            planning_prefs = prefs.model_copy(update={"stay": stay})
            pool = {ticket.id: ticket for ticket in tickets.values()
                    if ticket.depart.date() == (out_day if ticket.direction == "outbound" else back_day).date()}
            for direction, start, end, day in (("outbound", origin, destination, out_day),
                                               ("return", destination, home, back_day)):
                rows = await calls.call(RAIL, from_city=start, to_city=end, date=str(day.date()))
                if isinstance(rows, list):
                    for ticket in _tickets(RAIL, rows, direction, start, end, now):
                        if ticket.depart.date() == day.date():
                            pool[ticket.id] = ticket
            candidates, _ = _window_candidates(pool.values(), adjusted, planning_prefs, now)
            snapshot, result = await self._search(calls, adjusted, previous, False, planning_prefs, now,
                candidates=candidates, can_search_hotel=overnight, on_progress=on_progress,
                missing_legs={}, comparison_against=request)
            if not result.plans:
                if coverage(result.main_transport) > coverage(main_transport):
                    main_transport[:] = result.main_transport
                return None
            changes = _time_comparison_changes(request, adjusted, snapshot, result.plans[0])
            return snapshot, result, changes, stay if overnight else None

        if first == last:
            calls.remaining += SAME_DAY_FALLBACK_CALLS
            if on_progress:
                on_progress("checking_time_alternative")
            same_day = await option(first, last, overnight=False)
            if same_day:
                return same_day
        if not self.settings.flyai_api_key:
            return None

        dates = [(first - night, last), (first, last + night)] if first == last else [(first, last), (first - night, last)]
        if on_progress:
            on_progress("checking_overnight_alternative")

        async def overnight_options():
            options = []
            for out_day, back_day in dates:
                calls.remaining += OVERNIGHT_FALLBACK_CALLS
                candidate = await option(out_day, back_day, overnight=True)
                if candidate:
                    options.append(candidate)
            if options:
                return min(options, key=lambda candidate: (
                    len(candidate[2]), sum(abs((change.after - change.before).total_seconds()) for change in candidate[2]),
                    candidate[1].plans[0].known_subtotal_cents))
            return None

        if can_search_hotel:
            return await overnight_options()
        try:
            async with self.open_catalog(self.settings, ("flyai",)) as catalog:
                calls.hotel_catalog = catalog
                try:
                    return await overnight_options()
                finally:
                    calls.hotel_catalog = calls.catalog
        except (MCPSetupError, ExceptionGroup, TimeoutError):
            return None

    async def _plan_trip(self, calls, request, previous, prefs, now, *, can_search_hotel, on_progress,
                         relaxable_time_fields):
        async def evaluate(conditions, candidates, missing_legs, *, comparison_against=None, slow_legs=None):
            return await self._search(calls, conditions, previous, False, prefs, now, candidates=candidates,
                                      can_search_hotel=can_search_hotel, on_progress=on_progress,
                                      missing_legs=missing_legs, comparison_against=comparison_against, slow_legs=slow_legs)

        _, origin, _ = await calls.geocode(request.origin, "", city_only=True)
        _, home, _ = await calls.geocode(request.return_to, "", city_only=True)
        destination = _city(request.destination)
        if not origin or not home or not destination:
            return await evaluate(request, [], {})
        first, last = request.work_slots[0], request.work_slots[-1]
        caps = [cap for cap in (request.hotel_cap_cents, request.policy.hotel_cap_cents) if cap is not None]
        task = {"出发城市": origin, "目的城市": destination, "返回城市": home,
                "工作地点": request.work_address,
                "去程可出发日期": str(request.earliest_departure.date()), "最晚到会日期": str(first.start.date()),
                "回程工作结束日期": str(last.end.date()), "最晚返回日期": str(request.latest_return.date()),
                "最早出发": request.earliest_departure.isoformat(), "最晚返回": request.latest_return.isoformat(),
                "偏好": prefs.model_dump(mode="json"), "预算分": request.budget_cents,
                "酒店参考价上限分": min(caps, default=None)}
        instruction = _planning_skill() + "\n\n本次已确认的行程条件\n" + json.dumps(task, ensure_ascii=False)
        allowed_tools = {RAIL, AIR, "amap__maps_geo"}
        if prefs.ground_transport != "transit_only":
            allowed_tools.add(DRIVING)
        if prefs.ground_transport != "driving_only":
            allowed_tools.add(TRANSIT)
        if can_search_hotel:
            allowed_tools.add(HOTEL)
        tickets = {}
        seen = set()
        failed_transport = set()
        outcome = None
        alternative = None
        approved_minutes = {}
        comparison_minutes = {}
        reviewed = -1
        tried_window = False
        compared_window = False
        attempted_full_fallback = False

        def collect(observation):
            key = observation.name, json.dumps(observation.arguments, sort_keys=True)
            if not observation.result.get("ok"):
                if observation.name in (RAIL, AIR):
                    failed_transport.add(key)
                return
            failed_transport.discard(key)
            if key in seen:
                return
            seen.add(key)
            rows = observation.result.get("data")
            if observation.name not in (RAIL, AIR):
                return
            if not isinstance(rows, list):
                return
            first_tickets = not tickets
            for direction, start, end in (("outbound", origin, destination), ("return", destination, home)):
                if observation.name == RAIL and (_city(observation.arguments.get("from_city")),
                                                 _city(observation.arguments.get("to_city"))) != (start, end):
                    continue
                for ticket in _tickets(observation.name, rows, direction, start, end, now):
                    tickets[ticket.id] = ticket
            if on_progress and first_tickets and {ticket.direction for ticket in tickets.values()} == {"outbound"}:
                on_progress("outbound_found")

        async def review():
            nonlocal outcome, reviewed
            if reviewed == len(seen):
                return None
            reviewed = len(seen)
            approved_minutes.clear()
            comparison_minutes.clear()
            candidates, blocked = _window_candidates(tickets.values(), request, prefs, now)
            missing_legs = {}
            slow_legs = {}
            if prefs.stay == "same_day" and first.start.date() != last.end.date():
                snapshot, result = await evaluate(request, [], missing_legs)
                outcome = snapshot, select_live_plans(request, snapshot, [], {"same_day_multi_day_conflict"})
            else:
                outcome = await evaluate(request, candidates, missing_legs, slow_legs=slow_legs)
            _, result = outcome
            if result.plans:
                return None
            raw_counts = Counter(ticket.direction for ticket in tickets.values())
            counts = Counter(ticket.direction for ticket in candidates)
            missing_directions = [direction for direction in ("outbound", "return") if not raw_counts[direction]]
            if not missing_directions and alternative is None:
                for parameter, (field, sign, conflict) in TIME_WINDOW_FIELDS.items():
                    if not (blocked[field] or conflict in result.conflicts):
                        continue
                    value = getattr(request, field)
                    start = value.replace(hour=0, minute=0, second=0, microsecond=0)
                    edge = max(start, now) if sign < 0 else start + timedelta(hours=23, minutes=59)
                    minutes = int(sign * (edge - value).total_seconds() // 60)
                    if minutes > 0:
                        if field in relaxable_time_fields and not tried_window and calls.remaining:
                            approved_minutes[parameter] = min(MAX_TIME_RELAXATION, minutes)
                        if not compared_window:
                            comparison_minutes[parameter] = min(MAX_COMPARISON_RELAXATION, minutes)
            fallback_available = not attempted_full_fallback and bool(FALLBACK_CONFLICTS.intersection(result.conflicts))
            if not calls.remaining and not comparison_minutes and not fallback_available:
                return None
            return {"conflicts": result.conflicts, "supplier_candidates": dict(raw_counts),
                    "eligible_candidates": dict(counts), "time_filtered": dict(blocked),
                    "missing_transport_directions": missing_directions, "transport_query_errors": len(failed_transport),
                    "missing_routes": list(missing_legs.values())[:6], "max_time_adjustments_minutes": approved_minutes,
                    "slow_routes": list(slow_legs.values())[:4],
                    "max_comparison_adjustments_minutes": comparison_minutes,
                    "complete_itinerary_fallback_available": fallback_available,
                    "supplier_calls_remaining": calls.remaining}

        async def complete_fallback():
            nonlocal attempted_full_fallback, alternative, outcome
            await review()
            _, original = outcome
            if attempted_full_fallback or alternative or original.plans or not FALLBACK_CONFLICTS.intersection(original.conflicts):
                return
            attempted_full_fallback = True
            candidate = await self._complete_itinerary(calls, request, previous, prefs, now, tickets=tickets,
                cities=(origin, destination, home), can_search_hotel=can_search_hotel, on_progress=on_progress,
                main_transport=original.main_transport)
            if candidate:
                snapshot, result, changes, stay = candidate
                if changes or stay:
                    alternative = TimeAlternative(changes=changes, snapshot=snapshot, plans=result.plans,
                                                  comparison_only=True, stay=stay)
                else:
                    outcome = snapshot, result

        async def try_time_window(arguments):
            nonlocal tried_window, compared_window, alternative, outcome
            if arguments == {"complete_itinerary": True}:
                await complete_fallback()
                found = alternative.plans if alternative else outcome[1].plans
                return {"ok": True, "data": {"feasible_plans": len(found), "overnight": bool(alternative and alternative.stay)}}
            if reviewed >= 0:
                await review()
            comparison_only = arguments.get("comparison_only", False)
            limits = comparison_minutes if comparison_only else approved_minutes
            adjustment = {key: value for key, value in arguments.items() if key != "comparison_only"}
            if (type(comparison_only) is not bool or alternative is not None
                    or (compared_window if comparison_only else tried_window or not calls.remaining)
                    or not adjustment or any(type(minutes) is not int or not 1 <= minutes <= limits.get(key, 0)
                                             for key, minutes in adjustment.items())):
                return {"ok": False, "error": "time_adjustment_not_allowed"}
            if comparison_only:
                compared_window = True
            else:
                tried_window = True
            changes = []
            for key, minutes in adjustment.items():
                field, sign, _ = TIME_WINDOW_FIELDS[key]
                before = getattr(request, field)
                changes.append(TimeWindowChange(field=field, before=before, after=before + timedelta(minutes=sign * minutes)))
            adjusted = request.model_copy(update={change.field: change.after for change in changes})
            if on_progress:
                on_progress("checking_time_alternative")
            candidates, _ = _window_candidates(tickets.values(), adjusted, prefs, now)
            snapshot, result = await evaluate(adjusted, candidates, {}, comparison_against=request if comparison_only else None)
            if result.plans:
                if comparison_only:
                    changes = _time_comparison_changes(request, adjusted, snapshot, result.plans[0])
                if changes:
                    alternative = TimeAlternative(changes=changes, snapshot=snapshot, plans=result.plans,
                                                  comparison_only=comparison_only)
                else:
                    outcome = snapshot, result
            return {"ok": True, "data": {"feasible_plans": len(result.plans), "conflicts": result.conflicts,
                                         "comparison_only": comparison_only,
                                         "changes": [change.model_dump(mode="json") for change in changes]}}

        try:
            await self.react(self.client, self.settings.model_name, calls.catalog, instruction, now=now,
                             same_day=prefs.stay == "same_day", max_calls=8, allowed_tools=allowed_tools,
                             keep_partial=True, on_observation=collect, call_supplier=calls.call_supplier, review=review,
                             try_time_window=try_time_window)
        except ReActError:
            # The application can still query the minimum viable transport pair.
            pass
        await review()
        await complete_fallback()
        snapshot, result = outcome
        if alternative and not result.plans:
            result.alternative = alternative
        return snapshot, result

    async def search(self, request, *, previous, changed_fields, now, on_progress=None, relaxable_time_fields=frozenset()):
        prefs = merge_preferences(request.preferences, request.trip_overrides)
        previous_live = previous and previous.snapshot.data_kind == "live"
        hotel_only = previous_live and bool(request.locked_ids) and changed_fields <= HOTEL_CHANGES
        providers = ["amap"] if hotel_only else ["variflight", "amap"]
        if self.settings.flyai_api_key and prefs.stay != "same_day":
            providers.append("flyai")
        if on_progress:
            on_progress("searching_hotel" if hotel_only else "searching_transport")
        async with self.open_catalog(self.settings, providers) as catalog:
            calls = SearchCalls(catalog, now)
            calls.place_ids = {place.label: place.id for field, place in request.map_places.items()
                               if getattr(request, field) == place.label}
            if hotel_only:
                return await self._search(calls, request, previous, True, prefs, now, candidates=[],
                                          can_search_hotel="flyai" in providers, on_progress=on_progress,
                                          missing_legs={})
            return await self._plan_trip(calls, request, previous, prefs, now, can_search_hotel="flyai" in providers,
                                         on_progress=on_progress, relaxable_time_fields=relaxable_time_fields)

    async def _search(self, calls, request, previous, hotel_only, prefs, now, *, candidates, can_search_hotel,
                      on_progress, missing_legs, comparison_against=None, slow_legs=None):
        snapshot = CandidateSnapshot(snapshot_id=str(uuid5(NAMESPACE_URL, f"{now}|{request.origin}|{request.destination}")),
            data_kind="live", source="飞常准 Tripmatch / 高德 / FlyAI", queried_at=now, complete=True, search_limited=True)
        previous_live = previous and previous.snapshot.data_kind == "live"
        prior_items = [item for item in previous.snapshot.transport if item.id in request.locked_ids] if previous_live else []
        if hotel_only:
            selected = next(plan for plan in previous.result.plans if plan.id == previous.selected_plan_id)
            candidates = [ticket for ticket in previous.snapshot.transport if ticket.id in selected.transport_ids]
        candidates = list({ticket.id: ticket for ticket in [*candidates, *prior_items]}.values())
        for ticket in candidates:
            if ticket.mode == "rail":
                calls.rail_stations.update(((ticket.from_location, _city(ticket.from_city)), (ticket.to, _city(ticket.to_city))))
        if hotel_only:
            snapshot.routes = previous.snapshot.routes.copy()
        caps = [cap for cap in (request.hotel_cap_cents, request.policy.hotel_cap_cents) if cap is not None]
        cap = min(caps, default=None)
        locked_hotel = next((hotel for hotel in previous.snapshot.hotels if hotel.id in request.locked_ids), None) if previous_live else None
        plans, conflicts, checked = {}, set(), set()

        async def enrich(legs):
            for leg, _ in legs:
                key = route_key(leg)
                if key in missing_legs:
                    return False
                if key not in snapshot.routes:
                    route, issue = await calls.route(leg, prefs.ground_transport)
                    if route is None:
                        missing_legs[key] = {"from": leg[0], "from_city": leg[1], "to": leg[2], "to_city": leg[3], **issue}
                        conflicts.add("missing_routes")
                        if calls.remaining <= 0:
                            conflicts.add("query_budget_reached")
                        return False
                    snapshot.routes[key] = route
            return True

        def mark_slow(leg):
            key = route_key(leg)
            calls.slow_routes.add(key)
            if slow_legs is not None:
                route = snapshot.routes[key]
                slow_legs[key] = {"from": leg[0], "from_city": leg[1], "to": leg[2], "to_city": leg[3],
                                  "mode": route.mode, "minutes": route.minutes}

        def rank(ticket):
            duration = ticket.arrive - ticket.depart
            price = ticket.price_cents if ticket.price_cents is not None else float("inf")
            useful_time = (request.work_slots[0].start - ticket.depart if ticket.direction == "outbound"
                           else ticket.arrive - request.work_slots[-1].end)
            priority = {"time": useful_time.total_seconds(), "comfort": -seat_comfort(ticket),
                        "reliability": ticket.arrive.timestamp()}
            if comparison_against:
                comparison_time = -ticket.depart.timestamp() if ticket.direction == "outbound" else ticket.arrive.timestamp()
                return (ticket.id not in request.locked_ids, comparison_time, priority.get(prefs.ranking, price), price)
            return (ticket.id not in request.locked_ids, prefs.transport in ("rail", "air") and prefs.transport != ticket.mode,
                    priority.get(prefs.ranking, price), price, duration, ticket.id)

        def shortlist(direction):
            primary, other, seen = [], [], set()
            for ticket in sorted((t for t in candidates if t.direction == direction), key=rank):
                schedule = (ticket.mode, ticket.number, ticket.depart, ticket.from_location, ticket.to)
                (other if schedule in seen and ticket.id not in request.locked_ids else primary).append(ticket)
                seen.add(schedule)
            if not comparison_against and prefs.ranking == "time" and primary and not request.locked_ids:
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
        elif on_progress:
            on_progress("checking_schedule")

        def ticket_conflict(cost):
            if request.budget_hard and request.budget_cents is not None and cost > request.budget_cents:
                return "budget"
            if request.reimbursement_cap_cents is not None and cost > request.reimbursement_cap_cents:
                return "reimbursement_cap"
            return None

        async def check_direction(ticket, opposite):
            first, last = request.work_slots[0], request.work_slots[-1]
            is_outbound = ticket.direction == "outbound"
            out, back = (ticket, opposite) if is_outbound else (opposite, ticket)
            legs = travel_legs(request, out, back, None)
            before, after = (legs["depart"], legs["work"]) if is_outbound else (legs["back"], legs["home"])
            if not await enrich((before,)):
                return False
            start, _ = door_times(ticket, request.buffers, snapshot.routes[route_key(before[0])].minutes, 0)
            if start < (request.earliest_departure if is_outbound else last.end):
                mark_slow(before[0])
                conflicts.add("departure_buffer" if is_outbound else "return_buffer")
                return False
            if not await enrich((after,)):
                return False
            _, end = door_times(ticket, request.buffers, 0, snapshot.routes[route_key(after[0])].minutes)
            deadline = first.start - timedelta(minutes=request.buffers.work) if is_outbound else request.latest_return
            if end > deadline:
                mark_slow(after[0])
                conflicts.add("work_buffer" if is_outbound else "latest_return")
                return False
            if (start if is_outbound else end).date() != first.start.date():
                conflicts.add("same_day")
                return False
            return True

        async def reachable(tickets, opposite):
            cheapest = min(ticket.price_cents or 0 for ticket in opposite)
            for ticket in tickets:
                if conflict := ticket_conflict((ticket.price_cents or 0) + cheapest):
                    conflicts.add(conflict)
                    yield None
                else:
                    yield ticket if await check_direction(ticket, opposite[0]) else None

        day_trip = prefs.stay == "same_day" and bool(outbound and returning) and not hotel_only
        if day_trip:
            # Alternate directions so one leg cannot spend all calls before the other is checked.
            verified_out, verified_back = [], []
            checks = [(verified_out, reachable(outbound, returning)), (verified_back, reachable(returning, outbound))]
        for width in ((1, 3, 6) if day_trip else (3, 6)):
            if day_trip:
                unfinished = [(chosen, available) for chosen, available in checks if len(chosen) < width]
                while unfinished:
                    next_round = []
                    for chosen, available in unfinished:
                        try:
                            ticket = await anext(available)
                        except StopAsyncIteration:
                            continue
                        if ticket is not None:
                            chosen.append(ticket)
                        if len(chosen) < width:
                            next_round.append((chosen, available))
                    unfinished = next_round
                stage_out, stage_back = verified_out, verified_back
            else:
                stage_out, stage_back = outbound[:width], returning[:width]
            if not hotel_only and prefs.ranking in ("reliability", "comfort"):
                stage_out = [await calls.flight_evidence(t) if t.mode == "air" and t.id not in request.locked_ids
                             else t for t in stage_out]
                stage_back = [await calls.flight_evidence(t) if t.mode == "air" and t.id not in request.locked_ids
                              else t for t in stage_back]
            for out, back in product(stage_out, stage_back):
                ticket_cost = (out.price_cents or 0) + (back.price_cents or 0)
                if conflict := ticket_conflict(ticket_cost):
                    conflicts.add(conflict)
                    continue
                checkin, checkout = stay_dates(request, out, back)
                common = travel_legs(request, out, back, None)
                if not await enrich(common[name] for name in ("depart", "home")):
                    continue
                if checkin < checkout:
                    choices = ([locked_hotel] if locked_hotel else
                               await calls.hotels(request.destination, checkin, checkout, cap=cap,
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
                        timing_leg = {"departure_buffer": "depart", "return_buffer": "back",
                                      "latest_return": "home", "work_buffer": "work"}.get(conflict)
                        if timing_leg:
                            mark_slow(travel_legs(request, out, back, hotel)[timing_leg][0])
            if calls.remaining <= 0:
                break
            if plans and width >= 3:
                by_id = {ticket.id: ticket for ticket in snapshot.transport}
                if len({journey_key(plan, by_id) for plan in plans.values()}) >= 2:
                    break
        if not plans and calls.rate_limited:
            conflicts.add("amap_rate_limited")
        selected = list(plans.values())
        if comparison_against and selected:
            def deviation(plan):
                changes = _time_comparison_changes(comparison_against, request, snapshot, plan)
                return sum(abs((change.after - change.before).total_seconds()) for change in changes), len(changes)

            selected = [min(selected, key=deviation)]
        result = select_live_plans(request, snapshot, selected, conflicts)
        if not result.plans:
            locked_directions = {ticket.direction for ticket in prior_items}
            for direction in (outbound, returning):
                main = {}
                for ticket in direction:
                    if (ticket_conflict(ticket.price_cents or 0) or
                            (ticket.direction in locked_directions and ticket.id not in request.locked_ids)):
                        continue
                    main.setdefault((ticket.mode, ticket.number, ticket.from_location, ticket.to, ticket.depart), ticket)
                    if len(main) == 3:
                        break
                result.main_transport.extend(main.values())
        if not plans and missing_legs:
            details = []
            for leg in list(missing_legs.values())[:3]:
                reason = ROUTE_FAILURE_LABELS.get(leg["error"], "高德接驳查询失败")
                if address := leg.get("address"):
                    reason = f"「{address}」{reason}"
                details.append(f"{leg['from']} → {leg['to']}（{reason}）")
            result.explanation += "待核实接驳包括" + "、".join(details) + "。"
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
