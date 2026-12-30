"""Workspace delivery pins and owner-authorized filing. No automatic reader."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OWNER
from test_workbench_ledger_db import db as db  # noqa: F401
from test_workbench_routes import make_client as make_client  # noqa: F401
from test_workbench_task_runtime_db import ANSWER, PLAN, ScriptedAppServer, drive, seed

from app.application.errors.exceptions import ServiceUnavailableError
from app.application.ports.expert_materials import FilingRefused
from app.application.workbench.agent_service import AgentService
from app.application.workbench.deliverable_check import (
    AgentDeliverableCheck,
    RawFile,
)
from app.application.workbench.outputs import (
    DeliveryFiles,
    FilingDecision,
    expert_of,
    output_name,
)
from app.bootstrap.workbench import workbench_stores
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.states import TaskState
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.http.web.workbench_expert import delivery_files

MD = "# 烟测\n\n回答在这里。\n".encode()


class Always:
    """代理说成稿在（验收时记下路径与那份的 sha256）：脚本化的 app-server 不发 fileChange。"""

    def __init__(self, content: bytes | None = MD) -> None:
        self.content = content

    async def exists(self, *, owner, directory, path):
        return True

    async def digest(self, *, owner, directory, path):
        if self.content is None:
            return None  # 问不到（老的电脑、离线）
        return hashlib.sha256(self.content).hexdigest()


class Reader:
    def __init__(self, content: bytes | None = MD, mtime_ms: int | None = None) -> None:
        self.content = content
        self.mtime_ms = mtime_ms
        self.error: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    async def read_bytes(self, *, owner, directory, path):
        self.calls.append({"owner": owner, "directory": directory, "path": path})
        if self.error is not None:
            raise self.error
        return None if self.content is None else RawFile(self.content, self.mtime_ms)


async def delivered(db, accepted: bytes | None = MD) -> str:  # noqa: F811
    """烟测委托跑到交付，写了一份成稿；委托人登录过（auth_user 里有 subject）。"""
    async with db() as s:
        await s.execute(
            text(
                """insert into auth_user (id, issuer, subject, roles, scopes)
                   values (:i, 'https://casdoor.test', 'user-123', '[]', '[]')"""
            ),
            {"i": OWNER},
        )
        await s.commit()
    fake = ScriptedAppServer([PLAN, ANSWER])
    await fake.start()
    try:
        runner, _, _, task_id = await seed(db, fake)
        runner.deliverables = Always(accepted)
        await drive(runner)
        for link in runner.links.values():
            if link.client:
                await link.client.close()
    finally:
        await fake.close()
    return task_id


async def rows(db) -> list[dict[str, Any]]:  # noqa: F811
    async with db() as s:
        found = await s.execute(text("select * from workbench_delivery_files"))
        return [dict(r) for r in found.mappings().all()]


@pytest.mark.parametrize("accepted", [MD, None])
async def test_delivery_only_pins_a_workspace_file(db, accepted):
    task_id = await delivered(db, accepted)
    async with db() as s:
        repo = WorkbenchRepository(s)
        task = await repo.get_task(task_id)
        assert task["state"] == TaskState.SUCCEEDED
        [row] = await repo.list_task_outputs(task_id)
        assert row["path"].startswith("底稿/") and row["path"].endswith("/烟测-回答.md")
        assert row["status"] == "workspace" and row["run_ref"] != task_id
        assert row["material_id"] is None and row["next_try_at"] is None
        assert row["accepted_sha256"] == (
            hashlib.sha256(accepted).hexdigest() if accepted else None
        )
        assert row["delivery_revision"] == 1 and row["file_version"] == 1
        artifact = (
            (
                await s.execute(
                    text("select * from workbench_artifacts where id=:id"),
                    {"id": row["artifact_id"]},
                )
            )
            .mappings()
            .one()
        )
        assert str(artifact["attempt_id"]) == row["run_ref"]
        assert str(artifact["task_id"]) == task_id
        assert await s.scalar(
            text("select to_regclass('workbench_task_outputs') is null")
        )
    async with db() as fresh:
        assert await WorkbenchRepository(fresh).list_task_outputs(task_id) == [row]


async def test_plan_reply_survives_blocked_capability_turn_record(db, monkeypatch):
    from app.application.workbench.runner import SandboxLink

    record = SandboxLink.record_capability_turn
    delayed = []

    async def delay_first_turn_record(link, thread_id, turn_id, scope):
        if not delayed:
            delayed.append(turn_id)
            # Pause before the session lock. Holding a selection row while
            # waiting for the receiver would block the receiver's session lock.
            async with db() as session, asyncio.timeout(10):
                while not await session.scalar(  # noqa: ASYNC110
                    text("""select exists(select 1 from workbench_session_events e
                            join workbench_sessions s on s.id=e.session_id
                            where s.thread_id=:thread and e.event_type='thread/tokenUsage/updated')"""),
                    {"thread": thread_id},
                ):
                    await asyncio.sleep(0.01)
        return await record(link, thread_id, turn_id, scope)

    monkeypatch.setattr(SandboxLink, "record_capability_turn", delay_first_turn_record)
    task_id = await delivered(db)
    assert len(delayed) == 1 and delayed[0]
    async with db() as session:
        repo = WorkbenchRepository(session)
        task = await repo.get_task(task_id)
        assert task["state"] == TaskState.SUCCEEDED
        assert await repo.list_task_events(task_id, types=("step/rejected",)) == []
    [output] = await rows(db)
    assert str(output["run_ref"]) != task_id and output["status"] == "workspace"
    assert output["accepted_sha256"] == hashlib.sha256(MD).hexdigest()


def test_the_expert_is_recorded_only_for_a_summoned_knowbot() -> None:
    summoned = {
        "pack_source": "knowmart",
        "profile_id": "knowbot:0b8a6c3e-1f2d-4c5b-9a7e-6d5c4b3a2f10@3",
        "profile_version": "3",
    }
    assert expert_of(summoned) == ("0b8a6c3e-1f2d-4c5b-9a7e-6d5c4b3a2f10", "3")
    assert expert_of({"pack_source": "builtin", "profile_id": "SMOKE"}) == (None, None)
    # 名字带上相对路径（同一次交付不同目录的同名成稿各是各的），超长截掉、加短哈希
    assert output_name("底稿\\a\\成稿.md") == "底稿／a／成稿.md"
    assert output_name("成稿.md") == "成稿.md"
    long = output_name("底稿/" + "很长的目录" * 60 + "/成稿.md")
    assert len(long) == 200 and long.endswith(".md") and "~" in long
    assert long != output_name("底稿/" + "很长的目录" * 60 + "/成稿2.md")


def test_two_supported_paths_have_distinct_storage_keys():
    paths = ("分析/年报.md", "分析／年报.md")
    from app.domain.workbench.packs import safe_relative_path

    assert all(map(safe_relative_path, paths))
    assert len({output_name(path) for path in paths}) == 2


@pytest.mark.parametrize("accepted", [MD, None])
async def test_partial_reads_cannot_be_filed(db, accepted):  # noqa: F811
    await delivered(db, accepted=accepted)
    now = datetime.now(UTC)
    async with db() as session, session.begin():
        await WorkbenchRepository(session).put_relay_identity(
            OWNER,
            relay_user="u",
            agent_token_ciphertext="test",
            sandbox_token_ciphertext="test",
        )
    service = create_autospec(AgentService, instance=True, spec_set=True)
    service.call.return_value = {
        "content": base64.b64encode(MD[:5]).decode(),
        "version": "a" * 64,
        "size": len(MD),
        "mtime": int(now.timestamp() * 1000),
        "eof": False,
    }
    reader = AgentDeliverableCheck(service, workbench_stores(db))

    local = dict(
        owner=OWNER, directory="/home/u/research/proj", path=(await rows(db))[0]["path"]
    )
    with pytest.raises(WorkbenchError) as caught:
        await reader.read_bytes(**local)
    assert caught.value.code == "agent_service_failed"
    service.call.return_value.update(content=base64.b64encode(MD).decode(), eof=True)
    full = await reader.read_bytes(**local)
    assert full and full.content == MD
    assert (await rows(db))[0]["status"] == "workspace"


class Library:
    def __init__(self):
        self.uploads = []
        self.checks = []
        self.lookups = []
        self.receipt: dict[str, Any] | None = None
        self.reject: str | None = None
        self.abort = False
        self.legacy: dict[str, Any] = {}

    async def check_delivery(self, source):
        self.checks.append(source)
        return self.receipt

    async def personal_receipt(self, subject, operation):
        self.lookups.append((subject, operation))
        return self.receipt

    async def save_delivery(self, operation, source, content):
        self.uploads.append((operation, source, content))
        if self.reject:
            raise FilingRefused(self.reject)
        request_digest = hashlib.sha256(
            json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        self.receipt = dict(
            operation=operation,
            material_id=str(uuid.uuid4()),
            version_no=1,
            origin="workspace:{task}:{run}:{delivery}:{revision}:{file}:{version}".format(
                **source
            ),
            sha256=hashlib.sha256(content).hexdigest(),
            request_digest=request_digest,
        )
        if self.abort:
            raise ServiceUnavailableError("lost reply", code="knowbase_unavailable")
        return self.receipt

    async def find_output(self, **params):
        self.lookups.append(params)
        return self.legacy


async def test_file_decision_recovery_uses_remote_receipt_even_when_local_copy_disappears(
    db, make_client
):
    task = await delivered(db)
    [row] = await rows(db)
    library, reader = Library(), Reader()
    library.abort = True
    from fastapi import Depends

    from app.infrastructure.storage.postgres import get_db_session

    def service(session=Depends(get_db_session)):
        return DeliveryFiles(
            WorkbenchRepository(session, browser_view=True),
            library,
            enabled=True,
            reader=reader,
        )

    make_client.app.dependency_overrides[delivery_files] = service
    path = f"/api/workbench/tasks/{task}/files/{row['id']}/filing"
    async with make_client(str(uuid.uuid4())) as stranger:
        assert (await stranger.post(path, json={"action": "check"})).status_code == 404
        assert library.checks == []
    async with make_client(OWNER) as client:
        preview = await client.post(path, json={"action": "check"})
        assert preview.status_code == 200, preview.text
        assert not reader.calls and not library.uploads
        op = str(uuid.uuid4())
        decision = dict(operation=op, preview=preview.json()["preview"])
        assert (
            await client.post(path, json={**decision, "preview": "a" * 64})
        ).status_code == 409
        assert not reader.calls
        first = await client.post(path, json=decision)
        assert first.status_code == 200, first.text
        assert first.json()["status"] == "saving" and first.json()["operation"] == op
        reader.content = None
        # An eligibility change after remote success cannot change the original receipt.
        async with db() as session, session.begin():
            await WorkbenchRepository(session).insert_task_resolution(
                dict(
                    task_id=task,
                    resolution_id="res-2",
                    revision=2,
                    consumer="expert:x@1",
                    params={},
                    grant_ref="knowbench:run:out-2",
                    status="ready",
                    detail={"can_retain": False},
                )
            )
        assert len(library.uploads) == 1
        result = await client.post(path, json={"action": "check"})
        assert result.json()["status"] == "saved", result.text
        assert library.receipt is not None
        assert result.json()["material_id"] == library.receipt["material_id"]
        assert library.lookups == [("user-123", op)] * 2
        assert (await client.post(path, json=decision)).json() == result.json()
        assert len(reader.calls) == len(library.uploads) == 1


@pytest.mark.parametrize(
    "reason",
    [
        "offline",
        "changed",
        "quota_exceeded",
        "type_not_allowed",
        "retention_denied",
        "no_hash",
        "binary",
    ],
)
async def test_only_the_confirmed_bytes_can_be_sent(db, reason):
    content = b"\xff\x00\x02" if reason == "binary" else MD
    task = await delivered(db, accepted=None if reason == "no_hash" else content)
    [row] = await rows(db)
    key = str(row["id"])
    reader = Reader(
        {"offline": None, "changed": b"not the delivery"}.get(reason, content), 0
    )
    library = Library()
    if reason in {"quota_exceeded", "type_not_allowed", "retention_denied"}:
        library.reject = reason
    async with db() as session:
        repo = WorkbenchRepository(session)
        files = DeliveryFiles(repo, library, reader=reader, enabled=False)
        assert (await files.check(OWNER, task, key))["status"] == "closed"
        files.enabled = True
        view = await files.check(OWNER, task, key)
        if reason == "no_hash":
            assert (
                view["status"] == "unverified"
                and not reader.calls
                and not library.checks
            )
            return
        decision = FilingDecision(operation=uuid.uuid4(), preview=view["preview"])
        result = await files.check(OWNER, task, key, decision)
        if reason == "binary":
            assert result["status"] == "saved"
            assert library.uploads[0][2] == content
        else:
            assert result["status"] == "declined" and result["reason"] == reason
            assert len(library.uploads) == int(library.reject is not None)
            await files.check(OWNER, task, key, decision)
            assert len(reader.calls) == 1
        assert (await repo.get_task(task))["state"] == TaskState.SUCCEEDED


async def test_two_windows_and_mismatched_remote_receipts(db):
    task = await delivered(db)
    [row] = await rows(db)
    key = str(row["id"])
    reader, library = Reader(), Library()
    library.abort = True

    async def run(approve=None):
        async with db() as session:
            service = DeliveryFiles(
                WorkbenchRepository(session), library, reader=reader, enabled=True
            )
            return await service.check(OWNER, task, key, approve)

    preview = await run()
    await asyncio.gather(
        *(
            run(FilingDecision(operation=uuid.uuid4(), preview=preview["preview"]))
            for _ in range(2)
        )
    )
    assert len(library.uploads) == len(reader.calls) == 1
    original = library.receipt
    assert original is not None
    for field, value in [
        ("sha256", "e" * 64),
        ("version_no", 0),
        ("operation", str(uuid.uuid4())),
        ("request_digest", "x"),
        ("origin", "other"),
    ]:
        library.receipt = {**original, field: value}
        assert (await run())["status"] == "conflict"
        assert (await rows(db))[0]["status"] == "saving"
    library.receipt = None
    assert (await run())["status"] == "saving"
    library.receipt = original
    assert (await run())["status"] == "saved"
    assert len(library.uploads) == len(reader.calls) == 1


async def test_old_unconfirmed_records_only_resolve_exact_history(db):
    task = await delivered(db)
    key = str(uuid.uuid4())
    reader, library = Reader(), Library()
    sha = hashlib.sha256(MD).hexdigest()
    async with db() as session:
        await session.execute(
            text("""INSERT INTO workbench_delivery_files
            (id,task_id,run_ref,path,status,accepted_sha256,attempts,next_try_at)
            VALUES (:id,:task,:run,'old.md','unconfirmed',:sha,1,now())"""),
            dict(id=key, task=task, run=task, sha=sha),
        )
        await session.commit()
        files = DeliveryFiles(
            WorkbenchRepository(session), library, reader=reader, enabled=False
        )
        library.legacy = dict(
            material_id=str(uuid.uuid4()), version_no=1, sha256="b" * 64
        )
        assert (await files.check(OWNER, task, key))["status"] == "conflict"
        assert library.lookups == [
            dict(
                beneficiary="user-123",
                task_ref="knowbench:task:" + task,
                run_ref=task,
                name="old.md",
            )
        ]
        library.legacy["sha256"] = sha
        assert (await files.check(OWNER, task, key))["status"] == "written"
        assert not reader.calls and not library.uploads


@pytest.mark.parametrize(
    ("gaps", "incomplete"),
    [
        ([{"item": "上一年比较：你没要", "required": False}], False),
        ([{"item": "最近一年的年报：没取到", "required": True}], True),
        ([], False),
    ],
)
async def test_a_listed_task_carries_its_grant_ref_and_the_incomplete_mark(
    db,  # noqa: F811
    gaps,
    incomplete,
):
    """第二轮第 6、7 条：有清单的一律带这件委托的运行授权 ref（钉没钉数据都带，knowbase
    按 ref 下的授权与读数算上限）；只有必需的缺了、用户照做才标「数据不全」，可选的不算。"""
    task_id = await delivered(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        async with repo.transaction():
            await repo.insert_task_resolution(
                {
                    "task_id": task_id,
                    "resolution_id": "res-1",
                    "revision": 2,
                    "consumer": "expert:k@1",
                    "params": {},
                    "grant_ref": "knowbench:run:out-1",
                    "status": "ready",
                    "detail": {"incomplete": [g["item"] for g in gaps], "gaps": gaps},
                }
            )
    [row] = await rows(db)
    library = Library()
    async with db() as session:
        files = DeliveryFiles(
            WorkbenchRepository(session), library, reader=Reader(), enabled=True
        )
        await files.check(OWNER, task_id, str(row["id"]))
        [source] = library.checks
        assert source["grant_ref"] == "knowbench:run:out-1"
        assert source["incomplete"] is incomplete


async def test_reused_decision_is_checked_before_reading_local_bytes(db):
    task = await delivered(db)
    [row] = await rows(db)
    item = str(row["id"])
    reader, library = Reader(), Library()
    async with db() as session:
        files = DeliveryFiles(
            WorkbenchRepository(session), library, reader=reader, enabled=True
        )
        decision = FilingDecision(
            operation=uuid.uuid4(),
            preview=(await files.check(OWNER, task, item))["preview"],
        )

        async def wrong_receipt(subject, operation):
            return dict(operation=operation, origin="another-delivery")

        library.personal_receipt = wrong_receipt
        result = await files.check(OWNER, task, item, decision)
        assert result["status"] == "conflict"
        assert not reader.calls and not library.uploads
        assert (await rows(db))[0]["status"] == "workspace"
