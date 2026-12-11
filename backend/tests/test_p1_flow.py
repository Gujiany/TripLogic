"""P1 HTTP 验收：真实 FastAPI + LangGraph + 固定候选，仓库为测试替身。

不通过模型生成样本，不读取真实凭据。ASGITransport 不自动管理 lifespan，
因此显式进入应用 lifespan 后才发送 HTTP 请求。
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from openai.types.chat import ChatCompletionChunk

from backend.app.events import EventService
from backend.app.interpreter import Interpreter, create_model_client
from backend.app.main import create_app
from backend.app.nodes import WorkflowContext
from backend.app.schemas import TripView
from backend.app.settings import Settings
from backend.app.tracing import Tracing
from backend.app.workflow import build_graph
from backend.evals.p0.runtime_fixtures import FixtureCandidates
from test_business_workflow import DATA, sample, previous_version
from test_storage_events import ReceiptRepository


def run(coro):
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


def sse_events(response):
    assert response.status_code == 200, response.text
    assert "text/event-stream" in response.headers["content-type"]
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


async def command(client, trip_id="trip", **body):
    events = sse_events(await client.post(f"/trips/{trip_id}/commands", json=body))
    assert events[-1]["event_type"] == "done", events
    return events[-2]


@asynccontextmanager
async def http_client(app, user="u"):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url="http://test", headers={"X-User-ID": user}) as client:
            yield client


class FlowRepository(ReceiptRepository):
    async def create_trip(self, user_id, body):
        self.view = TripView(user_id=user_id, thread_id="t", trip_id="trip", status="created", request=body.request)
        return self.view.model_copy(deep=True)


@asynccontextmanager
async def flow_client(index=0):
    request, snapshot = sample(index)
    repo = FlowRepository(request)
    context = WorkflowContext(repo, candidates=FixtureCandidates(lambda _: snapshot.model_copy(deep=True)))
    service = EventService(repo, build_graph(InMemorySaver()), context, Tracing())

    @asynccontextmanager
    async def factory(settings):
        yield service
    app = create_app(settings=Settings(_env_file=None), service_factory=factory)
    async with http_client(app) as client:
        response = await client.post("/trips", json={"request": request.model_dump(mode="json")})
        assert response.status_code == 201
        old = DATA["cases"][index].get("previous")
        if old:
            repo.view.current_version = previous_version(request, snapshot, old)
        yield client, repo, service


@pytest.mark.parametrize("index", range(len(DATA["cases"])), ids=[c["id"] for c in DATA["cases"]])
def test_fixture_cases(index):
    async def scenario():
        expected = DATA["cases"][index]["expected"]
        old = DATA["cases"][index].get("previous")
        async with flow_client(index) as (client, repo, service):
            terminal = await command(client, command_id="generate", type="generate")
            if expected["status"] == "needs_input":
                assert terminal["event_type"] == "needs_input"
                assert terminal["payload"]["missing"] == expected["missing"]
                assert not repo.commits
                return
            actual = terminal["payload"]["result"]
            assert actual["status"] == expected["status"]
            if "best" in expected:
                assert actual["plans"][0]["id"] == expected["best"]
                assert actual["plans"][0]["total_cents"] == expected["total_cents"]
            if "feasible_count" in expected:
                assert len(actual["plans"]) == expected["feasible_count"]
            if "conflict" in expected:
                assert expected["conflict"] in actual["conflicts"]
            if expected.get("unknown_total"):
                assert actual["uncertain"][0]["total_cents"] is None
                assert actual["uncertain"][0]["known_subtotal_cents"] == expected["known_subtotal_cents"]
            if "door_minutes" in expected:
                assert actual["plans"][0]["door_minutes"] == expected["door_minutes"]
            if old:
                current = (await client.get("/trips/trip")).json()["current_version"]
                assert current["version"] == expected["version"]
                assert current["confirmed"] == expected["confirmed"]
    run(scenario())


def test_input_review():
    async def scenario():
        async with flow_client(2) as (client, repo, service):
            paused = await command(client, command_id="g", type="generate")
            assert paused["event_type"] == "needs_input"
            terminal = await command(client, command_id="a", type="accept_input", request_patch={
                "work_address": "杭州测试会议中心", "work_slots": sample()[0].model_dump(mode="json")["work_slots"]})
            assert terminal["status"] == "ready"
            assert len(repo.commits) == 1
    run(scenario())


def test_production_without_live_source_does_not_return_fixed_candidates():
    async def scenario():
        async with flow_client() as (client, repo, service):
            service.context.candidates = None
            terminal = await command(client, command_id="g", type="generate")
            assert terminal["status"] == "failed"
            assert terminal["payload"]["result"]["conflicts"] == ["candidate_source_not_configured"]
            assert not repo.commits
    run(scenario())


@pytest.fixture
def choice_model_settings():
    return Settings(_env_file=None, model_enabled=True, model_base_url="https://api.deepseek.com",
                    model_name="deepseek-flash", model_api_key="test-only-not-a-key")


@asynccontextmanager
async def streamed_completion(content):
    async def chunks():
        halfway = len(content) // 2
        for delta, stop in (
            ({"reasoning_content": "测试思考的第一段。"}, None),
            ({"reasoning_content": "测试思考的第二段。"}, None),
            ({"content": content[:halfway]}, None),
            ({"content": content[halfway:]}, "stop"),
        ):
            yield ChatCompletionChunk.model_validate({
                "id": "test", "object": "chat.completion.chunk", "created": 0, "model": "deepseek-flash",
                "choices": [{"index": 0, "delta": delta, "finish_reason": stop}],
            })
    yield chunks()


def test_first_message_questions_restore_and_validate_before_candidate_loading(choice_model_settings):
    async def scenario():
        settings = choice_model_settings
        async with flow_client() as (client, repo, service), create_model_client(settings) as model:
            preferences_before = (await client.get("/preferences")).json()
            earliest = sample()[0].model_dump(mode="json")["earliest_departure"]
            draft = {"intent": "generate", "patch": {"work_address": None, "earliest_departure": earliest,
                     "trip_overrides": {"stay": "same_day"}},
                     "suggested_fields": ["earliest_departure"], "questions": [
                {"kind": "priority", "prompt": "这次去杭州最看重什么？"},
                {"kind": "reimbursement", "prompt": "本次报销额度怎么处理？"},
                {"kind": "stay", "prompt": "这次要不要提前一晚？"},
            ]}
            model.chat.completions.create = AsyncMock(return_value=streamed_completion(json.dumps(draft)))
            service.context.interpreter = Interpreter(model, settings)
            search = AsyncMock(wraps=service.context.candidates.search)
            service.context.candidates.search = search
            events = sse_events(await client.post("/trips/trip/commands", json={
                "command_id": "first", "type": "message", "message": "周五去杭州开会，当天往返，公司报销",
            }))
            assert [event["payload"]["delta"] for event in events[:-2] if event["event_type"] == "reasoning"] == [
                "测试思考的第一段。", "测试思考的第二段。",
            ]
            assert "测试思考" not in json.dumps(repo.receipts["first"]["outcome"], ensure_ascii=False)
            assert model.chat.completions.create.await_args.kwargs["stream"] is True
            assert events[-1]["event_type"] == "done"
            paused = events[-2]
            assert paused["event_type"] == "needs_input"
            assert paused["payload"]["suggested_fields"] == ["earliest_departure"]
            search.assert_not_awaited()
            questions = paused["payload"]["questions"]
            assert [question["kind"] for question in questions] == ["priority", "reimbursement"]
            priority, reimbursement = [question["id"] for question in questions]
            service.graph = build_graph(service.graph.checkpointer)
            restored = (await client.get("/trips/trip")).json()
            assert restored["questions"] == questions
            assert restored["suggested_fields"] == ["earliest_departure"]
            assert restored["request"]["earliest_departure"] == earliest
            assert restored["request"]["trip_overrides"] == {"stay": "same_day"}
            assert (await command(client, command_id="first", type="message",
                                  message="周五去杭州开会，当天往返，公司报销"))["payload"]["questions"] == questions

            for answers, code in [
                ({}, "answer_required"),
                ({"previous-run:priority": {"option_id": "time"}}, "unknown_question"),
                ({priority: {"option_id": "fake"}}, "unknown_option"),
                ({reimbursement: {"option_id": "cap"}}, "invalid_answer_amount"),
            ]:
                rejected = await client.post("/trips/trip/commands", json={"command_id": "rejected",
                    "type": "accept_input", "request_patch": {}, "answers": answers})
                assert rejected.status_code == 422
                assert rejected.json()["error"]["code"] == code
            assert "rejected" not in repo.receipts
            assert (await client.get("/trips/trip")).json()["questions"] == questions

            waiting = await command(client, command_id="choose", type="accept_input", request_patch={}, answers={
                priority: {"option_id": "comfort"}, reimbursement: {"option_id": "cap", "amount_cents": 45_000},
            })
            assert waiting["event_type"] == "needs_input"
            assert waiting["payload"]["questions"] == []
            assert waiting["payload"]["suggested_fields"] == []
            assert waiting["payload"]["missing"] == ["work_address"]
            search.assert_not_awaited()
            result = await command(client, command_id="address", type="accept_input",
                                   request_patch={"work_address": "杭州测试会议中心"})
            assert result["status"] == "ready"
            saved = result["payload"]["current_version"]["request"]
            assert saved["trip_overrides"] == {"ranking": "comfort", "stay": "same_day"}
            assert saved["reimbursement_cap_cents"] == 45_000
            assert saved["budget_cents"] == sample()[0].budget_cents
            assert (await client.get("/preferences")).json() == preferences_before
            model.chat.completions.create.assert_awaited_once()
            search.assert_awaited_once()
    run(scenario())


def test_preference_question_is_optional(choice_model_settings):
    async def scenario():
        settings = choice_model_settings
        async with flow_client() as (client, _, service), create_model_client(settings) as model:
            model.chat.completions.create = AsyncMock(return_value=streamed_completion('{"intent":"generate","patch":{}}'))
            service.context.interpreter = Interpreter(model, settings)
            paused = await command(client, command_id="first", type="message", message="周五去杭州开会")
            assert all(question["optional"] for question in paused["payload"]["questions"])
            assert len(paused["payload"]["questions"]) == 1
            terminal = await command(client, command_id="skip", type="accept_input", request_patch={})
            assert terminal["status"] == "ready"
            assert terminal["payload"]["current_version"]["request"]["trip_overrides"] == {}
    run(scenario())


def test_edit_first_failed_attempt_without_a_version():
    async def scenario():
        async with flow_client() as (client, _, service):
            service.context.candidates = FixtureCandidates()
            failed = await command(client, type="generate", command_id="bad-city",
                                   request_patch={"destination": "西湖大学", "budget_cents": 60000})
            assert failed["status"] == "failed"
            assert failed["payload"]["current_version"] is None
            service.graph = build_graph(service.graph.checkpointer)
            draft = (await client.get("/trips/trip")).json()
            assert draft["request"]["destination"] == "西湖大学"
            assert draft["request"]["budget_cents"] == 60000

            fixed = await command(client, type="generate", command_id="fix-city", request_patch={"destination": "杭州"})
            assert fixed["status"] == "ready"
            saved = fixed["payload"]["current_version"]
            assert saved["request"]["destination"] == "杭州"
            assert saved["request"]["budget_cents"] == 60000

            bypass = await client.post("/trips/trip/commands", json={
                "type": "generate", "command_id": "unversioned-edit", "request_patch": {"budget_cents": 70000},
            })
            assert bypass.status_code == 409
            assert bypass.json()["error"]["code"] == "modify_command_required"

    run(scenario())


@pytest.mark.parametrize("option_id", ["origin", "other"])
def test_return_shorthand_waits_for_confirmation_before_query(option_id):
    async def scenario():
        async with flow_client() as (client, _, service):
            search = AsyncMock(wraps=service.context.candidates.search)
            service.context.candidates.search = search
            origin = "上海财经大学国定路校区"
            await command(client, type="generate", command_id="draft", request_patch={"origin": origin, "work_address": None})
            paused = await command(client, type="accept_input", command_id="add-addresses",
                                   request_patch={"return_to": "上财", "work_address": "西湖大学云栖校区"})
            question, = paused["payload"]["questions"]
            assert question["kind"] == "return_location"
            assert "上财" in question["prompt"] and origin in question["prompt"]
            assert [option["id"] for option in question["options"]] == ["origin", "other"]
            search.assert_not_awaited()

            service.graph = build_graph(service.graph.checkpointer)
            assert (await client.get("/trips/trip")).json()["questions"] == [question]
            for choices, error in [({}, "answer_required"),
                                   ({question["id"]: {"option_id": "other"}}, "return_location_required")]:
                rejected = await client.post("/trips/trip/commands", json={"command_id": "invalid",
                    "type": "accept_input", "request_patch": {}, "answers": choices})
                assert rejected.status_code == 422
                assert rejected.json()["error"]["code"] == error
            search.assert_not_awaited()

            patch = ({"origin": "上海财经大学武川路校区"} if option_id == "origin"
                     else {"return_to": "上海虹桥站"})
            result = await command(client, type="accept_input", command_id="resolve-return", request_patch=patch,
                                   answers={question["id"]: {"option_id": option_id}})
            assert result["event_type"] == "result"
            search.assert_awaited_once()
            assert search.await_args.args[0].return_to == (patch.get("origin") or patch["return_to"])
    run(scenario())


def test_confirm_version():
    async def scenario():
        async with flow_client() as (client, repo, service):
            result = await command(client, command_id="g", type="generate")
            version = result["payload"]["current_version"]
            await command(client, command_id="c", type="confirm", expected_version_id=version["version_id"],
                          plan_id=version["selected_plan_id"])
            current = (await client.get("/trips/trip")).json()["current_version"]
            assert current["confirmed"] is True
            assert current["version_id"] == version["version_id"]
    run(scenario())


def test_modify_preserves_original():
    async def scenario():
        async with flow_client(1) as (client, repo, service):
            first = (await command(client, command_id="g", type="generate"))["payload"]["current_version"]
            modified = (await command(client, command_id="m", type="modify", expected_version_id=first["version_id"],
                request_patch={"hotel_cap_cents": 45000, "locked_ids": first["result"]["plans"][0]["transport_ids"]}))["payload"]["current_version"]
            assert modified["version"] == 2
            assert modified["confirmed"] is False
            assert modified["result"]["plans"][0]["transport_ids"] == first["result"]["plans"][0]["transport_ids"]
            await command(client, command_id="c", type="confirm", expected_version_id=modified["version_id"],
                          plan_id=modified["selected_plan_id"])
            before = (await client.get("/trips/trip")).json()["current_version"]
            failed = await command(client, command_id="bad", type="modify", expected_version_id=modified["version_id"],
                                   request_patch={"hotel_cap_cents": 1})
            assert failed["payload"]["result"]["status"] == "infeasible"
            assert (await client.get("/trips/trip")).json()["current_version"] == before
    run(scenario())


def test_configuration_template(monkeypatch):
    for name in list(os.environ):
        if name.startswith("TRIPLOGIC_"):
            monkeypatch.delenv(name)
    template = Path(__file__).parents[1] / ".env.example"
    settings = Settings(_env_file=template)
    assert settings.database_url is None
    assert settings.model_enabled is False
    assert settings.tracing_enabled is False
    assert settings.candidate_mode == "disabled"
