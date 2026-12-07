"""HTTP 边界回归。替身不证明数据库/工作流已完成，不用于生产。

运行：backend/.venv/Scripts/python.exe -B -m unittest discover -s backend/tests -v
"""
import json
import asyncio
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.app.api import CommandExecution, ServiceError, submit_command
from backend.app.main import create_app
from backend.app.schemas import (CandidateSnapshot, Preferences, PreferenceView,
                                 ProgressEvent, TripCommand, TripRequest, TripView)
from backend.app.settings import Settings


class ServiceStub:
    def __init__(self):
        self.calls = []
        self.fail_stream = False
        self.stream_closed = False

    async def create_trip(self, user_id, body):
        self.calls.append((user_id, body))
        return TripView(user_id=user_id, thread_id="thread-1", trip_id="trip-1",
                        status="created", request=body.request)

    async def get_trip(self, user_id, trip_id):
        raise ServiceError(404, "trip_not_found", "行程不存在")

    async def prepare_command(self, user_id, trip_id, command):
        if command.expected_version_id == "stale":
            raise ServiceError(409, "version_conflict", "版本已更新")
        self.calls.append((user_id, trip_id, command))

        async def events():
            try:
                yield ProgressEvent(run_id="run-1", trip_id=trip_id, node="review",
                                    event_type="progress", status="running",
                                    payload={"text": "第一行\n第二行"})
                if self.fail_stream:
                    raise RuntimeError("private-provider-response")
                yield ProgressEvent(run_id="run-1", trip_id=trip_id, node="review",
                                    event_type="done", status="needs_input")
            finally:
                self.stream_closed = True
        return CommandExecution("run-1", events())

    async def get_preferences(self, user_id, scope):
        return PreferenceView(user_id=user_id, scope=scope, preferences=Preferences())

    async def update_preferences(self, user_id, scope, value):
        self.calls.append(value.model_dump(exclude_unset=True))
        return PreferenceView(user_id=user_id, scope=scope, preferences=value)

    async def delete_preferences(self, user_id, scope):
        self.calls.append((user_id, scope))


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.service = ServiceStub()
        self.lifecycle = []

        @asynccontextmanager
        async def factory(settings):
            self.lifecycle.append("open")
            try:
                yield self.service
            finally:
                self.lifecycle.append("close")
        self.app = create_app(settings=Settings(_env_file=None), service_factory=factory)
        self.client = self.enterContext(TestClient(self.app))
        self.client.headers["X-User-ID"] = "user-1"

    def test_create_partial_request(self):
        result = self.client.post("/trips", json={"request": {"origin": "上海"}})
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.json()["request"]["origin"], "上海")
        self.assertEqual(self.service.calls[0][0], "user-1")

    def test_errors_and_no_input_echo(self):
        self.assertEqual(self.client.get("/trips/missing").status_code, 404)
        result = self.client.post("/trips", json={"request": {"budget_cents": "secret"}})
        self.assertEqual(result.status_code, 422)
        self.assertNotIn("secret", result.text)
        self.assertEqual(result.json()["error"]["code"], "invalid_request")

    def test_requires_local_user_header(self):
        del self.client.headers["X-User-ID"]
        self.assertEqual(self.client.get("/preferences").status_code, 401)

    def test_preferences_patch_and_delete(self):
        self.assertEqual(self.client.get("/preferences").status_code, 200)
        self.assertEqual(self.client.patch("/preferences", json={"transport": None}).status_code, 200)
        self.assertEqual(self.service.calls[-1], {"transport": None})
        result = self.client.delete("/preferences?scope=city:shanghai")
        self.assertEqual(result.status_code, 204)
        self.assertEqual(result.content, b"")
        self.assertEqual(self.service.calls[-1], ("user-1", "city:shanghai"))

    def test_invalid_commands(self):
        for body in ({"type": "confirm"}, {"type": "modify", "message": "换酒店"},
                     {"type": "message"}, {"type": "generate", "message": "多余字段"}):
            with self.subTest(body=body):
                result = self.client.post("/trips/trip-1/commands",
                                          json={"command_id": "cmd-1", **body})
                self.assertEqual(result.status_code, 422)

    def test_preflight_error_remains_http(self):
        result = self.client.post("/trips/trip-1/commands", json={
            "command_id": "cmd-1", "type": "confirm", "plan_id": "plan-1",
            "expected_version_id": "stale"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["error"]["code"], "version_conflict")

    def test_sse_json_and_cleanup(self):
        result = self.client.post("/trips/trip-1/commands", json={
            "command_id": "cmd-1", "type": "resume"})
        self.assertEqual(result.status_code, 200)
        self.assertIn("text/event-stream", result.headers["content-type"])
        events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith("data: ")]
        self.assertEqual([e["event_type"] for e in events], ["progress", "done"])
        self.assertEqual(events[0]["payload"]["text"], "第一行\n第二行")
        self.assertTrue(self.service.stream_closed)

    def test_stream_failure_is_safe_error_event(self):
        self.service.fail_stream = True
        with self.assertLogs("backend.app.api", level="ERROR"):
            result = self.client.post("/trips/trip-1/commands", json={
                "command_id": "cmd-1", "type": "generate"})
        self.assertIn("event: error", result.text)
        self.assertNotIn("private-provider-response", result.text)
        self.assertTrue(self.service.stream_closed)

    def test_lifespan_cleanup(self):
        self.assertEqual(self.lifecycle, ["open"])
        lifecycle = []

        @asynccontextmanager
        async def factory(settings):
            lifecycle.append("open")
            try:
                yield self.service
            finally:
                lifecycle.append("close")
        app = create_app(settings=Settings(_env_file=None), service_factory=factory)
        with TestClient(app) as client:
            self.assertEqual(client.get("/health/ready").status_code, 200)
        self.assertEqual(lifecycle, ["open", "close"])
        self.assertIsNone(app.state.trip_service)


