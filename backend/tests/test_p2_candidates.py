"""FlyAI 固定模拟响应 v1；不调用真实接口，不代表供应商报价能力。"""
import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr, ValidationError

from backend.app.providers import (FlyAIHotels, OfficialFlyAIClient, HotelProviderError,
                                   hotel_items, normalize_hotel_result)
from backend.app.schemas import PlanStatus, WorkSlot
from backend.app.settings import Settings
from backend.app.interpreter import ExtractedCommand
from backend.app.live_candidates import LiveCandidates, RAIL
from backend.app.live_planner import select_live_plans
from backend.app.react import QueryResult, ToolObservation
from backend.tests.test_business_workflow import sample
from test_p1_flow import command, flow_client, run, sse_events

NOW = datetime.fromisoformat("2026-12-10T09:00:00+08:00")
# 合成响应，仅用于验证公开搜索契约；不是线上响应记录。
ITEM = {"shId": "123", "name": "模拟酒店", "address": "模拟地址", "price": "¥399.50",
        "detailUrl": "https://www.fliggy.com/hotel/123"}


def hotels(items=None, checkin=date(2026, 12, 9), checkout=date(2026, 12, 11)):
    return normalize_hotel_result(items if items is not None else [ITEM], city="上海",
        checkin=checkin, checkout=checkout, queried_at=NOW)


def live_request(*, overnight=True):
    req, _ = sample(1)
    work = NOW.replace(year=2030, day=12, hour=10)
    req.work_slots = [WorkSlot(start=work, end=work.replace(hour=16))]
    req.earliest_departure = work.replace(hour=6) - timedelta(days=int(overnight))
    req.latest_return = work.replace(hour=23)
    req.trip_overrides.stay = "overnight_allowed" if overnight else "same_day"
    req.trip_overrides.ranking = "reliability"
    req.hotel_cap_cents = None
    req.policy.hotel_cap_cents = 60_000
    req.budget_cents = 500_000
    return type(req).model_validate(req.model_dump(mode="json")), work


class LiveFixture:
    """Deterministic supplier fixtures, not live fares or availability."""
    def __init__(self, work, *, overnight=True, expand=False):
        self.work, self.overnight, self.expand = work, overnight, expand
        self.calls, self.sessions = [], []
        self.locations = {}
        self.rail_price = 100
        self.transit_minutes = None
        self.discounted_price = "¥420"

    @asynccontextmanager
    async def open(self, settings, providers):
        self.sessions.append(tuple(providers))
        yield self

    async def call(self, name, args):
        self.calls.append((name, args))
        if name == RAIL:
            outgoing = args["from_city"] == "北京"
            day = self.work - timedelta(days=int(outgoing and self.overnight))
            depart, arrive = (8, 10) if outgoing else (18, 20)
            if outgoing and not self.overnight:
                depart, arrive = 7, 8
            start, end = ("北京南", "上海虹桥") if outgoing else ("上海虹桥", "北京南")
            rows = []
            for index in range(8 if outgoing and self.expand else 1):
                rows.append({"trainNumber": f"{'G1' if outgoing else 'G2'}{index}", "fromStation": start,
                    "toStation": "偏远站" if self.expand and outgoing and index < 7 else end,
                    "fromTimeStamp": int(day.replace(hour=depart, minute=index).timestamp()),
                    "toTimeStamp": int(day.replace(hour=arrive, minute=index).timestamp()),
                    "seatLists": [{"seatName": "二等座", "seatPrice": self.rail_price, "ticketLeft": 6}]})
            return {"ok": True, "data": rows}
        if name == "amap__maps_geo":
            city = args.get("city") or ("北京" if "北京" in args["address"] else "上海")
            location = self.locations.setdefault(args["address"], f"121.{len(self.locations) + 1},31.1")
            return {"ok": True, "data": {"results": [{"city": city, "location": location}]}}
        if name == "amap__maps_direction_driving":
            far = args["origin"] == self.locations.get("偏远站")
            return {"ok": True, "data": {"paths": [{"duration": "14400" if far else "600"}]}}
        if name == "amap__maps_direction_transit_integrated":
            transits = [] if self.transit_minutes is None else [{"duration": str(self.transit_minutes * 60)}]
            return {"ok": True, "data": {"transits": transits}}
        if name == "flyai__search_hotels":
            if args.get("max_price_cents", 100_000) < 42_000:
                return {"ok": True, "data": {"hotels": []}}
            new = args.get("max_price_cents", 100_000) <= 45_000 or args.get("keywords") == "降价酒店"
            item = {**ITEM, "shId": "456" if new else "123", "address": "新酒店地点" if new else "原酒店地点",
                    "name": "降价酒店" if new else "原酒店", "price": self.discounted_price if new else "¥500"}
            found = normalize_hotel_result([item], city="上海", checkin=date.fromisoformat(args["checkin"]),
                                           checkout=date.fromisoformat(args["checkout"]), queried_at=NOW)
            return {"ok": True, "data": {"hotels": [hotel.model_dump(mode="json") for hotel in found]}}
        raise AssertionError(name)

    async def react(self, client, model, catalog, request, **kwargs):
        assert kwargs["allowed_tools"] >= {RAIL, "amap__maps_geo"}
        assert "# 差旅行程规划" in request
        assert ("flyai__search_hotels" in kwargs["allowed_tools"]) == self.overnight
        first = (self.work - timedelta(days=int(self.overnight))).date()
        observations = []
        for start, end, day in (("北京", "上海", first), ("上海", "北京", self.work.date())):
            args = {"from_city": start, "to_city": end, "date": str(day)}
            observation = ToolObservation(RAIL, args, await catalog.call(RAIL, args))
            observations.append(observation)
            kwargs["on_observation"](observation)
        return QueryResult("模拟供应商查询完成", observations)

    def service(self):
        return LiveCandidates(Settings(_env_file=None, flyai_api_key=SecretStr("mock")), None,
                              open_catalog=self.open, react=self.react)


