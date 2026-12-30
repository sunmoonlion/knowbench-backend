"""Offline preview and checking a filing are separate from submission."""

import io
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp_review_fixture import dossier
from test_mcp_reviews_db import READ, SPEC
from test_workbench_ledger_db import db as db

from app.infrastructure.workbench import mcp_rules
from scripts import file_mcp_reviews as command


@pytest.fixture
def filing(monkeypatch):
    batch = dossier(SPEC, [READ])
    monkeypatch.setattr(
        command,
        "get_settings",
        lambda: SimpleNamespace(env=SPEC.environment, workbench_mcp_services=[SPEC]),
    )

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["file_mcp_reviews", *args])
        monkeypatch.setattr(
            sys,
            "stdin",
            SimpleNamespace(buffer=io.BytesIO(batch.model_dump_json().encode())),
        )
        command.main()

    return run


@pytest.mark.parametrize("error", [ValueError, TimeoutError, RuntimeError])
def test_lost_filing_only_checks_the_same_evidence(filing, monkeypatch, capsys, error):
    record = AsyncMock(side_effect=[error("private-content"), True])
    monkeypatch.setattr(command, "record", record)
    filing()
    record.assert_not_called()
    stamp = capsys.readouterr().out.split()[1]
    with pytest.raises(SystemExit):
        filing("--file", stamp)
    message = capsys.readouterr().err
    assert "Result unknown" in message and "--check" in message
    assert stamp in message and error.__name__ in message
    assert "private-content" not in message
    filing("--check")
    assert capsys.readouterr().out.strip() == "current " + stamp
    first, second = record.await_args_list
    assert first.args[:2] == second.args[:2]
    assert first.args[2] is False and second.args[2] is True


def test_different_review_digest_never_submits(filing, monkeypatch, capsys):
    record = AsyncMock()
    monkeypatch.setattr(command, "record", record)
    with pytest.raises(SystemExit):
        filing("--file", "wrong")
    assert "digest changed" in capsys.readouterr().err
    record.assert_not_called()


def test_expiry_is_an_explicit_refusal(filing, monkeypatch, capsys):
    filing()
    stamp = capsys.readouterr().out.split()[1]
    monkeypatch.setattr(
        command, "record", AsyncMock(side_effect=command.EvidenceExpired())
    )
    with pytest.raises(SystemExit):
        filing("--file", stamp)
    assert "expired before submission" in capsys.readouterr().err


async def test_check_does_not_file_or_refresh_any_evidence(db, monkeypatch):
    from sqlalchemy import text

    batch = dossier(SPEC, [READ])
    pool = SimpleNamespace(init=AsyncMock(), shutdown=AsyncMock(), session_factory=db)
    monkeypatch.setattr(command, "get_postgres", lambda: pool)

    async def verify(session, spec, batch, *, check):
        assert await session.scalar(text("SHOW transaction_read_only")) == (
            "on" if check else "off"
        )
        return await mcp_rules.file_rules(session, spec, batch, check=check)

    monkeypatch.setattr(command, "file_rules", verify)
    assert not await command.record(SPEC, batch, True)
    assert await command.record(SPEC, batch, False)
    async with db.begin() as session:
        original = await mcp_rules.rules(session, [SPEC])
    assert original
    assert await command.record(SPEC, batch, True)
    async with db.begin() as session:
        assert await mcp_rules.rules(session, [SPEC]) == original
