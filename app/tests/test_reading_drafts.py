"""The original signed-in reader can prepare once, without making a turn."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import jsonschema
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from test_workbench_ledger_db import OWNER, seed
from test_workbench_ledger_db import db as db
from turn_model_fixture import default_choice

from app.application.errors.exceptions import ServiceUnavailableError
from app.application.workbench.reading_drafts import (
    ReadingDraft,
    ReadingReference,
    prepare,
)
from app.application.workbench.session_service import SessionService
from app.domain.workbench.errors import (
    ConversationChangeRefused,
    IdempotencyConflict,
    NotFound,
    StaleStateVersion,
)
from app.domain.workbench.turn_budget import TurnScene
from app.infrastructure.external.knowbase_data_v2 import KnowbaseDataV2
from app.infrastructure.workbench.repository import WorkbenchRepository

ROOT = Path(__file__).resolve().parents[3]


def sample(purpose: TurnScene = "chat"):
    return ReadingReference(
        reference=uuid4(),
        material_id=uuid4(),
        purpose=purpose,
        version_no=2,
        sha256="e" * 64,
        rendition=None,
        kind="lines",
        sheet=0,
        number=4,
        start=1,
        end=2,
        expires_at=datetime.now(UTC) + timedelta(minutes=6),
    )


@pytest.mark.parametrize("layer", [None, "raw", "standard"])
async def test_private_reading_contract(layer):
    source = sample()
    if layer:
        pin = dict(
            kind="table", rendition_no=2, sha256="c" * 64, layer=layer, row_id=uuid4()
        )
        candidate = source.model_dump() | dict(
            rendition=pin, kind="facts", sheet=None, start=None, end=None
        )
        source = ReadingReference.model_validate(candidate)
        for invalid in (
            dict(sheet=0),
            dict(start=0, end=1),
            dict(rendition=None),
            dict(kind="table"),
            dict(rendition=pin | {"row_id": None}),
        ):
            with pytest.raises(ValidationError):
                ReadingReference.model_validate(candidate | invalid)
    payload = source.model_dump(mode="json")
    root = ROOT
    lock = json.loads((root / "contracts/knowbase-user-data-lock.json").read_text())
    schema = (root.parent / lock["provider"] / lock["schema"]).read_bytes()
    assert hashlib.sha256(schema).hexdigest() == lock["sha256"]
    jsonschema.validate(
        payload,
        {"$defs": json.loads(schema)["$defs"], "$ref": "#/$defs/ReadingReference"},
    )

    def reply(request):
        assert request.method == "GET"
        assert (
            request.url.path
            == "/api/internal/v2/user-data/reading-references/" + str(source.reference)
        )
        assert request.headers["authorization"] == "Bearer exchanged"
        return httpx.Response(200, json=payload)

    client = KnowbaseDataV2(
        {"KNOWBASE_INTERNAL_URL": "https://kb.test"},
        transport=httpx.MockTransport(reply),
    )
    assert await client.reading_reference("exchanged", source.reference) == source
    payload["reference"] = str(uuid4())
    with pytest.raises(ServiceUnavailableError):
        await client.reading_reference("exchanged", source.reference)
    with pytest.raises(ValidationError):
        ReadingReference.model_validate(payload | {"end": None if not layer else 1})


async def test_one_owner_one_preparation_and_no_dispatch(db):
    _, _, sid = await seed(db)
    source = sample("work")
    async with db() as s:
        repo = WorkbenchRepository(s, browser_view=True)
        async with repo.transaction():
            rev = (await repo.get_session(sid))["state_version"]
        choice = await default_choice(SessionService(repo), OWNER, sid)
        draft = ReadingDraft(
            session_id=sid,
            expected_revision=rev,
            model_choice=choice,
            question="核对选区",
        )
        assert not (await prepare(repo, OWNER, source)).prepared
        with pytest.raises(NotFound):
            await prepare(repo, str(uuid4()), source, draft)
        with pytest.raises(StaleStateVersion):
            await prepare(
                repo,
                OWNER,
                source,
                draft.model_copy(update={"expected_revision": rev + 1}),
            )
        with pytest.raises(ConversationChangeRefused):
            await prepare(repo, OWNER, sample(), draft)
        changed = choice.model_copy(update={"basis": "e" * 64})
        with pytest.raises(StaleStateVersion):
            await prepare(
                repo, OWNER, source, draft.model_copy(update={"model_choice": changed})
            )

    async def submit():
        async with db() as s:
            return await prepare(WorkbenchRepository(s), OWNER, source, draft)

    a, b = await asyncio.gather(submit(), submit())
    assert a == b and a.prepared == draft
    async with db() as s:
        repo = WorkbenchRepository(s)
        assert await prepare(repo, OWNER, source) == a
        assert not (await prepare(repo, str(uuid4()), source)).prepared
        with pytest.raises(IdempotencyConflict):
            await prepare(
                repo, OWNER, source, draft.model_copy(update={"question": "改写"})
            )
        with pytest.raises(StaleStateVersion):
            await prepare(repo, OWNER, source.model_copy(update={"number": 6}))
        with pytest.raises(NotFound):
            await prepare(
                repo, OWNER, source.model_copy(update={"expires_at": datetime.now(UTC)})
            )
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_reading_drafts")) == 1
        )
        assert await s.scalar(text("SELECT count(*) FROM workbench_commands")) == 0


async def test_new_chat_does_not_create_a_session(db):
    await seed(db)
    async with db() as s:
        repo = WorkbenchRepository(s)
        choice = await default_choice(SessionService(repo), OWNER, None, kind="chat")
        draft = ReadingDraft(question="查所选片段", model_choice=choice)
        assert (await prepare(repo, OWNER, sample(), draft)).prepared == draft
        assert await s.scalar(text("SELECT count(*) FROM workbench_sessions")) == 1