def test_live_modify_keeps_locked_tickets_and_rechecks_booking():
    async def scenario():
        request, work = live_request()
        fx = LiveFixture(work)
        async with flow_client(1) as (client, repo, service):
            service.context.candidates = fx.service()
            response = await client.post("/trips", json={"request": request.model_dump(mode="json")})
            assert response.status_code == 201
            events = sse_events(await client.post("/trips/trip/commands", json={"type": "generate", "command_id": "generate"}))
            stages = [event["payload"]["stage"] for event in events if event["status"] == "running"]
            assert stages == ["searching_transport", "outbound_found", "checking_schedule"]
            assert events[-1]["event_type"] == "done"
            original = events[-2]["payload"]["current_version"]
            assert original["snapshot"]["data_kind"] == "live"
            assert original["result"]["plans"][0]["total_cents"] is None
            assert original["result"]["plans"][0]["arrival_margin_minutes"] >= 0
            assert original["result"]["plans"][0]["punctuality_pct"] is None
            itinerary = original["result"]["plans"][0]["itinerary"]
            assert [step["kind"] for step in itinerary if step["kind"] in {"transport", "stay", "work"}] == [
                "transport", "stay", "work", "transport",
            ]
            assert all(left["end"] <= right["start"] for left, right in zip(itinerary, itinerary[1:]))
            unconfirmed = await client.post("/trips/trip/booking-options", json={"expected_version_id": original["version_id"]})
            assert unconfirmed.status_code == 409
            confirmed = await command(client, type="confirm", command_id="confirm-a", expected_version_id=original["version_id"],
                                      plan_id=original["selected_plan_id"])
            assert confirmed["payload"]["current_version"]["confirmed"]
            links = await client.post("/trips/trip/booking-options", json={"expected_version_id": original["version_id"]})
            assert links.status_code == 200
            assert {item["booking_kind"] for item in links.json()["items"]} == {"entry"}
            assert links.json()["items"][-1]["status"] == "unverified"

            fx.calls.clear()
            interpreter = MagicMock()
            interpreter.extract = AsyncMock(return_value=ExtractedCommand.model_validate({"intent": "modify", "lock_transport": True,
                                                                                            "patch": {"hotel_cap_cents": 45000}}))
            service.context.interpreter = interpreter
            paused = await command(client, type="modify", command_id="change", expected_version_id=original["version_id"],
                                   message="酒店上限降到 450，车票别动")
            assert paused["event_type"] == "needs_review"
            fresh = (await command(client, type="accept_input", command_id="accept-change", request_patch={}))[
                "payload"]["current_version"]
            assert fresh["snapshot"]["transport"] == original["snapshot"]["transport"]
            assert not fresh["confirmed"]
            assert fresh["snapshot"]["hotels"][0]["reference_price_cents"] == 42000
            assert fx.calls[0][1]["max_price_cents"] == 45000
            assert fx.sessions[-1] == ("amap", "flyai")
            assert [name for name, _ in fx.calls].count("amap__maps_direction_driving") == 2

            assert (await command(client, type="confirm", command_id="confirm-b", expected_version_id=fresh["version_id"],
                                  plan_id=fresh["selected_plan_id"]))["status"] == "ready"
            rejected = await command(client, type="modify", command_id="no-hotel", expected_version_id=fresh["version_id"],
                                     request_patch={"hotel_cap_cents": 1})
            assert rejected["status"] == "failed"
            assert "本次查询未找到" in rejected["payload"]["result"]["explanation"]
            view = (await client.get("/trips/trip")).json()
            assert view["current_version"]["version_id"] == fresh["version_id"]
            assert view["current_version"]["confirmed"]
            fx.rail_price = 125
            fx.discounted_price = "¥430"
            links = (await client.post("/trips/trip/booking-options", json={"expected_version_id": fresh["version_id"]})).json()
            assert all(item["status"] == "changed" and item["booking_url"] is None for item in links["items"])
    run(scenario())


