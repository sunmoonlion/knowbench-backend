"""Backpressure must occur before acceptance and never borrow control capacity."""

import asyncio
import os
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.bootstrap.api import create_app
from app.infrastructure.storage.capacity import (
    LIMITS,
    Pool,
    Process,
    borrow_from,
    request_pool,
)
from app.infrastructure.storage.postgres import Postgres
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.http.workload import (
    CATALOG,
    CONTROL,
    DISCOVERY,
    DISPATCH,
    GATEWAY,
    INTERACTIVE,
    REPORT,
    STATUS,
    STREAM,
    admit_verified_actor,
    limit_routes,
    workload,
)


def test_actual_paths_have_separate_admission_groups():
    groups = {
        (method, route.path): workload(route)
        for route in create_app().routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    for group, method, path in [
        (INTERACTIVE, "POST", "/workbench/turn-requests"),
        (CATALOG, "POST", "/workbench/method-skill-center/resources/search"),
        (CATALOG, "GET", "/workbench/method-skill-center/resources/specialties"),
        (INTERACTIVE, "POST", "/workbench/method-skill-center/resources/specialties"),
        (
            STATUS,
            "GET",
            "/workbench/method-skill-center/resources/specialties/{operation}",
        ),
        (CONTROL, "POST", "/workbench/tasks/{task_id}/control"),
        (CONTROL, "POST", "/workbench/read-approvals/{approval_id}/withdrawals"),
        (
            CONTROL,
            "POST",
            "/admin/v1/mcp-requests/registry/{service_id}/operations/reviews",
        ),
        (
            DISCOVERY,
            "POST",
            "/workbench/method-skill-center/connections/{asset_id}/refresh",
        ),
        (DISPATCH, "POST", "/workbench/capability-calls/{call_id}/decision"),
        (GATEWAY, "POST", "/mcp/capabilities/{session_id}"),
        (GATEWAY, "POST", "/mcp/workbench"),
        (REPORT, "GET", "/admin/v1/mcp-requests"),
        (STATUS, "GET", "/workbench/turn-requests/{request_id}"),
        (STATUS, "GET", "/workbench/method-skill-center/program-trials"),
        (STREAM, "GET", "/workbench/sessions/{session_id}/stream"),
    ]:
        assert groups[(method, "/api" + path)] == group


async def test_per_actor_limit_and_global_saturation_keep_control_and_status_available():
    app = FastAPI()
    register_exception_handlers(app)
    seen = asyncio.Queue()
    gate = asyncio.Event()

    @app.post("/approval/{actor}")
    async def decide_call(request: Request, actor: str):
        admit_verified_actor(request.scope, actor)
        admit_verified_actor(request.scope, actor)
        assert request_pool.get() == Pool.EXECUTION
        seen.put_nowait(actor)
        await gate.wait()
        return actor

    @app.get("/receipt")
    async def lookup_turn():
        return request_pool.get()

    @app.post("/stop")
    async def stop_trial():
        return request_pool.get()

    limit_routes(app)
    jobs = []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:

        async def refused(actor):
            response = await http.post("/approval/" + actor)
            assert response.status_code == 429
            assert response.json()["code"] == "busy_before_acceptance"
            assert seen.empty()

        try:
            async with asyncio.timeout(5):
                for i in range(DISPATCH.total):
                    actor = str(i // DISPATCH.per_actor)
                    jobs.append(asyncio.create_task(http.post("/approval/" + actor)))
                    assert await seen.get() == actor
                    if i + 1 == DISPATCH.per_actor:
                        await refused(actor)
                await refused("new")
                assert (await http.get("/receipt")).json() == "control"
                assert (await http.post("/stop")).json() == "control"
                jobs[0].cancel()
                await asyncio.gather(jobs[0], return_exceptions=True)
                gate.set()
                assert (await http.post("/approval/0")).status_code == 200
                assert all(
                    r.status_code == 200 for r in await asyncio.gather(*jobs[1:])
                )
        finally:
            gate.set()
            await asyncio.gather(*jobs, return_exceptions=True)
    assert request_pool.get() is None


async def test_two_generations_of_api_and_runner_with_saturated_workers(monkeypatch):
    value = os.environ.get("AGENT_TEST_DATABASE_URL")
    if not value:
        pytest.skip("requires isolated loopback postgres")
    url = make_url(value)
    assert (
        url.host in {"localhost", "127.0.0.1"}
        and url.database
        and url.database.endswith("_tests")
    )
    config = SimpleNamespace(database_url=url.set(drivername="postgresql+asyncpg"))
    pids = set()
    async with AsyncExitStack() as processes, AsyncExitStack() as active:
        for _ in range(2):
            for process in (
                Process.API,
                Process.RUNNER,
                Process.WORKER,
                Process.WORKER,
            ):
                pg = Postgres()
                monkeypatch.setattr(pg, "_settings", config)
                await pg.init(process)
                processes.push_async_callback(pg.shutdown)
                with pytest.raises(RuntimeError):
                    await pg.init(
                        Process.API if process != Process.API else Process.RUNNER
                    )
                assert sum(LIMITS[process].values()) <= 15
                for pool, capacity in LIMITS[process].items():
                    with borrow_from(pool):
                        factory = pg.session_factory
                    for _slot in range(capacity):
                        session = await active.enter_async_context(factory())
                        row = (
                            await session.execute(
                                text(
                                    "SELECT pg_backend_pid(),current_setting('application_name')"
                                )
                            )
                        ).one()
                        assert (
                            row[1] == f"knowbench.{process}.{pool}"
                            and row[0] not in pids
                        )
                        pids.add(row[0])
                    if process == Process.API and pool == Pool.EXECUTION:
                        with pytest.raises(PoolTimeout):
                            async with factory() as busy:
                                await busy.execute(text("SELECT 1"))
        assert len(pids) == 42
