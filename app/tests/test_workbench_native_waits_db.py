"""A native turn can ask two independent questions before either is answered."""

from decimal import Decimal

import pytest
from sqlalchemy import text
from test_workbench_ledger_db import OTHER, OWNER, handover, seed
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client

from app.application.workbench.expert_desk import ExpertDesk
from app.application.workbench.interactions import answer_interaction
from app.application.workbench.ledger import Ledger
from app.domain.workbench.ai_roles import NO_AI
from app.domain.workbench.errors import InteractionRejected, NotFound
from app.domain.workbench.models import InteractionPrompt
from app.domain.workbench.states import AttemptState, TaskState, WaitingReason
from app.infrastructure.workbench.repository import WorkbenchRepository


async def start(db):
    _, _, sid = await seed(db, kind="expert")
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        tid = (await led.handover(handover(sid), owner_actor_id=OWNER))["task_id"]
        await led.transition(tid, TaskState.VALIDATING)
        await led.transition(tid, TaskState.QUEUED)
        aid = (
            await led.open_attempt(
                tid,
                human_role="not_required",
                ai_role=NO_AI,
                step_id="compare",
                step_version="1",
                reserve=Decimal("0.5"),
            )
        )["attempt_id"]
        await led.attempt_transition(aid, AttemptState.RUNNING, turn_id="one-turn")
        return sid, tid, aid


def prompt_for(rid):
    return InteractionPrompt(
        title="动作" + rid,
        question="允许一次吗？",
        subject={
            "request_id": rid,
            "native_binding": rid * 64,
            "approval_kind": "codex",
            "registry_action": "command",
            "threadId": "thread",
            "turnId": "one-turn",
            "itemId": rid,
            "command": "wc -l /p/" + rid,
            "cwd": "/p",
        },
        options=[
            {"id": "accept", "label": "允许一次"},
            {"id": "decline", "label": "拒绝"},
        ],
    )


def digest_for(rid):
    from app.domain.workbench.native_approval import digest

    return digest(prompt_for(rid).model_dump())


async def ask(led, tid, aid, rid):
    return await led.open_interaction(
        tid,
        kind="tool_approval",
        attempt_id=aid,
        waiting_reason=WaitingReason.APPROVAL,
        subject_digest=digest_for(rid),
        prompt=prompt_for(rid),
    )


@pytest.mark.parametrize("order", ["ab", "ba"])
async def test_two_questions_in_one_turn_can_be_decided_in_either_order(db, order):
    sid, tid, aid = await start(db)
    first, last = order
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        led = Ledger(repo)
        pair = {r: await ask(led, tid, aid, r) for r in "ab"}
        desk = ExpertDesk(repo)
        both = await desk.waiting_page(owner_actor_id=OWNER)
        assert both["total"] == 2
        assert {i["attempt_id"] for i in both["interactions"]} == {aid}
        revision = (await repo.get_task(tid))["state_version"]
        assert {i["target_state_version"] for i in both["interactions"]} == {revision}

        async def respond(r, decision, **extra):
            args = {
                "token": pair[r]["token"],
                "owner_actor_id": OWNER,
                "subject_digest": digest_for(r),
                "response": {"decision": decision},
            }
            return await answer_interaction(
                repo, pair[r]["interaction_id"], **(args | extra)
            )

        with pytest.raises(NotFound):
            await respond(first, "accept", owner_actor_id=OTHER)
        with pytest.raises(InteractionRejected):
            await respond(first, "accept", subject_digest=digest_for(last))
        with pytest.raises(InteractionRejected):
            await respond(first, "accept", token=pair[last]["token"])
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 2
        result = await respond(first, "decline")
        assert result["state"] == "WAITING"
        task = await repo.get_task(tid)
        assert str(task["active_interaction_id"]) == pair[last]["interaction_id"]
        assert task["state"] == "WAITING"
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 1
        with pytest.raises(InteractionRejected):
            await respond(first, "accept")
        original = await desk.review(
            pair[first]["interaction_id"], owner_actor_id=OWNER
        )
        assert original["decision"]["chosen"] == "decline"
        assert original["pending"]["options"] == []
        assert (
            await s.scalar(
                text(
                    "select count(*) from workbench_commands where session_id=:sid and kind='task.drive'"
                ),
                {"sid": sid},
            )
        ) == 0
        result = await respond(last, "accept")
        assert result["state"] == "QUEUED"
        assert (await desk.waiting_page(owner_actor_id=OWNER))["total"] == 0
        commands = (
            await s.execute(
                text(
                    "select kind,payload from workbench_commands where session_id=:sid"
                ),
                {"sid": sid},
            )
        ).all()
        assert sum(kind == "task.drive" for kind, _ in commands) == 1
        answers = [p for k, p in commands if k == "approval.respond"]
        assert len(answers) == 2
        assert {p["request_id"]: p["response"]["decision"] for p in answers} == {
            first: "decline",
            last: "accept",
        }
        assert all("token" not in str(p) for p in answers)


