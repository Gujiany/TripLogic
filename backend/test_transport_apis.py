import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

load_dotenv(Path(__file__).with_name(".env"), override=True)

# 高德的 Key 在 URL 中，避免库日志输出带 Key 的请求地址。
logging.disable(logging.CRITICAL)


def get_key(name):
    value = os.getenv(name, "").strip()
    if not value or value.startswith("替换"):
        raise ValueError(f"请在 .env 中填写 {name}")
    return value


async def call_tool(label, url, headers, tool_name, arguments):
    async with httpx.AsyncClient(
        headers=headers, timeout=60
    ) as client:
        async with streamable_http_client(
            url, http_client=client
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()

                tools = (await session.list_tools()).tools
                names = [tool.name for tool in tools]

                if tool_name not in names:
                    print(f"{label}：未发现 {tool_name}")
                    print("可用工具：", names)
                    return

                result = await session.call_tool(
                    tool_name, arguments=arguments
                )

                print(f"\n{label}：isError={result.isError}")
                print(result.model_dump_json(indent=2))


async def test_variflight():
    tomorrow = (
        datetime.now(timezone(timedelta(hours=8)))
        + timedelta(days=1)
    ).date().isoformat()

    await call_tool(
        label="飞常准火车票查询",
        url="https://ai.variflight.com/servers/tripmatch/mcp",
        headers={"X-API-Key": get_key("VARIFLIGHT_API_KEY")},
        tool_name="searchTrainTickets",
        arguments={
            "from_city": "上海",
            "to_city": "杭州",
            "date": tomorrow,
        },
    )


async def test_amap():
    query = urlencode({"key": get_key("AMAP_MAPS_API_KEY")})

    await call_tool(
        label="高德地理编码",
        url=f"https://mcp.amap.com/mcp?{query}",
        headers={},
        tool_name="maps_geo",
        arguments={
            "address": "上海虹桥站",
            "city": "上海",
        },
    )


async def main():
    for test in (test_variflight, test_amap):
        try:
            await test()
        except Exception as exc:
            # 不直接打印异常正文，避免高德 URL 中的 Key 泄露。
            print(f"{test.__name__} 失败：{type(exc).__name__}")


if __name__ == "__main__":
    asyncio.run(main())