def test_live_expands_shortlist_without_hotel_for_day_trip():
    async def scenario():
        request, work = live_request(overnight=False)
        fx = LiveFixture(work, overnight=False, expand=True)
        snapshot, result = await fx.service().search(request, previous=None, changed_fields=set(), now=NOW)
        assert result.status == PlanStatus.RECOMMENDED
        assert 1 <= len(result.plans) <= 3
        assert [ticket.number for ticket in snapshot.transport] == ["G17", "G20"]
        assert "work_buffer" in result.conflicts
        assert {p for session in fx.sessions for p in session} == {"variflight", "amap"}
        assert len(fx.calls) <= 36
        seed = result.plans[0]
        variants = [seed.model_copy(update={"id": str(rate), "punctuality_pct": rate}) for rate in (86, 92, 80, 83)]
        selected = select_live_plans(request, snapshot, variants, set())
        assert [plan.punctuality_pct for plan in selected.plans] == [92, 86, 83]

        request.reimbursement_cap_cents = 1
        fx.calls.clear()
        _, rejected = await fx.service().search(request, previous=None, changed_fields=set(), now=NOW)
        assert rejected.status == PlanStatus.DATA_UNAVAILABLE
        assert rejected.conflicts == ["reimbursement_cap"]
        assert all(name != "amap__maps_direction_driving" for name, _ in fx.calls)
    run(scenario())


@pytest.mark.parametrize("overnight", ["before_meeting", "after_meeting"])
def test_live_falls_back_to_complete_overnight_itinerary(overnight):
    async def scenario():
        request, work = live_request(overnight=False)
        fx = LiveFixture(work, overnight=False)
        supplier = fx.call
        eve = work - timedelta(days=1)
        tomorrow = work + timedelta(days=1)
        before = overnight == "before_meeting"
        departure_day, return_day = (eve, work) if before else (work, tomorrow)

        async def call(name, args):
            response = await supplier(name, args)
            if name != RAIL:
                return response
            outgoing = args["from_city"] == "北京"
            day = departure_day if outgoing else return_day
            if args["date"] != day.date().isoformat():
                return {"ok": True, "data": []}
            row, = response["data"]
            depart = 18 if before or not outgoing else 7
            return {"ok": True, "data": [{**row, "fromTimeStamp": int(day.replace(hour=depart).timestamp()),
                                          "toTimeStamp": int(day.replace(hour=depart + 1).timestamp())}]}

        fx.call = call
        stages = []
        _, result = await fx.service().search(request, previous=None, changed_fields=set(), now=NOW, on_progress=stages.append)
        assert not result.plans
        assert request.trip_overrides.stay == "same_day"
        alternative = result.alternative
        assert alternative.comparison_only and alternative.stay == "overnight_allowed"
        assert [change.field for change in alternative.changes] == ["earliest_departure" if before else "latest_return"]
        plan, = alternative.plans
        hotel, = alternative.snapshot.hotels
        assert (hotel.checkin, hotel.checkout) == (departure_day.date(), return_day.date())
        assert fx.sessions == [("variflight", "amap"), ("flyai",)]
        assert "checking_overnight_alternative" in stages
        assert [step.kind for step in plan.itinerary if step.kind in {"transport", "stay", "work"}] == (
            ["transport", "stay", "work", "transport"] if before else ["transport", "work", "stay", "transport"])
        assert all(left.end <= right.start for left, right in zip(plan.itinerary, plan.itinerary[1:]))
        assert plan.itinerary[0].start.date() == departure_day.date()
        assert plan.itinerary[-1].end.date() == return_day.date()
        meeting, = [step for step in plan.itinerary if step.kind == "work"]
        assert (meeting.start, meeting.end) == (work, work.replace(hour=16))
        assert "住宿" in plan.summary and "开会" in plan.summary and "返程" in plan.summary

    run(scenario())


