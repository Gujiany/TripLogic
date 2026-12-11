"""Manual supplier probes and the P2.2 ReAct verification entry point."""
import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.interpreter import InterpretationError, create_model_client
from backend.app.live_candidates import SearchCalls
from backend.app.mcp_tools import MCPSetupError, open_mcp_tools
from backend.app.providers import BEIJING
from backend.app.react import ReActError, run_travel_query
from backend.app.schemas import HotelCandidate
from backend.app.settings import Settings


async def run_probe(args, settings: Settings) -> int:
    if args.provider == "react":
        if not settings.model_enabled:
            raise InterpretationError("model_not_enabled")
        providers = ("variflight", "amap") if args.same_day else ("variflight", "amap", "flyai")
        async with create_model_client(settings) as model, open_mcp_tools(settings, providers) as catalog:
            result = await run_travel_query(model, settings.model_name, catalog, args.message,
                                            now=datetime.now(BEIJING), same_day=args.same_day)
        for observation in result.observations:
            status = "ok" if observation.result["ok"] else observation.result["error"]
            print(f"{observation.name}: {status}")
        print(result.message)
        return 0

    if args.provider == "variflight":
        tomorrow = (datetime.now(BEIJING) + timedelta(days=1)).date().isoformat()
        provider, name = "variflight", "searchTrainTickets"
        parameters = {"from_city": "上海", "to_city": "杭州", "date": tomorrow}
    elif args.provider == "amap":
        provider, name = "amap", "maps_geo"
        parameters = {"address": "上海虹桥站", "city": "上海"}
    else:
        provider, name = "flyai", "search_hotels"
        parameters = {"city": args.city, "checkin": args.check_in, "checkout": args.check_out}
        if args.max_price is not None:
            parameters["max_price_cents"] = args.max_price * 100
    async with open_mcp_tools(settings, (provider,)) as catalog:
        result = await catalog.call(f"{provider}__{name}", parameters)
        if result["ok"] and provider == "flyai":
            hotels = [HotelCandidate.model_validate(item) for item in result["data"]["hotels"]]
            recheck = (await SearchCalls(catalog, datetime.now(BEIJING)).recheck_hotel(hotels[0], args.city)
                       if args.recheck and hotels else None)
    if not result["ok"]:
        print(f"{name}: {result['error']}")
        return 1
    if provider != "flyai":
        print(f"{name}: isError=false")
        print(json.dumps(result["data"], ensure_ascii=False, indent=2))
        return 0

    print(f"FlyAI MCP：{len(hotels)} 个酒店；展示价仅供参考")
    print("provider_ids:", [h.provider_id for h in hotels])
    print("reference_price_count:", sum(h.reference_price_cents is not None for h in hotels))
    print("entry_link_count:", sum(h.booking_url is not None for h in hotels))
    if recheck:
        print("recheck:", recheck.status, recheck.booking_kind)
    return 0


async def main() -> int:
    parser = argparse.ArgumentParser(description="手动查询验证，会使用供应商额度")
    parser.add_argument("--provider", choices=("variflight", "amap", "hotel", "react"), required=True)
    parser.add_argument("--city")
    parser.add_argument("--check-in")
    parser.add_argument("--check-out")
    parser.add_argument("--max-price", type=int)
    parser.add_argument("--recheck", action="store_true")
    parser.add_argument("--message", help="ReAct 查询的自然语言需求")
    parser.add_argument("--same-day", action="store_true", help="明确当天往返，查询范围只含交通和地图")
    args = parser.parse_args()
    if args.provider == "hotel" and not all((args.city, args.check_in, args.check_out)):
        parser.error("hotel 需要 --city、--check-in、--check-out")
    if args.provider == "react" and not args.message:
        parser.error("react 需要 --message")
    logging.disable(logging.CRITICAL)
    try:
        return await run_probe(args, Settings())
    except (InterpretationError, MCPSetupError, ReActError) as exc:
        print(f"{args.provider} 失败：{exc}")
    except Exception as exc:
        print(f"{args.provider} 失败：{type(exc).__name__}")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
