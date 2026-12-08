"""固定回归 + 真 LangGraph；仓库替身/内存 saver 不证明跨进程持久化。

模型协议测试只使用 HTTPX MockTransport，不访问网络、不消费额度。
"""
import copy
import json
import unittest
from datetime import datetime
from pathlib import Path

import httpx
from langgraph.checkpoint.memory import InMemorySaver

from backend.app.api import ServiceError
from backend.app.candidates import CandidateUnavailable, load_fixed_snapshot, match_snapshot
from backend.app.interpreter import ExtractedCommand, InterpretationError, Interpreter
from backend.app.nodes import WorkflowContext
from backend.app.planner import plan_trip
from backend.app.preferences import merge_preferences
from backend.app.schemas import (CandidateSnapshot, PlanResult, PlanStatus, Preferences,
                                 TripCommand, TripRequest, TripVersion, TripView)
from backend.app.settings import Settings
from backend.app.workflow import build_graph, resume_trip, start_trip
from backend.evals.p0.verify import resolve

DATA = json.loads((Path(__file__).parents[1] / "evals/p0/fixtures.json").read_text("utf-8"))


def sample(index=0):
    request, snapshot = resolve(DATA, DATA["cases"][index])
    request["confirmed_fields"] = list(request)
    return TripRequest.model_validate(request), CandidateSnapshot.model_validate({
        **snapshot, "snapshot_id": DATA["cases"][index]["snapshot"],
        **{key: DATA[key] for key in ("data_kind", "source", "queried_at", "valid_until")}})


def previous_version(request, snapshot, old):
    base = request.model_copy(deep=True)
    base.hotel_cap_cents = None
    base.locked_ids = []
    base.policy.hotel_cap_cents = None
    result = plan_trip(base, snapshot)
    selected = "|".join([*old["transport_ids"], old["hotel_id"] or "-"])
    return TripVersion(user_id="u", thread_id="t", trip_id="trip", run_id="old-run",
        version_id="old-version", version=old["version"], created_at=DATA["queried_at"],
        request=base, snapshot=snapshot.model_copy(deep=True), result=result, selected_plan_id=selected,
        confirmed=old["confirmed"])