def test_live_compares_transfer_modes_and_respects_public_transit_only():
    async def scenario():
        request, work = live_request(overnight=False)
        fx = LiveFixture(work, overnight=False)
        fx.transit_minutes = 7
        supplier = fx.call

        async def call(name, args):
            result = await supplier(name, args)
            if name == "amap__maps_geo" and args["address"] == "上海虹桥站":
                poi, = result["data"]["results"]
                poi["level"] = "兴趣点"
                result["data"]["results"].insert(0, {**poi, "level": "公交地铁站点", "location": "121.0,31.0"})
            return result

        fx.call = call
        request.trip_overrides.ground_transport = "compare"
        snapshot, result = await fx.service().search(request, previous=None, changed_fields=set(), now=NOW)
        plan, = result.plans
        assert all(snapshot.routes[key].mode == "transit" and snapshot.routes[key].other_mode.mode == "driving"
                   for key in plan.transfer_keys)
        assert any("首末班车" in warning for warning in plan.warnings)
        assert [step.kind for step in plan.itinerary] == ["transfer", "buffer", "transport", "buffer", "transfer",
            "buffer", "work", "transfer", "buffer", "transport", "buffer", "transfer"]
        assert plan.itinerary[-1].end == plan.arrival_home
        assert all("121.0,31.0" not in args.values() for name, args in fx.calls if name.startswith("amap__maps_direction_"))
        request.trip_overrides.ground_transport = "transit_only"
        fx.calls.clear()
        _, result = await fx.service().search(request, previous=None, changed_fields=set(), now=NOW)
        assert result.plans
        assert not any(name == "amap__maps_direction_driving" for name, _ in fx.calls)
    run(scenario())


def test_ambiguous_origin_returns_main_transport_without_inventing_addresses():
    async def scenario():
        request, work = live_request(overnight=False)
        fx = LiveFixture(work, overnight=False)
        supplier = fx.call

        async def call(name, args):
            if name == "amap__maps_geo" and args["address"] == request.origin:
                return {"ok": True, "data": {"results": [
                    {"city": "北京市", "district": district, "location": location, "level": "兴趣点"}
                    for district, location in (("朝阳区", "116.4,39.9"), ("海淀区", "116.3,40.0"))]}}
            return await supplier(name, args)

        fx.call = call
        _, result = await fx.service().search(request, previous=None, changed_fields=set(), now=NOW)
        assert not result.plans
        assert {ticket.direction for ticket in result.main_transport} == {"outbound", "return"}
        assert not result.location_choices
        assert "匹配到多个地点" in result.explanation
    run(scenario())


