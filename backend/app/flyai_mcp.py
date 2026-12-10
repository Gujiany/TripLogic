"""Expose the existing FlyAI hotel search over MCP inside the application process."""
from datetime import date
from typing import Literal

from mcp.server.fastmcp import FastMCP

from .providers import FlyAIHotels
from .schemas import Cents, Contract, HotelCandidate, Text


class HotelSearchResult(Contract):
    hotels: list[HotelCandidate]


def create_flyai_server(provider: FlyAIHotels) -> FastMCP:
    server = FastMCP("TripLogic FlyAI", stateless_http=True, json_response=True)

    @server.tool()
    async def search_hotels(city: Text, checkin: date, checkout: date,
                            max_price_cents: Cents | None = None,
                            keywords: Text | None = None,
                            sort: Literal["price_asc", "distance_asc", "rate_desc"] | None = None) -> HotelSearchResult:
        """按城市和入住、离店日期查询酒店。金额参数为人民币分；展示价仅供参考。"""
        hotels = await provider.search_hotels(city=city, checkin=checkin, checkout=checkout,
                                              max_price_cents=max_price_cents, keywords=keywords, sort=sort)
        return HotelSearchResult(hotels=hotels)

    return server