class PlannerTests(unittest.TestCase):
    def test_all_p0_cases_against_existing_assertions(self):
        for i, case in enumerate(DATA["cases"]):
            with self.subTest(case=case["id"]):
                request, snapshot = sample(i)
                before = copy.deepcopy((request, snapshot))
                previous = previous_version(request, snapshot, case["previous"]) if case.get("previous") else None
                result = plan_trip(request, snapshot, previous)
                expected = case["expected"]
                self.assertEqual(result.status.value, expected["status"])
                self.assertEqual((request, snapshot), before)
                if "missing" in expected:
                    self.assertEqual(result.missing, expected["missing"])
                if "conflict" in expected:
                    self.assertIn(expected["conflict"], result.conflicts)
                if "best" in expected:
                    self.assertEqual(result.plans[0].id, expected["best"])
                    self.assertEqual(result.plans[0].total_cents, expected["total_cents"])
                if "feasible_count" in expected:
                    self.assertEqual(len(result.plans), expected["feasible_count"])
                if "door_minutes" in expected:
                    self.assertEqual(result.plans[0].door_minutes, expected["door_minutes"])
                if expected.get("unknown_total"):
                    self.assertIsNone(result.uncertain[0].total_cents)
                    self.assertEqual(result.uncertain[0].known_subtotal_cents, expected["known_subtotal_cents"])

    def test_equal_boundaries_and_one_unit_violations(self):
        request, snapshot = sample()
        snapshot.transport = snapshot.transport[:2]
        data = request.model_dump(mode="json")
        data.update(earliest_departure="2026-12-10T05:45:00+08:00",
                    latest_return="2026-12-10T21:15:00+08:00", budget_cents=30000)
        data["work_slots"][0]["start"] = "2026-12-10T09:45:00+08:00"
        self.assertEqual(plan_trip(data, snapshot).status, PlanStatus.FEASIBLE)
        for key, value, conflict in (
            ("earliest_departure", "2026-12-10T05:46:00+08:00", "departure_buffer"),
            ("latest_return", "2026-12-10T21:14:00+08:00", "latest_return"),
            ("budget_cents", 29999, "budget"),
        ):
            with self.subTest(key=key):
                self.assertIn(conflict, plan_trip({**data, key: value}, snapshot).conflicts)
        for key, value, conflict in (
            ("start", "2026-12-10T09:44:00+08:00", "work_buffer"),
            ("end", "2026-12-10T17:46:00+08:00", "return_buffer"),
        ):
            changed = copy.deepcopy(data)
            changed["work_slots"][0][key] = value
            self.assertIn(conflict, plan_trip(changed, snapshot).conflicts)
        changed = copy.deepcopy(data)
        changed["work_slots"][0]["end"] = changed["work_slots"][0]["start"]
        self.assertEqual(plan_trip(changed, snapshot).status, PlanStatus.INVALID_INPUT)

    def test_missing_night_routes_and_changed_lock(self):
        request, snapshot = sample(1)
        snapshot.hotels = snapshot.hotels[:1]
        del snapshot.hotels[0].nightly_cents[next(iter(snapshot.hotels[0].nightly_cents))]
        self.assertEqual(plan_trip(request, snapshot).status, PlanStatus.DATA_UNAVAILABLE)
        request, snapshot = sample(4)
        old = previous_version(request, snapshot, DATA["cases"][4]["previous"])
        snapshot.transport[0].price_cents += 1
        result = plan_trip(request, snapshot, old)
        self.assertIn("locked_content", result.conflicts)
        self.assertNotEqual(result.status, PlanStatus.FEASIBLE)
        snapshot.routes.clear()
        self.assertEqual(plan_trip(request, snapshot, old).status, PlanStatus.DATA_UNAVAILABLE)

    def test_preference_serialization_and_soft_preference(self):
        request, snapshot = sample()
        restored = TripRequest.model_validate_json(request.model_dump_json())
        self.assertEqual(merge_preferences(restored.preferences, restored.trip_overrides).transport, "rail")
        restored.trip_overrides = Preferences(transport=None)
        restored = TripRequest.model_validate_json(restored.model_dump_json())
        self.assertIsNone(merge_preferences(restored.preferences, restored.trip_overrides).transport)
        restored.trip_overrides = Preferences(transport="air")
        # 唯一可行的是高铁，软偏好不能将它剔除。
        snapshot.transport = snapshot.transport[:2]
        self.assertEqual(plan_trip(restored, snapshot).status, PlanStatus.FEASIBLE)
        self.assertEqual(request.preferences.transport, "rail")

    def test_fixed_scope_is_not_generic_search(self):
        request, _ = sample()
        self.assertEqual(match_snapshot(request).snapshot_id, "day")
        request.destination = "广州"
        with self.assertRaises(CandidateUnavailable):
            match_snapshot(request)


