"""One catalog and calling convention for the three read-only travel providers."""
import asyncio
import json
from ast import literal_eval
from collections.abc import Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import httpx
from jsonschema.validators import validator_for
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent, Tool

from .flyai_mcp import create_flyai_server
from .providers import open_flyai
from .settings import Settings


ALLOWED_TOOLS = {
    "variflight": {"searchTrainTickets", "searchTrainStations", "searchFlightsByDepArr",
                   "searchFlightsByNumber", "getFlightPriceByCities", "flightHappinessIndex",
                   "getFlightAndTrainTransferInfo"},
    "amap": {"maps_geo", "maps_direction_driving", "maps_direction_walking",
             "maps_direction_transit_integrated", "maps_text_search", "maps_search_detail"},
    "flyai": {"search_hotels"},
}
VARIFLIGHT_URL = "https://ai.variflight.com/servers/tripmatch/mcp"
AMAP_URL = "https://mcp.amap.com/mcp"
LOCAL_MCP_URL = "http://127.0.0.1:8000/mcp"
REQUEST_TIMEOUT = 55
AMAP_RATE_LIMIT_CODES = {"10014", "10019", "10020", "10021"}
MAX_TRIPMATCH_RESPONSE_CHARS = 2_000_000
TRIPMATCH_TEXT_PREFIX = {"variflight__searchTrainTickets": "Train tickets: ",
                         "variflight__getFlightPriceByCities": "Flight prices: ",
                         "variflight__flightHappinessIndex": "Flight happiness index: "}


class MCPSetupError(ValueError):
    """Stable setup error without supplier URLs or credentials."""


def _tripmatch_data(body: str, *, train: bool) -> dict:
    # The real Tripmatch endpoints return prefixed Python literals in TextContent.
    if len(body) > MAX_TRIPMATCH_RESPONSE_CHARS:
        return {"ok": False, "error": "tool_response_too_large"}
    try:
        payload = literal_eval(body)
    except (SyntaxError, ValueError, RecursionError):
        return {"ok": False, "error": "invalid_tool_response"}
    if not isinstance(payload, dict) or payload.get("code") != 200:
        return {"ok": False, "error": "tool_execution_error"}
    rows = payload.get("data")
    if train:
        if not isinstance(rows, dict) or rows.get("code") != 0:
            return {"ok": False, "error": "tool_execution_error"}
        rows = rows.get("data")
    elif isinstance(rows, dict) and rows.get("error_code"):
        return {"ok": False, "error": "supplier_data_unavailable"}
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return {"ok": False, "error": "invalid_tool_response"}
    return {"ok": True, "data": rows}


class AmapTransport(httpx.AsyncHTTPTransport):
    """Insert the query credential below HTTPX's request logging boundary."""

    def __init__(self, key: str):
        super().__init__(trust_env=False)
        self._key = key

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        authenticated = httpx.Request(request.method, request.url.copy_merge_params({"key": self._key}),
                                      headers=request.headers, stream=request.stream,
                                      extensions=request.extensions)
        return await super().handle_async_request(authenticated)


@asynccontextmanager
async def connect_mcp(url: str, http_client: httpx.AsyncClient):
    async with streamable_http_client(url, http_client=http_client) as (read, write, _):
        async with ClientSession(read, write) as session:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                await session.initialize()
            yield session


@dataclass(frozen=True)
class MCPTool:
    provider: str
    definition: Tool
    session: ClientSession

    @property
    def name(self) -> str:
        return f"{self.provider}__{self.definition.name}"

    def model_definition(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name,
            "description": self.definition.description or self.definition.name,
            "parameters": self.definition.inputSchema,
        }}


