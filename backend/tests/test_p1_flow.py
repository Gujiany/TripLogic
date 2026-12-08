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

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from backend.app.events import EventService
from backend.app.main import create_app
from backend.app.nodes import WorkflowContext
from backend.app.planner import plan_trip
from backend.app.schemas import TripView
from backend.app.settings import Settings
from backend.app.tracing import Tracing
from backend.app.workflow import build_graph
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
    context = WorkflowContext(repo, snapshot_loader=lambda _: snapshot.model_copy(deep=True))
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
        request, snapshot = sample(index)
        old = DATA["cases"][index].get("previous")
        previous = previous_version(request, snapshot, old) if old else None
        result = plan_trip(request, snapshot, previous)
        assert result.status.value == expected["status"]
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
    assert settings.candidate_mode == "synthetic"
