"""真实 PostgreSQL + HTTP 恢复测试；没有专用连接时明确 skipped。

只使用 TRIPLOGIC_TEST_DATABASE_URL，不回退生产库。每个生命周期重建真实
连接池、graph 和 checkpointer；每次使用唯一 user/trip，不删改现有行程。
"""
import os
from uuid import uuid4
from contextlib import asynccontextmanager

import pytest

from backend.app.db import open_pool, close_pool, init_schema
from backend.app.events import create_service
from backend.app.main import create_app
from backend.app.settings import Settings
from backend.evals.p0.runtime_fixtures import FixtureCandidates
from test_business_workflow import sample
from test_p1_flow import run, http_client, command, sse_events


@pytest.fixture(scope="module")
def database_settings():
    url = os.getenv("TRIPLOGIC_TEST_DATABASE_URL")
    if not url:
        pytest.skip("未配置专用 TRIPLOGIC_TEST_DATABASE_URL，未验证真实 PostgreSQL")
    settings = Settings(_env_file=None, database_url=url)

    async def initialize():
        pool = await open_pool(settings)
        try:
            await init_schema(pool)
        finally:
            await close_pool(pool)
    run(initialize())
    return settings


@asynccontextmanager
async def real_client(settings, user, fail_after_commit=False):
    @asynccontextmanager
    async def factory(config):
        async with create_service(config) as service:
            service.context.candidates = FixtureCandidates()
            if fail_after_commit:
                original = service.repository.commit_version

                async def commit_then_fail(*args, **kwargs):
                    saved = await original(*args, **kwargs)
                    # 注入真实 SQL commit 后、节点返回/checkpoint 前的故障。
                    raise RuntimeError("test crash after business commit")
                service.repository.commit_version = commit_then_fail
            yield service
    app = create_app(settings=settings, service_factory=factory)
    async with http_client(app, user) as client:
        yield client


async def create(client, request):
    response = await client.post("/trips", json={"request": request.model_dump(mode="json")})
    assert response.status_code == 201
    return response.json()["trip_id"]


def test_restore_pending_input(database_settings):
    async def scenario():
        user = "p1-" + str(uuid4())
        request = sample()[0]
        request.work_address = None
        async with real_client(database_settings, user) as client:
            trip = await create(client, request)
            assert (await command(client, trip, command_id="g", type="generate"))["event_type"] == "needs_input"
        async with real_client(database_settings, user) as client:
            view = (await client.get(f"/trips/{trip}")).json()
            assert view["status"] == "needs_input"
            assert "work_address" in view["missing"]
            resumed = await command(client, trip, command_id="a", type="accept_input",
                                    request_patch={"work_address": "杭州测试会议中心"})
            assert resumed["status"] == "ready"
    run(scenario())


def test_restore_current_version(database_settings):
    async def scenario():
        user = "p1-" + str(uuid4())
        async with real_client(database_settings, user) as client:
            trip = await create(client, sample()[0])
            version = (await command(client, trip, command_id="g", type="generate"))["payload"]["current_version"]
            await command(client, trip, command_id="c", type="confirm", expected_version_id=version["version_id"],
                          plan_id=version["selected_plan_id"])
            await client.patch("/preferences", json={"transport": "rail"})
        async with real_client(database_settings, user) as client:
            restored = (await client.get(f"/trips/{trip}")).json()["current_version"]
            assert restored["version_id"] == version["version_id"]
            assert restored["confirmed"] is True
            replay = await command(client, trip, command_id="g", type="generate")
            assert replay["version_id"] == version["version_id"]
            assert (await client.get(f"/trips/{trip}")).json()["current_version"] == restored
            assert (await client.get("/preferences")).json()["preferences"]["transport"] == "rail"
    run(scenario())


def test_resume_after_commit(database_settings):
    async def scenario():
        user = "p1-" + str(uuid4())
        async with real_client(database_settings, user, fail_after_commit=True) as client:
            trip = await create(client, sample()[0])
            response = await client.post(f"/trips/{trip}/commands", json={"command_id": "g", "type": "generate"})
            assert sse_events(response)[-1]["event_type"] == "error"
            saved = (await client.get(f"/trips/{trip}")).json()["current_version"]
            assert saved["version"] == 1
        async with real_client(database_settings, user) as client:
            recovered = await command(client, trip, command_id="recover", type="resume")
            current = recovered["payload"]["current_version"]
            assert current["version_id"] == saved["version_id"]
            assert current["version"] == 1
            replay = await command(client, trip, command_id="g", type="generate")
            assert replay["version_id"] == saved["version_id"]
    run(scenario())