async def test_current_revision_after_late_usage_and_other_tab(db, make_client):
    sid, tid, aid = await start(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        first = await ask(Ledger(repo), tid, aid, "a")
        second = await ask(Ledger(repo), tid, aid, "b")
        task = await repo.get_task(tid)
        revision = task["state_version"]
        async with repo.transaction():
            await repo.settle_task_budget(
                tid, expected_version=revision, budget=task["budget"]
            )
    url = "/api/workbench/interactions/" + first["interaction_id"]
    body = {
        "token": first["token"],
        "decision": "accept",
        "subject_digest": digest_for("a"),
    }
    async with make_client(OWNER) as http:
        for stale in (body, body | {"target_state_version": revision}):
            assert (await http.post(url + "/respond", json=stale)).status_code == 409
        page = (await http.get("/api/workbench/interactions")).json()
        assert page["total"] == 2
        assert {r["target_state_version"] for r in page["interactions"]} == {
            revision + 1
        }
        async with db() as s:
            assert (
                await s.scalar(
                    text("select count(*) from workbench_commands where session_id=:s"),
                    {"s": sid},
                )
                == 0
            )
        valid = body | {"target_state_version": revision + 1}
        reply = await http.post(url + "/respond", json=valid)
        assert reply.status_code == 200
        assert reply.json()["state"] == "WAITING"
        assert "token" not in reply.text
        assert (
            await http.post(url + "/respond", json=valid | {"decision": "decline"})
        ).status_code == 409
        actual = (await http.get(url)).json()["interaction"]
        assert actual["decision"]["chosen"] == "accept"
        assert actual["decision"]["receipt"] == {
            "kind": "codex",
            "delivery": "submitted",
            "outcome": None,
        }
        assert not actual["pending"]["options"] and not actual["subject"]
        (other,) = (await http.get("/api/workbench/interactions")).json()[
            "interactions"
        ]
        assert other["interaction_id"] == second["interaction_id"]


@pytest.mark.parametrize("withdrawal", ["recipient", "expired"])
async def test_one_unavailable_request_does_not_claim_its_sibling(
    db, make_client, withdrawal
):
    sid, tid, aid = await start(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        first = await ask(Ledger(repo), tid, aid, "a")
        second = await ask(Ledger(repo), tid, aid, "b")
        revision = (await repo.get_task(tid))["state_version"]
        update = (
            "audience='service'"
            if withdrawal == "recipient"
            else "expires_at=now()-interval '1 minute'"
        )
        async with repo.transaction():
            await s.execute(
                text("update workbench_interactions set " + update + " where id=:i"),
                {"i": first["interaction_id"]},
            )
    async with make_client(OWNER) as http:
        root = "/api/workbench"
        for endpoint in ("/tasks", "/tasks/" + tid, "/tasks/" + tid + "/steps"):
            page = await http.get(root + endpoint)
            assert page.status_code == 200
            assert first["interaction_id"] not in page.text
            assert second["interaction_id"] in page.text
        for key, item, status in (
            ("a", first, 404 if withdrawal == "recipient" else 409),
            ("b", second, 200),
        ):
            response = await http.post(
                root + "/interactions/" + item["interaction_id"] + "/respond",
                json={
                    "target_state_version": revision,
                    "decision": "decline",
                    "token": item["token"],
                    "subject_digest": digest_for(key),
                },
            )
            assert response.status_code == status
        actual = await http.get(root + "/tasks/" + tid)
        assert actual.json()["task"]["state"] == "WAITING"
        assert actual.json()["task"]["active_interaction_id"] is None
    async with db() as s:
        assert (
            await s.execute(
                text(
                    "select kind,payload->>'request_id' from workbench_commands where session_id=:s"
                ),
                {"s": sid},
            )
        ).all() == [("approval.respond", "b")]


async def test_late_completion_does_not_cancel_new_questions_and_real_turn_end_prevents_reply(
    db,
):
    sid, tid, aid = await start(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        led = Ledger(repo)
        first = await ask(led, tid, aid, "a")
        with pytest.raises(InteractionRejected):
            await ask(led, tid, aid, "a")
        with pytest.raises(InteractionRejected):
            await ask(led, tid, OTHER, "b")
        await ask(led, tid, aid, "b")
        assert not await led.end_turn_waits(tid, attempt_id=OTHER)
        assert len(await repo.list_interactions(session_id=sid)) == 2
        assert await led.end_turn_waits(tid, attempt_id=aid)
        assert not await led.end_turn_waits(tid, attempt_id=aid)
        with pytest.raises(InteractionRejected):
            await led.respond_interaction(
                first["interaction_id"],
                token=first["token"],
                response={"decision": "accept"},
                subject_digest=digest_for("a"),
                owner_actor_id=OWNER,
            )
        assert (
            len(await repo.list_interactions(session_id=sid, status="cancelled")) == 2
        )
        assert (
            await s.scalar(
                text("select count(*) from workbench_commands where session_id=:s"),
                {"s": sid},
            )
            == 0
        )


async def test_native_two_answer_ids_return_original_and_queue_one_reply(
    db, make_client
):
    import asyncio
    from uuid import uuid4

    sid, tid, aid = await start(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        first = await ask(Ledger(repo), tid, aid, "a")
        await ask(Ledger(repo), tid, aid, "b")
        version = (await repo.get_task(tid))["state_version"]
    url = "/api/workbench/interactions/" + first["interaction_id"] + "/respond"
    payload = {
        "token": first["token"],
        "subject_digest": digest_for("a"),
        "target_state_version": version,
    }
    allow = payload | {"decision": "accept", "answer_id": str(uuid4())}
    decline = payload | {"decision": "decline", "answer_id": str(uuid4())}
    async with make_client(OWNER) as http:
        one, two = await asyncio.gather(
            http.post(url, json=allow), http.post(url, json=decline)
        )
        assert one.status_code == two.status_code == 200, (one.text, two.text)
        original = one.json()["native_decision"]
        assert two.json()["native_decision"] == original
        assert original in [
            {"decision": x["decision"], "answer_id": x["answer_id"]}
            for x in [allow, decline]
        ]
        assert "token" not in one.text + two.text
        opposite = decline if original["decision"] == "accept" else allow
        assert (
            await http.post(url, json=opposite | {"answer_id": original["answer_id"]})
        ).status_code == 409
        assert (
            await http.post(url, json=allow | {"token": "wrong" * 8})
        ).status_code == 409
    async with db() as s:
        assert (
            await s.scalar(
                text(
                    "select count(*) from workbench_commands where session_id=:sid and kind='approval.respond'"
                ),
                {"sid": sid},
            )
            == 1
        )
        assert (
            len(
                await WorkbenchRepository(s).list_interactions(
                    session_id=sid, status="pending"
                )
            )
            == 1
        )


@pytest.mark.parametrize(
    "bad", ["accept_task", "acceptForSession", "accept_read_scope", "invented"]
)
async def test_native_approval_rejects_extra_decisions_even_with_an_exact_digest(
    db, bad
):
    from app.domain.workbench.errors import InteractionRejected
    from app.domain.workbench.native_approval import digest, visible_prompt

    _, tid, aid = await start(db)
    prompt = prompt_for("a")
    prompt.options.extend(
        [{"id": bad, "label": "other"}, {"value": "cancel", "label": "other"}]
    )
    fingerprint = digest(prompt.model_dump())
    async with db() as session:
        repo = WorkbenchRepository(session)
        ledger = Ledger(repo)
        opened = await ledger.open_interaction(
            tid,
            kind="tool_approval",
            attempt_id=aid,
            waiting_reason=WaitingReason.APPROVAL,
            subject_digest=fingerprint,
            prompt=prompt,
        )
        iid = opened["interaction_id"]
        item = await repo.get_interaction(iid)
        assert [o["id"] for o in visible_prompt(item)["options"]] == [
            "accept",
            "decline",
        ]
        for choice in (bad, "cancel"):
            with pytest.raises(InteractionRejected):
                await ledger.respond_interaction(
                    iid,
                    token=opened["token"],
                    owner_actor_id=OWNER,
                    subject_digest=fingerprint,
                    target_state_version=item["target_state_version"],
                    response={"decision": choice},
                )
        assert (await repo.get_interaction(iid))["status"] == "pending"