class ContractTests(unittest.TestCase):
    def test_resource_initialization_failure_blocks_startup(self):
        @asynccontextmanager
        async def factory(settings):
            raise RuntimeError("initialization failed")
            yield  # 使失败路径仍是 async context manager。
        app = create_app(settings=Settings(_env_file=None), service_factory=factory)
        with self.assertRaises(RuntimeError):
            with TestClient(app):
                pass
        self.assertIsNone(app.state.trip_service)

    def test_unconfigured_app_is_not_ready(self):
        with TestClient(create_app(settings=Settings(_env_file=None))) as client:
            self.assertEqual(client.get("/health/live").status_code, 200)
            self.assertEqual(client.get("/health/ready").status_code, 503)
            self.assertEqual(client.post("/trips", headers={"X-User-ID": "u"}, json={}).status_code, 503)
            self.assertIn("/trips/{trip_id}/commands", client.get("/openapi.json").json()["paths"])

    def test_strict_money_time_and_extra_fields(self):
        for value in (True, -1, 1.2, "300"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                TripRequest(budget_cents=value)
        for body in ({"earliest_departure": "2026-12-10T06:00:00"},
                     {"earliest_departure": "2026-12-10T06:00:00Z"},
                     {"typo": 1}, {"origin": "   "}):
            with self.subTest(body=body), self.assertRaises(ValidationError):
                TripRequest.model_validate(body)

    def test_explicit_unlimited_budget(self):
        self.assertIn("budget_cents", TripRequest().missing_fields())
        self.assertNotIn("budget_cents", TripRequest(confirmed_fields={"budget_cents"}).missing_fields())

    def test_p0_requests_and_candidates_match_contract(self):
        from backend.evals.p0.verify import resolve
        data = json.loads((Path(__file__).parents[1] / "evals/p0/fixtures.json").read_text("utf-8"))
        for case in data["cases"]:
            request, snapshot = resolve(data, case)
            TripRequest.model_validate(request)
            CandidateSnapshot.model_validate({**snapshot, "snapshot_id": case["snapshot"],
                **{key: data[key] for key in ("data_kind", "source", "queried_at", "valid_until")}})

    def test_settings_flags_environment_and_secrets(self):
        for options in ({"model_enabled": True}, {"tracing_enabled": True},
                        {"database_url": "sqlite://local"}):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                Settings(_env_file=None, **options)
        settings = Settings(_env_file=None, database_url="postgresql://user:secret@localhost/db")
        self.assertNotIn("user:secret", repr(settings))
        with patch.dict("os.environ", {"TRIPLOGIC_APP_NAME": "env-name"}):
            self.assertEqual(Settings(_env_file=None).app_name, "env-name")


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_propagates_and_closes_business_stream(self):
        service = ServiceStub()

        async def connected():
            return False
        request = SimpleNamespace(is_disconnected=connected,
            app=SimpleNamespace(state=SimpleNamespace(settings=Settings(_env_file=None))))
        response = await submit_command("trip-1", TripCommand(
            command_id="cmd-1", type="resume"), request, "user-1", service)
        await response.body_iterator.__anext__()
        with self.assertRaises(asyncio.CancelledError):
            await response.body_iterator.athrow(asyncio.CancelledError())
        self.assertTrue(service.stream_closed)


if __name__ == "__main__":
    unittest.main()
