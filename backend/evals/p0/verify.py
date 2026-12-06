"""Offline fixture oracle. No network, LLM, persistence or production API implementation."""
import copy
import itertools
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path


def dt(value):
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() == timedelta(hours=8), value
    return parsed


def minutes(value):
    return timedelta(minutes=value)


def evaluate(request, snapshot, previous=None):
    """Enumerate the small, symmetric fixture routes; keep uncertain plans separate."""
    missing = [key for key in ("origin", "return_to", "destination", "work_address",
                               "earliest_departure", "latest_return", "work_slots")
               if not request.get(key)]
    if missing:
        return {"status": "needs_input", "missing": missing, "plans": []}
    start, deadline = dt(request["earliest_departure"]), dt(request["latest_return"])
    slots = [(dt(s["start"]), dt(s["end"])) for s in request["work_slots"]]
    if start >= deadline or any(a >= b or a.date() != b.date() for a, b in slots):
        return {"status": "invalid_input", "plans": []}
    if slots != sorted(slots) or any(b > c for (_, b), (c, _) in zip(slots, slots[1:])):
        return {"status": "invalid_input", "plans": []}
    routes, buffers = snapshot["routes"], request["buffers"]
    preferences = {**request["preferences"], **request["trip_overrides"]}
    feasible, uncertain, approval, conflicts = [], [], [], set()
    outs = [t for t in snapshot["transport"] if t["direction"] == "outbound"]
    backs = [t for t in snapshot["transport"] if t["direction"] == "return"]
    for out, back in itertools.product(outs, backs):
        if out["to"] != back["from"] or out["from"] != back["to"]:
            continue
        entry_out = buffers[out["mode"] + "_entry"]
        entry_back = buffers[back["mode"] + "_entry"]
        arrival = dt(out["arrive"]) + minutes(buffers[out["mode"] + "_exit"])
        home = dt(back["arrive"]) + minutes(buffers[back["mode"] + "_exit"] + routes["origin_station"]["minutes"])
        overnight = arrival.date() < slots[-1][1].date()
        hotels = snapshot["hotels"] if overnight else [None]
        for hotel in hotels:
            ids = [out["id"], back["id"]] + ([hotel["id"]] if hotel else [])
            if not set(request["locked_ids"]).issubset(ids):
                conflicts.add("locked_ids")
                continue
            if start + minutes(routes["origin_station"]["minutes"] + entry_out) > dt(out["depart"]):
                conflicts.add("departure_buffer")
                continue
            if slots[-1][1] + minutes(routes["station_work"]["minutes"] + entry_back) > dt(back["depart"]):
                conflicts.add("return_buffer")
                continue
            if home > deadline:
                conflicts.add("latest_return")
                continue
            unknown = list(out["unknown_costs"] + back["unknown_costs"])
            prices = [out["price_cents"], back["price_cents"]]
            if hotel:
                checkin, checkout = date.fromisoformat(hotel["checkin"]), date.fromisoformat(hotel["checkout"])
                if checkin != arrival.date() or checkout != slots[-1][1].date() or checkin >= checkout:
                    conflicts.add("hotel_dates")
                    continue
                at_hotel = arrival + minutes(routes["station_hotel"]["minutes"])
                ready = max(at_hotel, datetime.combine(checkin, time(14), tzinfo=start.tzinfo))
                if ready.date() != checkin or ready.time() > time(23, 59):
                    conflicts.add("hotel_checkin")
                    continue
                hotel_work = minutes(routes["hotel_work"]["minutes"])
                if ready + hotel_work + minutes(buffers["work"]) > slots[0][0]:
                    conflicts.add("work_buffer")
                    continue
                if any(end + hotel_work * 2 + minutes(buffers["work"]) > nxt
                       for (_, end), (nxt, _) in zip(slots, slots[1:])):
                    conflicts.add("work_buffer")
                    continue
                nights = [(checkin + timedelta(days=i)).isoformat() for i in range((checkout-checkin).days)]
                nightly = [hotel["nightly_cents"].get(n) for n in nights]
                prices.extend(nightly)
                unknown.extend(hotel["unknown_costs"])
                if request["hotel_cap_cents"] is not None and any(p is not None and p > request["hotel_cap_cents"] for p in nightly):
                    conflicts.add("hotel_cap")
                    continue
                used_routes = routes.values()
            else:
                if arrival + minutes(routes["station_work"]["minutes"] + buffers["work"]) > slots[0][0]:
                    conflicts.add("work_buffer")
                    continue
                nightly = []
                used_routes = [routes["origin_station"], routes["station_work"]]
            prices.extend(None if r["cost_cents"] is None else r["cost_cents"] * r["uses"] for r in used_routes)
            if any(p is None for p in prices):
                unknown.append("missing_price")
            subtotal = sum(p for p in prices if p is not None)
            # A known subtotal alone can prove a hard budget violation.
            if request["budget_hard"] and request["budget_cents"] is not None and subtotal > request["budget_cents"]:
                conflicts.add("budget")
                continue
            plan = {"id": "|".join([out["id"], back["id"], hotel["id"] if hotel else "-"]),
                    "transport_ids": [out["id"], back["id"]], "hotel_id": hotel["id"] if hotel else None,
                    "known_subtotal_cents": subtotal, "total_cents": None if unknown else subtotal,
                    "unknown_costs": sorted(set(unknown)), "arrival_home": home.isoformat(),
                    "door_minutes": int(((slots[0][0]-start)+(home-slots[-1][1])).total_seconds()/60),
                    "commute_minutes": routes["hotel_work" if hotel else "station_work"]["minutes"],
                    "preference_penalty": sum(t["mode"] != preferences.get("transport") for t in (out, back))
                    if preferences.get("transport") in ("rail", "air") else 0}
            if unknown or request["policy"]["status"] == "unknown":
                if request["policy"]["status"] == "unknown":
                    conflicts.add("policy_unknown")
                uncertain.append(plan)
            elif request["policy"].get("hotel_cap_cents") is not None and any(p > request["policy"]["hotel_cap_cents"] for p in nightly):
                conflicts.add("policy")
                approval.append(plan)
            else:
                feasible.append(plan)
    ranking = {"time": "door_minutes", "commute": "commute_minutes"}.get(preferences.get("ranking"), "total_cents")
    feasible.sort(key=lambda p: (p["preference_penalty"], p[ranking], p["id"]))
    status = ("data_unavailable" if not snapshot["complete"] else "feasible" if feasible
              else "data_unavailable" if uncertain else "awaiting_approval" if approval else "infeasible")
    result = {"status": status, "plans": feasible if snapshot["complete"] else [],
              "uncertain": uncertain, "approval": approval, "conflicts": sorted(conflicts),
              "preferences": preferences, "preserve": status != "feasible",
              "version": (previous["version"] + 1 if status == "feasible" else previous["version"]) if previous else 1,
              "confirmed": previous["confirmed"] if previous and status != "feasible" else False}
    return result


