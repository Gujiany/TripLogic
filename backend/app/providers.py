"""FlyAI 只读酒店搜索；不把酒店展示价解释为房型级逐晚报价。

协议依据：官方 @fly-ai/flyai-cli 1.0.16 的 MCP tools/call。
不使用 CLI 内置试用凭据，不自动重试，不记录请求或响应正文。
"""
import json
import asyncio
import os
import shutil
import sys
import subprocess
import tempfile
from pathlib import Path
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse


from .schemas import HotelCandidate, HotelRecheck

BEIJING = timezone(timedelta(hours=8))


class HotelProviderError(ValueError):
    """仅携带稳定错误码，不能包含响应正文或凭据。"""


def decode_tool_result(result):
    if not isinstance(result, dict) or result.get("isError"):
        raise HotelProviderError("flyai_tool_error")
    data = result.get("structuredContent")
    if data is None:
        texts = [x.get("text", "") for x in result.get("content", []) if x.get("type") == "text"]
        try:
            data = json.loads("\n".join(texts))
        except (ValueError, TypeError):
            raise HotelProviderError("flyai_invalid_content") from None
    if not isinstance(data, dict) or type(data.get("status")) is not int or data["status"] != 0:
        raise HotelProviderError("flyai_business_error")
    items = data.get("data", {}).get("itemList") if isinstance(data.get("data"), dict) else None
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        raise HotelProviderError("flyai_invalid_items")
    return items


def _reference_cents(value):
    # 只接受明确的人民币展示价；“起”、范围价等不进行猜测。
    if not isinstance(value, str) or not re.fullmatch(r"[¥￥]\s*\d+(?:\.\d{1,2})?", value.strip()):
        return None
    try:
        return int(Decimal(value.strip()[1:].strip()) * 100)
    except InvalidOperation:
        return None


def normalize_hotel_result(items, *, city, checkin, checkout, queried_at):
    hotels, seen = [], set()
    for item in items:
        provider_id = item.get("shId")
        if not isinstance(provider_id, (str, int)) or isinstance(provider_id, bool):
            raise HotelProviderError("flyai_missing_hotel_id")
        provider_id = str(provider_id)
        if not provider_id.strip() or any(x.isspace() for x in provider_id):
            raise HotelProviderError("flyai_invalid_hotel_id")
        if provider_id in seen:
            continue
        seen.add(provider_id)
        address, name = item.get("address"), item.get("name")
        if not isinstance(address, str) or not address.strip() or not isinstance(name, str) or not name.strip():
            raise HotelProviderError("flyai_missing_hotel_identity")
        url = item.get("detailUrl") or item.get("jumpUrl")
        parsed = urlparse(url) if isinstance(url, str) else None
        valid_url = bool(parsed and parsed.scheme == "https" and not parsed.username
                         and parsed.hostname and (parsed.hostname == "router.feizhu.com" or any(
                             parsed.hostname == d or parsed.hostname.endswith("." + d)
                             for d in ("fliggy.com", "taobao.com", "alitrip.com"))))
        hotels.append(HotelCandidate(
            id=f"flyai:{provider_id}:{checkin}:{checkout}", provider="flyai", provider_id=provider_id,
            name=name, address=address, room="房型未提供", checkin=checkin, checkout=checkout,
            nightly_cents={}, unknown_costs=["hotel_nightly_price_unknown", "hotel_tax_unknown"],
            price_kind="reference" if _reference_cents(item.get("price")) is not None else "unknown",
            reference_price_cents=_reference_cents(item.get("price")), queried_at=queried_at,
            booking_url=url if valid_url else None, booking_kind="entry" if valid_url else "none",
            search_city=city))
    return hotels


