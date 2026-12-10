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
from backend.app.mcp_tools import LOCAL_MCP_URL, MCPTools, connect_mcp
from backend.app.providers import FlyAIHotels
from backend.app.react import ReActError, run_travel_query
from backend.tests.test_p2_candidates import ITEM
from test_p1_flow import run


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
                                        "查询明天往返杭州的高铁并定位到达站", now=NOW)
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
