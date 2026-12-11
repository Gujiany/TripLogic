"""Simulated providers and model with real Streamable HTTP MCP sessions."""
import json
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from openai.types.chat import ChatCompletion

from backend.app.flyai_mcp import create_flyai_server
from backend.app.interpreter import ExtractedCommand
from backend.app.live_candidates import LiveCandidates, RAIL, SearchCalls
from backend.app.mcp_tools import LOCAL_MCP_URL, MCPTools, connect_mcp
from backend.app.providers import FlyAIHotels
from backend.app.react import TRY_TIME_WINDOW, ReActError, run_travel_query
from backend.app.schemas import TimeAlternative, TripVersion
from backend.tests.test_p2_candidates import ITEM, LiveFixture, live_request
from test_p1_flow import command, flow_client, run, sse_events


NOW = datetime.fromisoformat("2026-12-11T09:00:00+08:00")


def completion(*, calls=(), text=None):
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [
            {"id": call_id, "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
            for call_id, name, arguments in calls
        ]
    return ChatCompletion.model_validate({
        "id": "mock", "object": "chat.completion", "created": 0, "model": "deepseek-flash",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": message}],
    })


@asynccontextmanager
async def sample_catalog():
    variflight = FastMCP("Variflight fixture", stateless_http=True, json_response=True)
    amap = FastMCP("Amap fixture", stateless_http=True, json_response=True)
    train_query = Mock()
    geocode = Mock()
    route = Mock()

    @variflight.tool(structured_output=False)
    def searchTrainTickets(from_city: str, to_city: str, date: str) -> str:
        train_query(from_city, to_city, date)
        row = {"trainNumber": "MOCK1", "fromStation": "上海虹桥", "toStation": "杭州东",
               "fromTccode": "internal", "seatLists": [{"seatName": "二等座", "seatPrice": 77, "ticketLeft": 99}]}
        response = {"code": 200, "data": {"code": 0, "data": [row]}}
        return f"Train tickets: {response}"

    @variflight.tool(structured_output=False)
    def getFlightPriceByCities(dep_city: str, arr_city: str, dep_date: str) -> str:
        return "Flight prices: {'code': 200, 'data': {'error_code': 10, 'error': '暂无数据'}}"

    @amap.tool()
    def maps_geo(address: str, city: str) -> dict[str, str]:
        geocode(address, city)
        if address == "限流测试点" and geocode.call_count == 1:
            raise ValueError("CUQPS_HAS_EXCEEDED_THE_LIMIT")
        if address == "持续限流测试点":
            raise ValueError("CUQPS_HAS_EXCEEDED_THE_LIMIT")
        return {"location": "121.52,31.23" if address == ITEM["address"] else "121.48,31.22"}

    @amap.tool()
    def maps_direction_driving(origin: str, destination: str) -> dict[str, int]:
        route(origin, destination)
        return {"duration_seconds": 912}

    @amap.tool()
    def out_of_scope() -> str:
        raise AssertionError("this tool must not be given to the model")

    hotel_query = AsyncMock(return_value={"status": 0, "data": {"itemList": [ITEM]}})
    flyai = create_flyai_server(FlyAIHotels(Mock(search=hotel_query)))
    catalog = MCPTools()
    async with AsyncExitStack() as stack:
        for name, server in (("variflight", variflight), ("amap", amap), ("flyai", flyai)):
            app = server.streamable_http_app()
            await stack.enter_async_context(server.session_manager.run())
            client = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=app)))
            session = await stack.enter_async_context(connect_mcp(LOCAL_MCP_URL, client))
            await catalog.discover(name, session)
        yield catalog, train_query, geocode, route, hotel_query


