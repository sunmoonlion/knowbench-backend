import pytest


@pytest.fixture
async def observed_method(db):
    """Create one pending business decision through an ordinary model turn."""
    from formal_session_model_support import setup, shutdown, start_turn, wait_call
    from test_capabilities_db import OWNER

    from app.domain.workbench.formal_method_calls import FormalMethodCallRequest
    from app.infrastructure.workbench.repository import WorkbenchRepository

    frozen, factory, remote, sid, _, fake, runner = await setup(db)
    try:
        await start_turn(db, runner, sid)
        child = await wait_call(db, sid)
        assert child and not fake.failures
        async with db() as s:
            repo = WorkbenchRepository(s)
            raw = await repo.capability_call(OWNER, child["id"])
            root = await repo.call_by_key(
                OWNER,
                sid,
                "formal-session:" + raw["detail"]["formal_method"]["request_id"],
            )
            request = FormalMethodCallRequest.model_validate(root["detail"]["request"])
            asset = await repo.capability_asset(OWNER, raw["source_asset_id"])
        yield factory, remote, sid, request, frozen, asset
    finally:
        await shutdown(runner, fake)
