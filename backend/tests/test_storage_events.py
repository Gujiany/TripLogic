"""事件接线和脱敏离线测试；真实数据库用显式 TEST URL 单独启用。"""
import asyncio
import os
import sys
import unittest
from contextlib import asynccontextmanager
from unittest.mock import MagicMock, patch

from langgraph.checkpoint.memory import InMemorySaver

from backend.app.api import ServiceError
from backend.app.db import open_pool, close_pool, init_schema
from backend.app.events import EventService, create_service
from backend.app.nodes import WorkflowContext
from backend.app.schemas import CreateTrip, Preferences, TripCommand
from backend.app.settings import Settings
from backend.app.tracing import Tracing, build_trace_metadata, configure_tracing, redact_trace_payload
from backend.app.workflow import build_graph
from backend.evals.p0.runtime_fixtures import FixtureCandidates
from test_business_workflow import RepositoryStub, sample


class ReceiptRepository(RepositoryStub):
    """仅测事件编排；不把内存互斥当作 PostgreSQL 锁证据。"""
    def __init__(self, request):
        super().__init__(request)
        self.receipts = {}
        self.locked = False

    @asynccontextmanager
    async def command_lock(self, user_id, trip_id):
        if self.locked:
            raise ServiceError(409, "trip_busy", "busy")
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    async def find_command(self, user_id, trip_id, command_id):
        return self.receipts.get(command_id)

    async def has_pending_commands(self, user_id, trip_id, *, completed_checkpoint_id):
        return any(r["status"] == "running" and r["checkpoint_id"] != completed_checkpoint_id
                   for r in self.receipts.values())

    async def claim_command(self, user_id, trip_id, command_id, digest, run_id, checkpoint_id, *, recovery=False):
        existing = self.receipts.get(command_id)
        if existing:
            if existing["digest"] != digest:
                raise ServiceError(409, "command_conflict", "changed")
            return existing, True
        receipt = dict(digest=digest, run_id=run_id, checkpoint_id=checkpoint_id, status="running")
        if recovery:
            receipt["recovers"] = [key for key, value in self.receipts.items() if value["status"] == "running"]
        self.receipts[command_id] = receipt
        return receipt, False

    async def finish_command(self, user_id, trip_id, command_id, outcome):
        self.receipts[command_id].update(status="done", outcome=outcome)
        for original in self.receipts[command_id].get("recovers", []):
            self.receipts[original].update(status="done", outcome=outcome)


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.repo = ReceiptRepository(sample()[0])
        context = WorkflowContext(self.repo, candidates=FixtureCandidates())
        self.service = EventService(self.repo, build_graph(InMemorySaver()), context, Tracing())

    async def execute(self, **command):
        execution = await self.service.prepare_command("u", "trip", TripCommand(**command))
        return [item async for item in execution.events]

    async def test_progress_terminal_and_receipt_replay(self):
        first = await self.execute(command_id="g", type="generate")
        self.assertEqual(first[-1].event_type, "done")
        self.assertEqual(first[-2].event_type, "result")
        self.assertEqual(first[-2].status, "ready")
        self.assertTrue(any(e.node == "load_candidates" for e in first))
        again = await self.execute(command_id="g", type="generate")
        self.assertEqual(again[0].version_id, first[-2].version_id)
        self.assertEqual(len(self.repo.commits), 1)
        self.assertFalse(self.repo.locked)

    async def test_changed_command_and_stale_version_fail_preflight(self):
        await self.execute(command_id="g", type="generate")
        with self.assertRaises(ServiceError):
            await self.execute(command_id="g", type="message", message="changed")
        with self.assertRaises(ServiceError):
            await self.execute(command_id="m", type="modify", expected_version_id="stale",
                               request_patch={"hotel_cap_cents": 45000})

    async def test_pause_read_and_resume(self):
        self.repo.view.request.work_address = None
        paused = await self.execute(command_id="g", type="generate")
        self.assertEqual(paused[-2].event_type, "needs_input")
        view = await self.service.get_trip("u", "trip")
        self.assertEqual(view.status, "needs_input")
        self.assertIn("work_address", view.missing)
        resumed = await self.execute(command_id="a", type="accept_input",
                                     request_patch={"work_address": "杭州测试会议中心"})
        self.assertEqual(resumed[-2].status, "ready")

    async def test_cancel_stream_releases_lock_and_retry_recovers(self):
        execution = await self.service.prepare_command("u", "trip", TripCommand(command_id="g", type="generate"))
        await execution.events.__anext__()
        await execution.events.aclose()
        self.assertFalse(self.repo.locked)
        self.assertEqual((await self.service.get_trip("u", "trip")).status, "running")
        resumed = await self.execute(command_id="g", type="generate")
        self.assertEqual(resumed[-2].status, "ready")
        self.assertEqual(len(self.repo.commits), 1)

    async def test_explicit_resume_recovers_failed_execution(self):
        self.repo.fail_after_commit = True
        with self.assertRaises(RuntimeError):
            await self.execute(command_id="g", type="generate")
        recovered = await self.execute(command_id="recover", type="resume")
        self.assertEqual(recovered[-2].status, "ready")
        self.assertEqual(self.repo.receipts["g"]["status"], "done")
        self.assertEqual(len(self.repo.commits), 1)

    async def test_completed_resume_does_not_poison_checkpoint(self):
        await self.execute(command_id="g", type="generate")
        config = {"configurable": {"thread_id": "t"}}
        before = await self.service.graph.aget_state(config)
        with self.assertRaises(ServiceError) as error:
            await self.execute(command_id="invalid-resume", type="resume")
        self.assertEqual(error.exception.error.code, "nothing_to_resume")
        after = await self.service.graph.aget_state(config)
        self.assertEqual(after.config, before.config)
        self.assertFalse(after.next)
        self.assertNotIn("invalid-resume", self.repo.receipts)
        version = self.repo.view.current_version
        valid = await self.execute(command_id="valid", type="modify", expected_version_id=version.version_id,
                                   request_patch={"budget_cents": 100000})
        self.assertEqual(valid[-2].status, "ready")

    async def test_stale_prepared_command_is_rejected_before_graph_write(self):
        await self.execute(command_id="g", type="generate")
        version = self.repo.view.current_version
        command = TripCommand(command_id="stale", type="modify", expected_version_id=version.version_id,
                              request_patch={"budget_cents": 90000})
        prepared = await self.service.prepare_command("u", "trip", command)
        await self.execute(command_id="winner", type="modify", expected_version_id=version.version_id,
                           request_patch={"budget_cents": 80000})
        config = {"configurable": {"thread_id": "t"}}
        before = await self.service.graph.aget_state(config)
        with self.assertRaises(ServiceError) as error:
            [e async for e in prepared.events]
        self.assertEqual(error.exception.error.code, "version_conflict")
        after = await self.service.graph.aget_state(config)
        self.assertEqual(after.config, before.config)
        self.assertFalse(after.next)
        self.assertNotIn("stale", self.repo.receipts)
        valid = await self.execute(command_id="valid", type="modify",
            expected_version_id=self.repo.view.current_version.version_id, request_patch={"budget_cents": 100000})
        self.assertEqual(valid[-2].status, "ready")

    async def test_prepared_resume_is_rechecked_after_another_recovery(self):
        self.repo.fail_after_commit = True
        with self.assertRaises(RuntimeError):
            await self.execute(command_id="g", type="generate")
        prepared = await self.service.prepare_command("u", "trip", TripCommand(command_id="late", type="resume"))
        await self.execute(command_id="winner", type="resume")
        config = {"configurable": {"thread_id": "t"}}
        before = await self.service.graph.aget_state(config)
        with self.assertRaises(ServiceError) as error:
            [e async for e in prepared.events]
        self.assertEqual(error.exception.error.code, "nothing_to_resume")
        assert (await self.service.graph.aget_state(config)).config == before.config
        assert "late" not in self.repo.receipts

    async def test_completed_graph_with_unfinished_receipt_can_finalize(self):
        original = self.repo.finish_command

        async def fail_finish(*args):
            raise RuntimeError("test receipt write failed")
        self.repo.finish_command = fail_finish
        with self.assertRaises(RuntimeError):
            await self.execute(command_id="g", type="generate")
        assert not (await self.service.graph.aget_state({"configurable": {"thread_id": "t"}})).next
        self.repo.finish_command = original
        recovered = await self.execute(command_id="recover", type="resume")
        assert recovered[-2].status == "ready"
        assert len(self.repo.commits) == 1
        assert self.repo.receipts["g"]["status"] == "done"

    async def test_unstarted_receipt_cannot_reuse_previous_completed_result(self):
        await self.execute(command_id="g", type="generate")
        cp = await self.service.graph.aget_state({"configurable": {"thread_id": "t"}})
        self.repo.receipts["not-started"] = {"status": "running", "checkpoint_id": cp.config["configurable"]["checkpoint_id"]}
        with self.assertRaises(ServiceError) as error:
            await self.execute(command_id="invalid-resume", type="resume")
        assert error.exception.error.code == "nothing_to_resume"
        assert self.repo.receipts["not-started"]["status"] == "running"
        assert (await self.service.graph.aget_state({"configurable": {"thread_id": "t"}})).config == cp.config