async def train_to_station():
    async with sample_catalog() as (catalog, train, geo, _, hotel):
        observed = []

        async def respond(**request):
            assert request["tool_choice"] == "auto"
            assert request["extra_body"] == {"thinking": {"type": "disabled"}}
            tools = {item["function"]["name"] for item in request["tools"]}
            assert "flyai__search_hotels" in tools
            assert "amap__out_of_scope" not in tools
            latest = request["messages"][-1]
            if latest["role"] == "user":
                return completion(calls=[("train", "variflight__searchTrainTickets", {
                    "from_city": "上海", "to_city": "杭州", "date": "2026-12-12"})])
            if latest["tool_call_id"] == "train":
                assert [item.name for item in observed] == ["variflight__searchTrainTickets"]
                table = json.loads(latest["content"])["data"]
                assert "fromTccode" not in table["columns"]
                first = dict(zip(table["columns"], table["rows"][0]))
                assert first["seats"] == [["二等座", 77, 99]]
                station = first["toStation"]
                return completion(calls=[("geo", "amap__maps_geo", {"address": station, "city": "杭州"})])
            assert latest["tool_call_id"] == "geo"
            assert json.loads(latest["content"])["ok"]
            return completion(text="已查询车次和到达站坐标。")

        client = Mock()
        client.chat.completions.create = AsyncMock(side_effect=respond)
        result = await run_travel_query(client, "deepseek-flash", catalog,
                                        "查询明天往返杭州的高铁并定位到达站", now=NOW,
                                        on_observation=observed.append)
        assert [item.name for item in result.observations] == ["variflight__searchTrainTickets", "amap__maps_geo"]
        assert result.observations[0].result["data"][0]["fromTccode"] == "internal"
        train.assert_called_once_with("上海", "杭州", "2026-12-12")
        geo.assert_called_once_with("杭州东", "杭州")
        hotel.assert_not_awaited()


async def hotel_to_transfer():
    async with sample_catalog() as (catalog, _, geo, route, hotel):
        async def respond(**request):
            latest = request["messages"][-1]
            if latest["role"] == "user":
                return completion(calls=[("hotel", "flyai__search_hotels", {"city": "上海",
                    "checkin": "2026-12-12", "checkout": "2026-12-13", "max_price_cents": 45001})])
            result = json.loads(latest["content"])
            if latest["tool_call_id"] == "hotel":
                chosen = result["data"]["hotels"][0]
                assert chosen["reference_price_cents"] == 39950
                assert chosen["nightly_cents"] == {}
                return completion(calls=[("hotel_geo", "amap__maps_geo", {"address": chosen["address"], "city": "上海"}),
                                         ("office_geo", "amap__maps_geo", {"address": "测试办公地点", "city": "上海"})])
            if latest["tool_call_id"] == "office_geo":
                previous = request["messages"][-2]
                assert previous["tool_call_id"] == "hotel_geo"
                return completion(calls=[("route", "amap__maps_direction_driving", {
                    "origin": json.loads(previous["content"])["data"]["location"],
                    "destination": result["data"]["location"]})])
            assert result["data"]["duration_seconds"] == 912
            return completion(text="已查询酒店和接驳。")

        client = Mock()
        client.chat.completions.create = AsyncMock(side_effect=respond)
        result = await run_travel_query(client, "deepseek-flash", catalog, "查上海过夜酒店和接驳", now=NOW)
        assert len(result.observations) == 4
        hotel.assert_awaited_once()
        assert hotel.call_args.args[0]["maxPrice"] == 451
        assert geo.call_args_list[0].args == (ITEM["address"], "上海")
        route.assert_called_once_with("121.52,31.23", "121.48,31.22")


async def same_day_and_invalid_calls():
    async with sample_catalog() as (catalog, train, _, _, hotel):
        client = Mock()
        create = client.chat.completions.create = AsyncMock(side_effect=[
            completion(calls=[("hotel", "flyai__search_hotels", {}),
                              ("bad_train", "variflight__searchTrainTickets", {"from_city": "上海"}),
                              ("quote", "variflight__getFlightPriceByCities", {
                                  "dep_city": "SHA", "arr_city": "BJS", "dep_date": "2026-12-12"})]),
            completion(text="没有可用的查询结果。"),
        ])
        result = await run_travel_query(client, "deepseek-flash", catalog, "当天往返", now=NOW, same_day=True)
        assert [item.result["error"] for item in result.observations] == [
            "tool_not_available", "invalid_tool_arguments", "supplier_data_unavailable"]
        assert all("flyai__search_hotels" not in {tool["function"]["name"] for tool in call.kwargs["tools"]}
                   for call in create.await_args_list)
        hotel.assert_not_awaited()
        train.assert_not_called()

        create.side_effect = [completion(calls=[("train", "variflight__searchTrainTickets", {})])]
        with pytest.raises(ReActError, match="tool_call_limit_reached"):
            await run_travel_query(client, "deepseek-flash", catalog, "当天往返", now=NOW, max_calls=0)