class RepositoryStub:
    """模拟事务约束供节点测试；真实事务/并发/重启验收留给第三步。"""
    def __init__(self, request):
        self.view = TripView(user_id="u", thread_id="t", trip_id="trip", status="created", request=request)
        self.commits = {}
        self.fail_after_commit = False

    async def load_trip(self, user_id, trip_id):
        return self.view.model_copy(deep=True)

    async def load_preferences(self, user_id, scope):
        return Preferences(transport="rail", ranking="cost")

    async def commit_version(self, version, expected_version_id, command_id):
        if command_id in self.commits:
            return self.commits[command_id]
        current = self.view.current_version
        if (current.version_id if current else None) != expected_version_id:
            raise ServiceError(409, "version_conflict", "版本冲突")
        self.commits[command_id] = version.model_copy(deep=True)
        self.view.current_version = version.model_copy(deep=True)
        self.view.request = version.request.model_copy(deep=True)
        if self.fail_after_commit:
            self.fail_after_commit = False
            raise RuntimeError("simulated failure between commit and checkpoint")
        return version

    async def confirm_version(self, user_id, trip_id, version_id, plan_id, command_id):
        current = self.view.current_version
        if current.version_id != version_id:
            raise ServiceError(409, "version_conflict", "版本冲突")
        current = current.model_copy(deep=True)
        current.confirmed, current.selected_plan_id = True, plan_id
        self.view.current_version = current
        return current


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def setup_graph(self, request=None):
        request = request or sample()[0]
        self.repository = RepositoryStub(request)
        self.context = WorkflowContext(self.repository)
        self.saver = InMemorySaver()
        self.graph = build_graph(self.saver)

    async def run_command(self, **command):
        return await start_trip(self.graph, self.context, user_id="u", trip_id="trip", thread_id="t",
                                command=TripCommand.model_validate(command))

    async def test_generate_confirm_modify_and_failed_modify(self):
        await self.setup_graph(sample(1)[0])
        result = await self.run_command(command_id="generate", type="generate")
        version = TripVersion.model_validate(result["current_version"])
        confirmed = await self.run_command(command_id="confirm", type="confirm",
            expected_version_id=version.version_id, plan_id=version.selected_plan_id)
        self.assertTrue(confirmed["current_version"]["confirmed"])
        modified = await self.run_command(command_id="modify", type="modify",
            expected_version_id=version.version_id, request_patch={
                "hotel_cap_cents": 45000, "locked_ids": version.result.plans[0].transport_ids})
        self.assertEqual(modified["current_version"]["version"], 2)
        self.assertFalse(modified["current_version"]["confirmed"])
        self.assertEqual(modified["current_version"]["result"]["plans"][0]["transport_ids"],
                         version.result.plans[0].transport_ids)
        newer = TripVersion.model_validate(modified["current_version"])
        await self.run_command(command_id="confirm-2", type="confirm",
                               expected_version_id=newer.version_id, plan_id=newer.selected_plan_id)
        before = self.repository.view.current_version.model_copy(deep=True)
        failed = await self.run_command(command_id="failed-modify", type="modify",
            expected_version_id=newer.version_id, request_patch={"hotel_cap_cents": 1})
        self.assertEqual(failed["result"]["status"], "infeasible")
        self.assertEqual(self.repository.view.current_version, before)
        self.assertEqual(failed["current_version"], before.model_dump(mode="json"))

    async def test_interrupt_rebuild_graph_and_resume(self):
        request = sample()[0]
        request.work_address, request.work_slots = None, None
        request.confirmed_fields = set()
        await self.setup_graph(request)
        paused = await self.run_command(command_id="generate", type="generate")
        self.assertTrue(paused["__interrupt__"])
        self.assertFalse(self.repository.commits)
        self.graph = build_graph(self.saver)
        answer = TripCommand(command_id="answer", type="accept_input", request_patch={
            "work_address": "杭州测试会议中心", "work_slots": sample()[0].model_dump(mode="json")["work_slots"]})
        resumed = await resume_trip(self.graph, self.context, user_id="u", trip_id="trip", thread_id="t", answer=answer)
        self.assertEqual(resumed["status"], "ready")

    async def test_partial_answer_interrupts_again(self):
        request = sample()[0]
        request.work_address, request.work_slots = None, None
        await self.setup_graph(request)
        await self.run_command(command_id="generate", type="generate")
        result = await resume_trip(self.graph, self.context, user_id="u", trip_id="trip", thread_id="t",
            answer=TripCommand(command_id="a1", type="accept_input", request_patch={"work_address": "杭州测试会议中心"}))
        self.assertTrue(result["__interrupt__"])
        self.assertFalse(self.repository.commits)
        result = await resume_trip(self.graph, self.context, user_id="u", trip_id="trip", thread_id="t",
            answer=TripCommand(command_id="a2", type="accept_input", request_patch={
                "work_slots": sample()[0].model_dump(mode="json")["work_slots"]}))
        self.assertEqual(result["status"], "ready")

    async def test_natural_modification_waits_for_review_and_locks_transport(self):
        await self.setup_graph(sample(1)[0])
        initial = await self.run_command(command_id="g", type="generate")
        old = TripVersion.model_validate(initial["current_version"])
        output = {"intent": "modify", "patch": {"hotel_cap_cents": 45000}, "lock_transport": True}
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": json.dumps(output)}}]}))
        async with httpx.AsyncClient(transport=transport) as client:
            self.context.interpreter = Interpreter(client, InterpreterTests().settings())
            paused = await self.run_command(command_id="natural-m", type="modify",
                expected_version_id=old.version_id, message="酒店上限450，车票别动")
            self.assertTrue(paused["__interrupt__"])
            self.assertEqual(len(self.repository.commits), 1)
            result = await resume_trip(self.graph, self.context, user_id="u", trip_id="trip", thread_id="t",
                answer=TripCommand(command_id="accept-m", type="accept_input", request_patch={}))
        saved = TripVersion.model_validate(result["current_version"])
        self.assertEqual(saved.version, 2)
        self.assertEqual(saved.request.hotel_cap_cents, 45000)
        self.assertEqual(set(saved.request.locked_ids), set(old.result.plans[0].transport_ids))
        self.assertEqual(self.repository.view.request.preferences.transport, "rail")

    async def test_write_then_checkpoint_failure_is_idempotent(self):
        await self.setup_graph()
        self.repository.fail_after_commit = True
        with self.assertRaises(RuntimeError):
            await self.run_command(command_id="generate", type="generate")
        self.graph = build_graph(self.saver)
        result = await resume_trip(self.graph, self.context, user_id="u", trip_id="trip", thread_id="t")
        self.assertEqual(result["current_version"]["version"], 1)
        self.assertEqual(len(self.repository.commits), 1)

    async def test_wrong_owner_and_stale_version(self):
        await self.setup_graph()
        result = await self.run_command(command_id="g", type="generate")
        with self.assertRaises(ServiceError):
            await start_trip(self.graph, self.context, user_id="other", trip_id="trip", thread_id="t",
                             command=TripCommand(command_id="x", type="generate"))
        with self.assertRaises(ServiceError):
            await self.run_command(command_id="m", type="modify", expected_version_id="stale",
                                   request_patch={"hotel_cap_cents": 45000})


