"""Service questions authorize exactly one isolated interactor, never a personal chat."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from model_connection_fixture import disable_model, register_model
from sqlalchemy import text
from test_instruction_requests_db import PRICES, ROUTE
from test_instruction_runner_db import drive, stack
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db

from app.application.workbench.capabilities import Capabilities
from app.application.workbench.formal_methods import FormalMethods
from app.application.workbench.instruction_requests import InstructionRequests
from app.application.workbench.service_answers import accept, receipt, review
from app.domain.service_answer import Accept, Question, Reference, Target
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.errors import IdempotencyConflict, NotFound
from app.domain.workbench.instruction_requests import leaf_responses_body
from app.domain.workbench.service_answer import ServiceAnswer
from app.infrastructure.workbench.repository import WorkbenchRepository

engine = partial(
    InstructionRequests.for_account,
    routes=(ROUTE,),
    provider=ROUTE.provider,
    model=ROUTE.model,
    prices=PRICES,
    default_url=ROUTE.base_url,
)


def service(repo):
    return Capabilities(repo, None, instruction_service=engine)


async def prepare(db, *, cipher):
    _, sandbox, _ = await seed(db)
    question = Question(
        target=Target(inquiry=uuid4(), reception=uuid4(), message=uuid4()),
        text="How can I read the receipt?",
        language="en",
        sources=(Reference(id=uuid4(), revision=1, title="View my receipt"),),
    )
    async with db() as session:
        repo = WorkbenchRepository(session)
        async with repo.transaction():
            with pytest.raises(CapabilityError):
                await review(service(repo), OWNER, question.fingerprint())
            cred = await register_model(
                repo,
                owner_actor_id=OWNER,
                provider=ROUTE.provider,
                model_names=[ROUTE.model],
                sandbox_id=sandbox,
                base_url=ROUTE.base_url,
                cipher=cipher,
            )
            price, _, _ = await review(service(repo), OWNER, question.fingerprint())
    cmd = Accept(question=question, operation=uuid4(), basis=price.basis)

    async def submit(body):
        async with db() as session:
            return await accept(service(WorkbenchRepository(session)), OWNER, body)

    changed = cmd.model_copy(
        update={"question": question.model_copy(update={"text": "Another request"})}
    )
    with pytest.raises(CapabilityError):
        await submit(changed)
    first, second = await asyncio.gather(submit(cmd), submit(cmd))
    assert first == second and first.state == "pending"
    with pytest.raises(IdempotencyConflict):
        await submit(changed)
    with pytest.raises(IdempotencyConflict):
        await submit(cmd.model_copy(update={"operation": uuid4()}))
    task = str(first.task)

    @asynccontextmanager
    async def host():
        async with db() as session:
            yield await engine(FormalMethods(WorkbenchRepository(session)), OWNER)

    async with host() as svc:
        t = await svc.repo.get_task(task)
        assert t["project_id"] is t["environment_id"] is t["project_root"] is None
        snap = ServiceAnswer.load(t)
        assert (
            await svc.repo.session.scalar(
                text(
                    "SELECT count(*) FROM workbench_commands WHERE payload->>'task_id'=:id"
                ),
                {"id": task},
            )
            == 1
        )
        with pytest.raises(NotFound):
            await receipt(
                svc.repo, str(uuid4()), question.target.message, cmd.operation
            )
        with pytest.raises(NotFound):
            await receipt(svc.repo, OWNER, question.target.message, uuid4())
        browser = WorkbenchRepository(svc.repo.session, browser_view=True)
        assert all(
            r["id"] != t["session_id"]
            for r in await browser.list_sessions(owner_actor_id=OWNER)
        )
        with pytest.raises(NotFound):
            await browser.get_task(task, owner_actor_id=OWNER)
        with pytest.raises(NotFound):
            await browser.get_session(str(t["session_id"]), owner_actor_id=OWNER)
    wire = leaf_responses_body(snap.job(), ROUTE.model, ROUTE.output_tokens)
    wire["input"] = wire["input"][1:]
    return host, task, cred, wire


@pytest.mark.parametrize("mode", ["article", "invalid", "disabled"])
async def test_service_interactor_dispatch(db, mode):
    cipher = Fernet(Fernet.generate_key())
    s = await stack(
        db,
        setup_case=prepare,
        cipher=cipher,
        result={"suggestion": "2" if mode == "invalid" else "1"},
    )
    s.driver.credential_cipher = cipher
    # The original service authorization remains priced if the catalog disappears.
    s.driver.prices = type(PRICES)("", "CNY", {})
    s.units.ready = True
    if mode == "disabled":
        async with s.host() as svc, svc.repo.transaction():
            await disable_model(svc.repo, OWNER, s.cred["id"])
    await drive(s)
    async with s.host() as svc:
        task = await svc.repo.get_task(s.task)
        cmd = ServiceAnswer.load(task).request
        answer = await receipt(
            svc.repo, OWNER, cmd.question.target.message, cmd.operation
        )
        if mode == "disabled":
            assert not s.provider_requests
            assert answer.state == "failed" and answer.meter == "not_called"
            return
        (request,) = s.provider_requests
        assert "Clarify the request" in request["input"][0]["content"][0]["text"]
        assert "How can I read" in request["input"][1]["content"][0]["text"]
        (attempt,) = await svc.repo.list_attempts(s.task)
        assert attempt["refs"]["agent_dispatch"]["ai_role"] == "interactor"
        assert attempt["environment_id"] is None
        assert answer.evidence and answer.evidence.tokens.total == 2
        assert answer.meter == "measured"
        if mode == "invalid":
            assert answer.state == "failed" and not answer.source
        else:
            assert (
                answer.state == "answered"
                and answer.source == cmd.question.sources[0].id
            )
        assert await accept(service(svc.repo), OWNER, cmd) == answer