def test_selected_map_places_feed_routes_and_natural_language_plan():
    async def scenario():
        request, work = live_request(overnight=False)
        fx = LiveFixture(work, overnight=False)
        supplier = fx.call
        places = {
            "origin-poi": ("出发校区", "出发路 1 号", "北京市", "116.3,39.9"),
            "work-poi": ("会议中心", "会场路 2 号", "上海市", "121.6,31.2"),
        }

        async def call(name, args):
            if name == "amap__maps_text_search":
                assert args["citylimit"] is True
                place_id = "origin-poi" if args["city"] == "北京" else "work-poi"
                label, address, _, _ = places[place_id]
                return {"ok": True, "data": {"pois": [{"id": place_id, "name": label, "address": address}]}}
            if name == "amap__maps_search_detail":
                fx.calls.append((name, args))
                _, _, city, position = places[args["id"]]
                return {"ok": True, "data": {"id": args["id"], "city": city, "location": position}}
            return await supplier(name, args)

        fx.call = call
        async with flow_client(1) as (client, _, service):
            service.context.candidates = fx.service()
            assert (await client.post("/trips", json={"request": request.model_dump(mode="json")})).status_code == 201

            async def find(city):
                response = await client.post("/trips/trip/places", json={"keyword": "测试地址", "city": city})
                assert response.status_code == 200
                item, = response.json()
                return item

            origin, meeting = await find("北京"), await find("上海")
            result = await command(client, type="generate", command_id="place-selection", request_patch={
                "origin": origin["label"], "return_to": origin["label"], "work_address": meeting["label"],
                "map_places": {"origin": origin, "return_to": origin, "work_address": meeting},
            })
            version = result["payload"]["current_version"]
            plan, = version["result"]["plans"]
            assert "出门" in plan["summary"] and "10:00–16:00 开会" in plan["summary"] and "预计" in plan["summary"]
            assert version["request"]["map_places"]["work_address"]["id"] == "work-poi"
            assert [args["id"] for name, args in fx.calls if name == "amap__maps_search_detail"] == ["origin-poi", "work-poi"]
            assert all(args.get("address") not in {origin["label"], meeting["label"]}
                       for name, args in fx.calls if name == "amap__maps_geo")

            changed = await command(client, type="modify", command_id="edit-selected-address",
                                    expected_version_id=version["version_id"], request_patch={"work_address": "上海另一个地点"})
            assert "work_address" not in changed["payload"]["current_version"]["request"]["map_places"]
    run(scenario())


class ContractTests(unittest.TestCase):
    def test_cli_business_result_and_failures(self):
        body = {"status": 0, "data": {"itemList": [ITEM]}}
        self.assertEqual(hotel_items(body), [ITEM])
        for result in ({"status": 1}, {"status": 0}, {"status": 0, "data": {"itemList": [42]}}):
            with self.assertRaises(HotelProviderError):
                hotel_items(result)

    def test_reference_price_not_nightly_quote_and_url_not_candidate(self):
        h = hotels()[0]
        self.assertEqual(h.reference_price_cents, 39950)
        self.assertEqual(h.nightly_cents, {})
        self.assertIsNone(h.room_id)
        self.assertEqual(h.booking_kind, "entry")
        bad = hotels([{**ITEM, "price": "¥399起", "detailUrl": "https://fliggy.com.evil.test/"}])[0]
        self.assertIsNone(bad.reference_price_cents)
        self.assertIsNone(bad.booking_url)
        router = hotels([{**ITEM, "detailUrl": "https://router.feizhu.com/jump?url=example"}])[0]
        self.assertEqual(router.booking_kind, "entry")

    def test_live_settings_gate_without_disclosing_secret(self):
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, candidate_mode="live")
        s = Settings(_env_file=None, FLYAI_API_KEY="test-not-real")
        self.assertNotIn("test-not-real", repr(s))

class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_hotel_search_arguments(self):
        client = MagicMock()
        client.search = AsyncMock(return_value={"status": 0, "data": {"itemList": [ITEM]}})
        provider = FlyAIHotels(client)
        found = await provider.search_hotels(city="上海", checkin=date(2026, 12, 11),
            checkout=date(2026, 12, 12), max_price_cents=45001)
        self.assertEqual(client.search.call_args.args[0]["maxPrice"], 451)
        self.assertEqual(found[0].recheck_status, "not_checked")

    async def test_cancelled_cli_is_terminated_and_key_is_not_in_arguments(self):
        process = MagicMock()
        process.poll.return_value = None
        with patch("backend.app.providers.subprocess.Popen", return_value=process) as popen:
            task = asyncio.create_task(OfficialFlyAIClient(SecretStr("secret-test-only")).search({"destName": "上海"}))
            await asyncio.sleep(0.02)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            process.kill.assert_called_once()
            self.assertNotIn("secret-test-only", repr(popen.call_args.args))