class InterpreterTests(unittest.IsolatedAsyncioTestCase):
    def settings(self):
        return Settings(_env_file=None, model_enabled=True, model_base_url="https://api.deepseek.com",
                        model_name="deepseek-flash", model_api_key="test-only-not-a-key")

    async def test_json_protocol_and_forbidden_authority(self):
        def handler(request):
            body = json.loads(request.content)
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertEqual(request.url.path, "/chat/completions")
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content":
                json.dumps({"intent": "modify", "patch": {"hotel_cap_cents": 45000}, "lock_transport": True})}}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            extracted = await Interpreter(client, self.settings()).extract("酒店450车票别动", sample(1)[0],
                now=datetime.fromisoformat(DATA["queried_at"]))
        self.assertEqual(extracted.patch.hotel_cap_cents, 45000)
        self.assertTrue(extracted.lock_transport)
        for key in ("confirmed_fields", "preferences", "locked_ids"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                ExtractedCommand.model_validate({"intent": "modify", "patch": {key: [] if key != "preferences" else {}}})

    async def test_blank_truncated_http_and_invalid_output(self):
        for response in (
            httpx.Response(401, text="private error"),
            httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]}),
            httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "   "}}]}),
            httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "not-json"}}]}),
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
                with self.assertRaises(InterpretationError) as error:
                    await Interpreter(client, self.settings()).extract("出差", sample()[0],
                        now=datetime.fromisoformat(DATA["queried_at"]))
                self.assertNotIn("private", str(error.exception))


if __name__ == "__main__":
    unittest.main()
