"""事件流核心循环：数据库是顺序来源，Redis 只唤醒；只写库的事件也能实时到，且不会因为先收到后面的事件而漏掉前面的。"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.domain.workbench.errors import NotFound
from app.interfaces.endpoints.workbench_routes import stream_session_events


def ev(cursor: int, type_: str = "item/completed") -> dict:
    return {
        "id": f"e{cursor}",
        "cursor": cursor,
        "kind": "item",
        "type": type_,
        "payload": {},
    }


class World:
    def __init__(self) -> None:
        self.db: list[dict] = []
        self.wakeups: asyncio.Queue[None] = asyncio.Queue()
        self.closed = False
        self.active = True
        self.access = True

    async def access_current(self) -> bool:
        return self.access

    async def session_current(self) -> bool:
        return self.active

    async def fetch_after(self, cursor: int) -> list[dict]:
        return [
            e
            for e in sorted(self.db, key=lambda e: e["cursor"])
            if e["cursor"] > cursor
        ]

    async def wait_wakeup(self, wait_seconds: float) -> bool:
        try:
            await asyncio.wait_for(self.wakeups.get(), wait_seconds)
            return True
        except TimeoutError:
            return False

    async def is_disconnected(self) -> bool:
        return self.closed


def cursors(frames: list[str]) -> list[int]:
    out = []
    for f in frames:
        if f.startswith("id: "):
            out.append(json.loads(f.split("\n")[1].removeprefix("data: "))["cursor"])
    return out


async def collect(world: World, stop_after: int, **kw) -> list[str]:
    frames: list[str] = []
    gen = stream_session_events(
        fetch_after=world.fetch_after,
        wait_wakeup=world.wait_wakeup,
        is_disconnected=world.is_disconnected,
        session_current=world.session_current,
        access_current=world.access_current,
        poll_seconds=0.05,
        **kw,
    )
    async for f in gen:
        frames.append(f)
        if len(cursors(frames)) >= stop_after:
            world.closed = True
    return frames


async def test_unpublished_events_arrive_in_order_without_gaps():
    world = World()
    world.db += [ev(1), ev(2)]

    async def writer():
        await asyncio.sleep(0.02)
        world.db.append(ev(3, "task/state"))  # 只写库、不发 Redis（任务状态）
        world.db.append(ev(4))  # 写库并发 Redis
        await world.wakeups.put(None)
        await asyncio.sleep(0.1)
        world.db.append(ev(5, "step/started"))  # 只写库，靠轮询取到

    task = asyncio.create_task(writer())
    frames = await asyncio.wait_for(collect(world, stop_after=5), 3)
    await task
    assert cursors(frames) == [1, 2, 3, 4, 5]


async def test_resume_after_cursor_and_keepalive_when_idle():
    world = World()
    world.db += [ev(1), ev(2), ev(3)]
    frames: list[str] = []
    gen = stream_session_events(
        fetch_after=world.fetch_after,
        wait_wakeup=world.wait_wakeup,
        is_disconnected=world.is_disconnected,
        session_current=world.session_current,
        access_current=world.access_current,
        after=2,
        poll_seconds=0.02,
        keepalive_seconds=0.05,
    )
    async for f in gen:
        frames.append(f)
        if any(x.startswith(":") for x in frames):
            world.closed = True
    assert cursors(frames) == [3]
    assert ": keepalive\n\n" in frames


@pytest.mark.parametrize("when", ["poll", "wake", "fetch", "batch"])
async def test_revoked_login_cannot_read_late_frames(when):
    world = World()
    if when in ("batch", "fetch"):
        world.db.extend([ev(1), ev(2)])

    async def fetch(cursor):
        assert world.active
        events = await world.fetch_after(cursor)
        if when == "fetch":
            world.active = False
        return events

    async def wake(_seconds):
        assert when in ("poll", "wake") and world.active
        world.active = False
        world.db.append(ev(1))
        return when == "wake"

    frames = []
    async for frame in stream_session_events(
        fetch_after=fetch,
        wait_wakeup=wake,
        is_disconnected=world.is_disconnected,
        session_current=world.session_current,
        access_current=world.access_current,
    ):
        frames.append(frame)
        if when == "batch":
            world.active = False
    assert cursors(frames) == ([1] if when == "batch" else [])
    assert frames[-1] == "event: session-expired\ndata: {}\n\n"


async def test_lost_conversation_does_not_expose_details_or_expire_login():
    world = World()

    async def unavailable(cursor):
        raise NotFound("private")

    frames = [
        f
        async for f in stream_session_events(
            fetch_after=unavailable,
            wait_wakeup=world.wait_wakeup,
            is_disconnected=world.is_disconnected,
            session_current=world.session_current,
            access_current=world.access_current,
        )
    ]
    assert frames == ["event: conversation-unavailable\ndata: {}\n\n"]


@pytest.mark.parametrize("when", ["inside_batch", "idle", "wakeup", "before_resume"])
async def test_changed_access_never_emits_buffered_sensitive_frame_or_keepalive(when):
    world = World()
    world.db = [ev(4), ev(7, "interaction/opened")]
    world.db[-1]["payload"] = {"token": "never-forward"}
    if when == "before_resume":
        world.access = False

    async def wait(_delay):
        world.access = False
        return when == "wakeup"

    frames = []
    async for frame in stream_session_events(
        fetch_after=world.fetch_after,
        wait_wakeup=wait,
        is_disconnected=world.is_disconnected,
        session_current=world.session_current,
        access_current=world.access_current,
        after=2 if when in ("inside_batch", "before_resume") else 7,
        keepalive_seconds=0.1,
    ):
        frames.append(frame)
        if when == "inside_batch":
            world.access = False
    assert cursors(frames) == ([4] if when == "inside_batch" else [])
    assert frames[-1] == "event: access-changed\ndata: {}\n\n"
    assert "never-forward" not in "".join(frames)
    assert "keepalive" not in "".join(frames)