class MCPTools:
    def __init__(self):
        self._tools: dict[str, MCPTool] = {}

    async def discover(self, provider: str, session: ClientSession) -> None:
        cursor = None
        while True:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                page = await session.list_tools(cursor=cursor)
            for definition in page.tools:
                if definition.name in ALLOWED_TOOLS[provider]:
                    tool = MCPTool(provider, definition, session)
                    self._tools[tool.name] = tool
            cursor = page.nextCursor
            if not cursor:
                break

    def model_definitions(self, *, include_hotels: bool = True) -> list[dict]:
        return [tool.model_definition() for tool in self._tools.values()
                if include_hotels or tool.provider != "flyai"]

    async def call(self, name: str, arguments: dict) -> dict:
        tool = self._tools.get(name)
        if tool is None:
            return {"ok": False, "error": "unknown_tool"}
        schema = tool.definition.inputSchema
        if not validator_for(schema)(schema).is_valid(arguments):
            return {"ok": False, "error": "invalid_tool_arguments"}
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                result = await tool.session.call_tool(tool.definition.name, arguments=arguments)
        except TimeoutError:
            return {"ok": False, "error": "tool_timeout"}
        except Exception:
            return {"ok": False, "error": "tool_transport_error"}
        texts = [block.text for block in result.content if isinstance(block, TextContent)]
        if result.isError or (result.structuredContent is None
                              and any(text.lstrip().startswith("Error executing tool") for text in texts)):
            error = "tool_execution_error"
            if tool.provider == "amap" and any("QPS_HAS_EXCEEDED_THE_LIMIT" in part for part in texts):
                error = "amap_rate_limited"
            return {"ok": False, "error": error}
        if result.structuredContent is not None:
            if tool.provider == "amap" and str(result.structuredContent.get("infocode")) in AMAP_RATE_LIMIT_CODES:
                return {"ok": False, "error": "amap_rate_limited"}
            return {"ok": True, "data": result.structuredContent}
        if not texts:
            return {"ok": False, "error": "tool_execution_error"}
        content = "\n".join(texts)
        prefix = TRIPMATCH_TEXT_PREFIX.get(name)
        if prefix and content.startswith(prefix):
            return _tripmatch_data(content.removeprefix(prefix), train=name == "variflight__searchTrainTickets")
        try:
            data = json.loads(content)
        except ValueError:
            data = content
        if tool.provider == "amap" and isinstance(data, dict) and str(data.get("infocode")) in AMAP_RATE_LIMIT_CODES:
            return {"ok": False, "error": "amap_rate_limited"}
        return {"ok": True, "data": data}


@asynccontextmanager
async def open_mcp_tools(settings: Settings, providers: Iterable[str]):
    """Open discovery and execution sessions for a single query run."""
    catalog = MCPTools()
    async with AsyncExitStack() as stack:
        for provider in providers:
            if provider == "flyai":
                if not settings.flyai_api_key:
                    raise MCPSetupError("flyai_key_missing")
                hotels = await stack.enter_async_context(open_flyai(settings))
                server = create_flyai_server(hotels)
                app = server.streamable_http_app()
                await stack.enter_async_context(server.session_manager.run())
                client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=REQUEST_TIMEOUT)
                url = LOCAL_MCP_URL
            elif provider == "amap":
                if not settings.amap_maps_api_key:
                    raise MCPSetupError("amap_key_missing")
                client = httpx.AsyncClient(transport=AmapTransport(settings.amap_maps_api_key.get_secret_value()),
                                           timeout=REQUEST_TIMEOUT, trust_env=False)
                url = AMAP_URL
            elif provider == "variflight":
                if not settings.variflight_api_key:
                    raise MCPSetupError("variflight_key_missing")
                client = httpx.AsyncClient(headers={"X-API-Key": settings.variflight_api_key.get_secret_value()},
                                           timeout=REQUEST_TIMEOUT, trust_env=False)
                url = VARIFLIGHT_URL
            else:
                raise MCPSetupError("unknown_provider")
            await stack.enter_async_context(client)
            session = await stack.enter_async_context(connect_mcp(url, client))
            await catalog.discover(provider, session)
        yield catalog