class FlyAIHotels:
    def __init__(self, client):
        self.client = client

    async def search_hotels(self, *, city, checkin, checkout, max_price_cents=None, keywords=None, sort=None):
        if not city.strip() or checkin >= checkout:
            raise HotelProviderError("flyai_invalid_search")
        args = {"destName": city, "checkInDate": checkin.isoformat(),
                "checkOutDate": checkout.isoformat(), "size": 10}
        if max_price_cents is not None:
            # CLI 的 maxPrice 是整数元，向上取整避免漏掉满足分级上限的候选；代码另行核对。
            args["maxPrice"] = (max_price_cents + 99) // 100
        if keywords:
            args["keyWords"] = keywords
        if sort:
            args["sort"] = sort
        body = await self.client.search(args)
        items = decode_tool_result({"structuredContent": body})
        return normalize_hotel_result(items, city=city, checkin=checkin, checkout=checkout,
                                      queried_at=datetime.now(BEIJING))

    async def recheck_hotel(self, hotel):
        if not hotel.search_city or not hotel.provider_id:
            return HotelRecheck(hotel_id=hotel.id, status="unverified", reasons=["hotel_search_identity_missing"], checked_at=datetime.now(BEIJING))
        fresh = await self.search_hotels(city=hotel.search_city, checkin=hotel.checkin,
                                         checkout=hotel.checkout, keywords=hotel.name)
        current = next((x for x in fresh if x.provider_id == hotel.provider_id), None)
        # 搜索未命中不能等同于售罄；命中也无法验证房型报价和库存。
        reasons = ["hotel_room_quote_inventory_unverified"]
        status = "unverified"
        if current is None:
            reasons.append("hotel_not_in_search_results")
        elif (current.reference_price_cents, current.address, current.name) != (
                hotel.reference_price_cents, hotel.address, hotel.name):
            status, reasons = "changed", ["hotel_search_result_changed"]
        return HotelRecheck(hotel_id=hotel.id, status=status, reasons=reasons, checked_at=datetime.now(BEIJING))


class OfficialFlyAIClient:
    """固定版本官方 CLI 处理 FlyAI 客户端协议；密钥不进入命令行或输出。"""
    def __init__(self, key):
        self.key = key

    async def search(self, args):
        node = shutil.which("node")
        cli = Path(__file__).resolve().parents[1] / "node_modules/@fly-ai/flyai-cli/dist/flyai-bundle.cjs"
        if not node or not cli.is_file():
            raise HotelProviderError("flyai_cli_not_installed")
        flags = {"destName": "--dest-name", "checkInDate": "--check-in-date",
                 "checkOutDate": "--check-out-date", "maxPrice": "--max-price", "keyWords": "--key-words",
                 "sort": "--sort"}
        argv = [node, str(cli), "search-hotel"]
        for name, flag in flags.items():
            if name in args:
                argv.extend([flag, str(args[name])])
        env = {k: v for k, v in os.environ.items() if k.upper() in
               {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"}}
        env["FLYAI_API_KEY"] = self.key.get_secret_value()
        # Psycopg 在 Windows 使用 SelectorEventLoop，不支持 asyncio subprocess。
        # 用临时输出流避免 PIPE 堵塞；异步轮询支持取消，输出不进入日志或仓库。
        with tempfile.TemporaryFile() as output:
            try:
                process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.DEVNULL,
                    **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
            except OSError:
                raise HotelProviderError("flyai_cli_start_failed") from None
            try:
                async with asyncio.timeout(45):
                    while process.poll() is None:
                        await asyncio.sleep(0.05)
            except TimeoutError:
                raise HotelProviderError("flyai_timeout") from None
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
            if process.returncode != 0:
                raise HotelProviderError("flyai_request_failed")
            output.seek(0)
            try:
                return json.load(output)
            except (ValueError, UnicodeError):
                raise HotelProviderError("flyai_invalid_content") from None


@asynccontextmanager
async def open_flyai(settings):
    # 没有常驻子进程；每次查询自行关闭，取消／超时会终止子进程。
    yield FlyAIHotels(OfficialFlyAIClient(settings.flyai_api_key))