class TraceTests(unittest.TestCase):
    def test_no_client_when_disabled_and_redaction_is_allowlist(self):
        with patch("backend.app.tracing.Client") as client:
            configure_tracing(Settings(_env_file=None))
            client.assert_not_called()
        metadata = build_trace_metadata(run_id="r", trip_id="personal-trip", thread_id="t", version_id="v")
        result = redact_trace_payload({**metadata, "node": "save_result", "status": "failed",
            "message": "private", "request": {"address": "private"}, "api_key": "secret"})
        self.assertEqual(result["node"], "save_result")
        self.assertNotIn("personal-trip", str(result))
        self.assertNotIn("private", str(result))
        self.assertNotIn("secret", str(result))

    def test_run_tree_only_receives_safe_payload(self):
        client = MagicMock()
        with patch("backend.app.tracing.RunTree") as tree:
            Tracing(client, "audit").record(build_trace_metadata(run_id="r", trip_id="p", thread_id="t"),
                node="generate_plans", status="failed", error_type="PrivateError")
            kwargs = tree.call_args.kwargs
            self.assertEqual(kwargs["inputs"], {})
            self.assertEqual(kwargs["extra"]["metadata"]["error_type"], "node_error")
            self.assertIs(kwargs["ls_client"], client)
            tree.return_value.post.assert_called_once()
            tree.return_value.patch.assert_called_once()


