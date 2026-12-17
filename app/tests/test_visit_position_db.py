"""A return to an interaction must never select the latest task instead."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_pending_db import add

from app.application.dto.visit_snapshot import Visitor
from app.application.errors.exceptions import NotFoundError
from app.application.workbench.ledger import Ledger
from app.infrastructure.repositories import visit_position as location
from app.infrastructure.repositories.visit_bookmarks import Position
from app.infrastructure.workbench.repository import WorkbenchRepository


@pytest.mark.parametrize("key", ["conversation", "task"])
def test_no_fallback_from_retired_query_fields(key):
    with pytest.raises(ValidationError):
        Position(locale="en", page="workbench", selectors={key: str(uuid4())})


async def test_return_binds_owner_conversation_and_exact_request(db, monkeypatch):
    monkeypatch.setattr(
        location, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    _, _, sid = await seed(db)
    _, _, other = await seed(db, owner=OTHER)
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            project = str((await repo.get_session(sid))["project_id"])
            a, _ = await add(repo, sid)
            b, _ = await add(repo, sid)
            foreign, _ = await add(repo, other)
        owner = Visitor(UUID(OWNER), "iss", "self")
        page = f"workbench/projects/{project}/c/{sid}"

        async def read(iid, where=page):
            pos = Position(locale="en", page=where, selectors={"interaction": iid})
            return await location.inspect_position(owner, pos.page, pos.selectors)

        first = await read(a)
        second = await read(b)
        assert (
            first.item and first.item.kind == "interaction" and str(first.item.key) == a
        )
        assert first.revision != second.revision
        assert first == await location.linked_position(owner, "interaction", UUID(a))
        assert (await location.linked_position(owner, "conversation", UUID(sid))).item
        assert (await location.linked_position(owner, "project", UUID(project))).item
        with pytest.raises(NotFoundError):
            await location.linked_position(owner, "interaction", UUID(foreign))
        with pytest.raises(NotFoundError):
            await location.linked_position(owner, "material", UUID(a))
        for wrong in (foreign, str(uuid4()), "not-an-id"):
            with pytest.raises(NotFoundError):
                await read(wrong)
        for wrong in (
            "workbench",
            f"workbench/chat/{sid}",
            f"workbench/projects/{uuid4()}/c/{sid}",
        ):
            with pytest.raises(NotFoundError):
                await read(a, wrong)
        with pytest.raises(NotFoundError):
            await location.inspect_position(
                owner, page, {"interaction": a, "commission": str(uuid4())}
            )
        async with repo.transaction():
            await session.execute(
                text(
                    "update workbench_interactions set expires_at=now()-interval '10 seconds' where id=:id"
                ),
                dict(id=b),
            )
        assert await read(a) == first
        assert await read(b) != second
        async with repo.transaction():
            await session.execute(
                text(
                    "update workbench_interactions set audience='service' where id=:id"
                ),
                dict(id=a),
            )
        with pytest.raises(NotFoundError):
            await read(a)
        with pytest.raises(NotFoundError):
            await location.linked_position(owner, "interaction", UUID(a))


async def test_return_to_commission_checks_exact_project_and_upload_ref_is_scoped(
    db, monkeypatch
):
    monkeypatch.setattr(
        location, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    _, _, sid = await seed(db, kind="expert")
    owner = Visitor(UUID(OWNER), "iss", "self")
    async with db() as session:
        repo = WorkbenchRepository(session)
        task = (await Ledger(repo).handover(handover(sid), owner_actor_id=OWNER))[
            "task_id"
        ]
        project = str((await repo.get_session(sid))["project_id"])
    page = f"workbench/projects/{project}/c/{sid}"
    selector = {"commission": str(task)}
    Position(locale="zh-CN", page=page, selectors=selector)
    original = await location.inspect_position(owner, page, selector)
    assert original == await location.linked_position(owner, "task", UUID(str(task)))
    assert await location.inspect_position(owner, "workbench", {"ref": str(task)})
    for wrong in (
        {"commission": str(uuid4())},
        {**selector, "resource": str(uuid4())},
        {"ref": str(task)},
    ):
        with pytest.raises(NotFoundError):
            await location.inspect_position(owner, page, wrong)

    async with db.begin() as session:
        locator = await session.scalar(
            text("""INSERT INTO workbench_resource_returns
            (actor_id,project_id,session_id,commission_id,task_id,basis,target_id,evidence_digest)
            VALUES (:owner,:pid,:sid,:task,:task,'usage',gen_random_uuid(),'evidence')
            RETURNING reference"""),
            dict(owner=OWNER, pid=project, sid=sid, task=task),
        )
    resource = {**selector, "resource": str(locator)}
    assert await location.inspect_position(owner, page, resource)
    async with db.begin() as session:
        await session.execute(
            text(
                "update workbench_resource_returns set expires_at=now() where reference=:id"
            ),
            dict(id=locator),
        )
    with pytest.raises(NotFoundError):
        await location.inspect_position(owner, page, resource)

    intake = f"workbench/projects/{project}/expert/new"
    match = {"formalMatch": str(task)}
    with pytest.raises(NotFoundError):
        await location.inspect_position(owner, intake, match)
    async with db.begin() as session:
        await session.execute(
            text("""UPDATE workbench_tasks SET profile_id='FIND_EXPERT',
            profile_version='5' WHERE id=:id"""),
            dict(id=task),
        )
    assert await location.inspect_position(owner, intake, match)
    with pytest.raises(NotFoundError):
        await location.inspect_position(owner, intake, {**match, "from": sid})


async def test_return_to_history_or_expert_input_only_sees_own_objects(db, monkeypatch):
    monkeypatch.setattr(
        location, "get_postgres", lambda: SimpleNamespace(session_factory=db)
    )
    _, _, sid = await seed(db)
    async with db.begin() as session:
        project = str(
            (await WorkbenchRepository(session).get_session(sid))["project_id"]
        )
        account = await session.scalar(
            text("""INSERT INTO workbench_capability_assets
            (id,owner_actor_id,kind,name,status,revision,detail,request_id,request_digest)
            VALUES (gen_random_uuid(),:owner,'connection','demo','disabled',3,
            '{"oauth":{"protocol":"a2a"}}','check','test') RETURNING id"""),
            dict(owner=OWNER),
        )
    p = Visitor(UUID(OWNER), "iss", "self")
    intake = f"workbench/projects/{project}/expert/new"
    assert await location.inspect_position(p, intake, {"from": sid})
    history = "workbench/agents"
    selected = {"tab": "external", "connection": str(account)}
    assert (await location.inspect_position(p, history, selected)).revision == "3"
    for page, values in ((history, selected), (intake, {"from": sid})):
        with pytest.raises(NotFoundError):
            await location.inspect_position(
                Visitor(UUID(OTHER), "iss", "other"), page, values
            )
    with pytest.raises(NotFoundError):
        await location.inspect_position(p, history, {**selected, "tab": "mine"})


def test_empty_draft_keeps_visit_fingerprint_and_draft_marker_is_local():
    import hashlib
    import time

    from app.infrastructure.repositories.visit_bookmarks import Bookmark, OpenVisit

    receipt = Bookmark(
        request=OpenVisit(
            locale="en", page="workbench", section="profile", operation_id=uuid4()
        ),
        revision="home",
        ref=uuid4(),
        expires=int(time.time()) + 1800,
    )
    original = receipt.model_dump_json(exclude={"request": {"tab_draft"}})
    proof = receipt.proof("knowbench")
    assert proof.fingerprint == hashlib.sha256(original.encode()).hexdigest()
    nonce = uuid4()
    other = receipt.model_copy(
        update={"request": receipt.request.model_copy(update={"tab_draft": nonce})}
    )
    changed = other.proof("knowbench")
    assert changed.fingerprint != proof.fingerprint
    assert str(nonce) not in changed.model_dump_json()


def test_only_expert_pages_preserve_one_complete_method_version():
    project = uuid4()
    intake = f"workbench/projects/{project}/expert/new"
    method = {
        "methodId": str(uuid4()),
        "methodVersion": "12",
        "methodDigest": "sha256:" + "a" * 64,
    }
    assert location._position(intake, method) == {"project": project}
    home = {**method, "mode": "expert"}
    assert location._position("workbench", home) == {}
    for page, params in [
        ("workbench", method),
        ("workbench", {**home, "mode": "chat"}),
        ("workbench/agents", method),
        (intake, {"methodId": method["methodId"]}),
        (intake, {**method, "methodVersion": "01"}),
        (intake, {**method, "methodVersion": "9007199254740992"}),
        (intake, {**method, "methodId": "invalid"}),
        (intake, {**method, "methodDigest": "invalid"}),
    ]:
        with pytest.raises(NotFoundError):
            location._position(page, params)