@pytest.mark.parametrize("scenario", [train_to_station, hotel_to_transfer, same_day_and_invalid_calls],
                         ids=lambda scenario: scenario.__name__)
def test_react_tools(scenario):
    run(scenario())


def test_amap_rate_limit_retries_once_and_uses_query_budget(monkeypatch):
    async def scenario():
        async with sample_catalog() as (catalog, _, geocode, _, _):
            delay = AsyncMock()
            monkeypatch.setattr("backend.app.live_candidates.asyncio", Mock(sleep=delay))
            calls = SearchCalls(catalog, NOW)
            calls.remaining = 3
            tool = "amap__maps_geo"
            recovered = {"address": "限流测试点", "city": "上海"}
            assert (await calls.call_supplier(tool, recovered))["ok"]
            assert calls.remaining == 1 and not calls.rate_limited
            delay.assert_awaited_once_with(1)
            assert (await calls.call_supplier(tool, recovered))["ok"]
            assert geocode.call_count == 2

            unavailable = {"address": "持续限流测试点", "city": "上海"}
            assert await calls.call_supplier(tool, unavailable) == {"ok": False, "error": "amap_rate_limited"}
            assert calls.remaining == 0 and calls.rate_limited
            assert geocode.call_count == 3
            delay.assert_awaited_once_with(1)
    run(scenario())


@pytest.mark.parametrize("mode", ["authorized", "edited", "comparison"])
def test_live_react_time_alternative_retains_confirmed_version(mode):
    async def scenario():
        request, work = live_request(overnight=False)
        fx = LiveFixture(work, overnight=False)
        fx.model_definitions = Mock(return_value=[{"type": "function", "function": {"name": RAIL}}])
        model = Mock()
        settings = fx.service().settings
        proposed = work.replace(hour=7)
        edited = work.replace(hour=6, minute=59)
        edited_time = mode != "authorized"
        checked = False

        async def respond(**kwargs):
            nonlocal checked
            tools = {item["function"]["name"] for item in kwargs["tools"]}
            messages = kwargs["messages"]
            latest = messages[-1]
            if len(messages) == 2:
                assert TRY_TIME_WINDOW in tools
                return completion(calls=[(direction, RAIL, {"from_city": start, "to_city": end, "date": str(work.date())})
                    for direction, start, end in (("out", "北京", "上海"), ("back", "上海", "北京"))])
            if latest.get("tool_call_id") == "back":
                return completion(text="已取得去返程车次，进入校验。")
            if latest["role"] == "user":
                assert any(msg.get("tool_call_id") == "out" for msg in messages)
                diagnostics = json.loads(latest["content"].removeprefix("应用校验反馈："))
                assert diagnostics["time_filtered"] == {"earliest_departure": 1}
                assert diagnostics["supplier_candidates"] == {"outbound": 1, "return": 1}
                assert diagnostics["max_time_adjustments_minutes"] == ({} if edited_time else {"depart_earlier_minutes": 60})
                assert diagnostics["max_comparison_adjustments_minutes"] == {"depart_earlier_minutes": 180}
                checked = True
                return completion(calls=[("oversize", TRY_TIME_WINDOW, {"depart_earlier_minutes": 61})])
            result = json.loads(latest["content"])
            if latest["tool_call_id"] == "oversize":
                assert result["error"] == "time_adjustment_not_allowed"
                if not edited_time:
                    return completion(calls=[("trial", TRY_TIME_WINDOW, {"depart_earlier_minutes": 60})])
                if mode == "comparison":
                    return completion(calls=[("trial", TRY_TIME_WINDOW, {"comparison_only": True, "depart_earlier_minutes": 120})])
            else:
                assert result["data"]["feasible_plans"] == 1
            return completion(text="查询结束。")

        model.chat.completions.create = AsyncMock(side_effect=respond)
        async with flow_client(1) as (client, _, service):
            service.context.candidates = fx.service()
            assert (await client.post("/trips", json={"request": request.model_dump(mode="json")})).status_code == 201
            old = (await command(client, type="generate", command_id="original"))["payload"]["current_version"]
            confirmed = await command(client, type="confirm", command_id="confirm", expected_version_id=old["version_id"],
                                      plan_id=old["selected_plan_id"])
            old = confirmed["payload"]["current_version"]
            assert old["confirmed"]
            fx.calls.clear()
            service.context.candidates = LiveCandidates(settings, model, open_catalog=fx.open)
            service.context.interpreter = Mock(extract=AsyncMock(return_value=ExtractedCommand.model_validate({
                "intent": "modify", "patch": {"earliest_departure": proposed.isoformat()},
                "suggested_fields": ["earliest_departure"],
            })))
            await command(client, type="modify", command_id="review", expected_version_id=old["version_id"], message="调整出发")
            submitted = {"earliest_departure": edited.isoformat()} if edited_time else {}
            events = sse_events(await client.post("/trips/trip/commands", json={"type": "accept_input", "command_id": "approve",
                "request_patch": submitted, "allow_time_relaxation": True}))
            terminal = events[-2]["payload"]
            assert checked
            assert [name for name, _ in fx.calls].count(RAIL) == 2
            original_version = TripVersion.model_validate(old)
            assert TripVersion.model_validate(terminal["current_version"]) == original_version
            view = (await client.get("/trips/trip")).json()
            assert TripVersion.model_validate(view["current_version"]) == original_version
            assert view["request"]["earliest_departure"] == (edited if edited_time else proposed).isoformat()
            alternative = terminal["result"]["alternative"]
            assert TimeAlternative.model_validate(view["latest_result"]["alternative"]) == TimeAlternative.model_validate(alternative)
            assert alternative["comparison_only"] == edited_time
            before = edited if edited_time else proposed
            after = work.replace(hour=6, minute=5 if edited_time else 0)
            assert alternative["changes"] == [{"field": "earliest_departure", "before": before.isoformat(),
                                                "after": after.isoformat()}]
            assert any(event["payload"].get("stage") == "checking_time_alternative" for event in events)
            assert terminal["result"]["plans"] == []
            assert len(alternative["plans"]) == 1
    run(scenario())