@unittest.skipUnless(os.environ.get("TRIPLOGIC_TEST_DATABASE_URL"),
                     "缺少显式 TRIPLOGIC_TEST_DATABASE_URL；未验证真实 PostgreSQL")
class PostgresTests(unittest.TestCase):
    def test_reopen_pool_restore_checkpoint_versions_and_lock(self):
        async def scenario():
            settings = Settings(_env_file=None, database_url=os.environ["TRIPLOGIC_TEST_DATABASE_URL"])
            pool = await open_pool(settings)
            try:
                await init_schema(pool)
            finally:
                await close_pool(pool)
            user = "integration-" + os.urandom(8).hex()
            request = sample()[0]
            request.work_address = None
            async with create_service(settings) as first:
                view = await first.create_trip(user, CreateTrip(request=request))
                execution = await first.prepare_command(user, view.trip_id, TripCommand(command_id="g", type="generate"))
                events = [e async for e in execution.events]
                self.assertEqual(events[-2].status, "needs_input")
                async with first.repository.command_lock(user, view.trip_id):
                    with self.assertRaises(ServiceError):
                        async with first.repository.command_lock(user, view.trip_id):
                            pass
            # 全部连接关闭后重新打开，禁止复用原 graph/saver 证明持久性。
            async with create_service(settings) as second:
                second.context.candidates = FixtureCandidates()
                restored = await second.get_trip(user, view.trip_id)
                self.assertEqual(restored.status, "needs_input")
                command = TripCommand(command_id="a", type="accept_input",
                                     request_patch={"work_address": "杭州测试会议中心"})
                execution = await second.prepare_command(user, view.trip_id, command)
                events = [e async for e in execution.events]
                version_id = events[-2].version_id
                self.assertEqual(events[-2].status, "ready")
                execution = await second.prepare_command(user, view.trip_id, command)
                replayed = [e async for e in execution.events]
                self.assertEqual(replayed[0].version_id, version_id)
            async with create_service(settings) as third:
                third.context.candidates = FixtureCandidates()
                restored = await third.get_trip(user, view.trip_id)
                self.assertEqual(restored.current_version.version_id, version_id)
                self.assertEqual(restored.current_version.version, 1)
                await third.update_preferences(user, "global", Preferences(transport="rail"))
                await third.update_preferences(user, "global", Preferences(ranking="time"))
                preferences = await third.get_preferences(user, "global")
                self.assertEqual(preferences.preferences.transport, "rail")
                self.assertEqual(preferences.preferences.ranking, "time")
                command = TripCommand(command_id="confirm", type="confirm", expected_version_id=version_id,
                                      plan_id=restored.current_version.selected_plan_id)
                execution = await third.prepare_command(user, view.trip_id, command)
                [e async for e in execution.events]
                self.assertTrue((await third.get_trip(user, view.trip_id)).current_version.confirmed)
                execution = await third.prepare_command(user, view.trip_id, TripCommand(command_id="impossible",
                    type="modify", expected_version_id=version_id, request_patch={"budget_cents": 1}))
                [e async for e in execution.events]
                preserved = (await third.get_trip(user, view.trip_id)).current_version
                self.assertEqual(preserved.version_id, version_id)
                self.assertTrue(preserved.confirmed)
        if sys.platform == "win32":
            asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
        else:
            asyncio.run(scenario())