def resolve(data, case):
    request = copy.deepcopy(data["defaults"])
    if "base" in case:
        request.update(resolve(data, next(c for c in data["cases"] if c["id"] == case["base"]))[0])
    request.update(copy.deepcopy(case["request"]))
    snapshot = copy.deepcopy(data["snapshots"][case["snapshot"]])
    for key, table in (("transport_ids", "transport"), ("hotel_ids", "hotels")):
        if key in case:
            snapshot[table] = [x for x in snapshot[table] if x["id"] in case[key]]
    if "complete" in case:
        snapshot["complete"] = case["complete"]
    return request, snapshot


def verify(data):
    assert data["version"] == "fixture-v1" and data["data_kind"] == "synthetic"
    dt(data["queried_at"])
    for snapshot in data["snapshots"].values():
        ids = [x["id"] for x in snapshot["transport"] + snapshot["hotels"]]
        assert len(ids) == len(set(ids))
        for t in snapshot["transport"]:
            assert dt(t["depart"]) < dt(t["arrive"])
            assert t["price_cents"] is None or type(t["price_cents"]) is int and t["price_cents"] >= 0
    for case in data["cases"]:
        request, snapshot = resolve(data, case)
        before = copy.deepcopy((request, snapshot, case.get("previous")))
        result = evaluate(request, snapshot, case.get("previous"))
        expected = case["expected"]
        assert result["status"] == expected["status"], (case["id"], result)
        assert (request, snapshot, case.get("previous")) == before, "input mutated"
        for key in ("missing", "version", "confirmed", "preserve"):
            if key in expected:
                assert result[key] == expected[key], (case["id"], key)
        if "conflict" in expected:
            assert expected["conflict"] in result["conflicts"], case["id"]
        if "best" in expected:
            best = result["plans"][0]
            assert best["id"] == expected["best"], (case["id"], best)
            assert best["total_cents"] == expected["total_cents"], case["id"]
            if "door_minutes" in expected:
                assert best["door_minutes"] == expected["door_minutes"]
            if "feasible_count" in expected:
                assert len(result["plans"]) == expected["feasible_count"]
            assert set(request["locked_ids"]).issubset(best["transport_ids"] + [best["hotel_id"]])
        if expected.get("unknown_total"):
            assert result["uncertain"][0]["total_cents"] is None
            assert result["uncertain"][0]["known_subtotal_cents"] == expected["known_subtotal_cents"]
        if case.get("previous"):
            for locked in request["locked_ids"]:
                table = "transport" if locked in case["previous"]["transport_ids"] else "hotels"
                original = next(x for x in data["snapshots"][case["snapshot"]][table] if x["id"] == locked)
                assert original == next(x for x in snapshot[table] if x["id"] == locked)
        print("PASS", case["id"], result["status"])
    # Boundary probes use one fully known pair so missing airfare cannot mask failures.
    request, snapshot = resolve(data, data["cases"][0])
    snapshot["transport"] = snapshot["transport"][:2]
    request["earliest_departure"] = "2026-12-10T05:45:00+08:00"
    request["work_slots"][0]["start"] = "2026-12-10T09:45:00+08:00"
    request["latest_return"] = "2026-12-10T21:15:00+08:00"
    request["budget_cents"] = 30000
    assert evaluate(request, snapshot)["status"] == "feasible"
    for field, value, conflict in (
        ("earliest_departure", "2026-12-10T05:46:00+08:00", "departure_buffer"),
        ("latest_return", "2026-12-10T21:14:00+08:00", "latest_return"),
        ("budget_cents", 29999, "budget"),
    ):
        altered = copy.deepcopy(request)
        altered[field] = value
        result = evaluate(altered, snapshot)
        assert result["status"] == "infeasible" and conflict in result["conflicts"]
    for slot_key, value, conflict in (("start", "2026-12-10T09:44:00+08:00", "work_buffer"),
                                      ("end", "2026-12-10T17:46:00+08:00", "return_buffer")):
        altered = copy.deepcopy(request)
        altered["work_slots"][0][slot_key] = value
        assert conflict in evaluate(altered, snapshot)["conflicts"]
    print("PASS boundaries: equality, departure, arrival, return, home, budget")
    request, snapshot = resolve(data, data["cases"][1])
    snapshot["hotels"] = snapshot["hotels"][:1]
    del snapshot["hotels"][0]["nightly_cents"]["2026-12-10"]
    result = evaluate(request, snapshot)
    assert result["status"] == "data_unavailable" and not result["plans"]
    assert all(p["total_cents"] is None for p in result["uncertain"])
    request, snapshot = resolve(data, data["cases"][0])
    request["work_slots"][0]["end"] = request["work_slots"][0]["start"]
    assert evaluate(request, snapshot)["status"] == "invalid_input"
    print("PASS missing nightly price and invalid work interval")


if __name__ == "__main__":
    verify(json.loads(Path(__file__).with_name("fixtures.json").read_text(encoding="utf-8")))