@pytest.mark.parametrize("retry_route", [True, False])
def test_live_react_reports_and_can_fill_a_missing_route(retry_route):
    async def scenario():
        request, work = live_request(overnight=False)
        fx = LiveFixture(work, overnight=False)
        route_tool = "amap__maps_direction_driving"
        fx.model_definitions = Mock(return_value=[{"type": "function", "function": {"name": name}}
                                                 for name in (RAIL, route_tool)])
        supplier_call = fx.call
        failed_route = None

        async def call(name, arguments):
            nonlocal failed_route
            if name == route_tool and (failed_route is None or (not retry_route and arguments == failed_route)):
                failed_route = arguments
                return {"ok": False, "error": "tool_timeout"}
            return await supplier_call(name, arguments)

        async def respond(**kwargs):
            messages = kwargs["messages"]
            latest = messages[-1]
            if len(messages) == 2:
                return completion(calls=[(direction, RAIL, {"from_city": start, "to_city": end, "date": str(work.date())})
                    for direction, start, end in (("out", "北京", "上海"), ("back", "上海", "北京"))])
            if latest["role"] == "user":
                feedback = json.loads(latest["content"].removeprefix("应用校验反馈："))
                assert feedback["conflicts"] == ["missing_routes"]
                leg, = feedback["missing_routes"]
                assert leg["error"] == "tool_timeout"
                route_args = {"origin": fx.locations[leg["from"]], "destination": fx.locations[leg["to"]]}
                assert route_args == failed_route
                if retry_route:
                    return completion(calls=[("route", route_tool, route_args)])
            return completion(text="交给应用校验。")

        fx.call = call
        model = Mock()
        model.chat.completions.create = AsyncMock(side_effect=respond)
        provider = LiveCandidates(fx.service().settings, model, open_catalog=fx.open)
        _, result = await provider.search(request, previous=None, changed_fields=set(), now=NOW)
        assert result.alternative is None
        if retry_route:
            assert len(result.plans) == 1
            assert fx.calls.count((route_tool, failed_route)) == 1
        else:
            assert not result.plans
            assert "高德查询超时" in result.explanation
            assert f"{request.origin} → 北京南站" in result.explanation
            assert fx.calls.count((route_tool, failed_route)) == 0
        assert fx.sessions == ([('variflight', 'amap')] if retry_route else [('variflight', 'amap'), ('flyai',)])
    run(scenario())
