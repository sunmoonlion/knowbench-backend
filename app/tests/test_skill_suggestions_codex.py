"""A real isolated Codex turn reads the approved excerpt and returns a measured result."""

import os
from typing import Any
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from skill_import_fixture import BASE
from test_instruction_runner_codex import isolated_round
from test_instruction_runner_db import stack
from test_program_assistance_db import browser
from test_skill_suggestions_db import LINE, PROPOSAL, RECEIPTS, setup
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client


@pytest.mark.skipif(
    os.getenv("RUN_CODEX_INSTRUCTION_PROBE") != "1",
    reason="requires the pinned isolated Codex image",
)
async def test_codex_skill_suggestions(db, make_client, monkeypatch, tmp_path):
    preview = str(uuid4())
    case: dict[str, Any] = dict(preview=preview, url=f"{BASE}/{preview}/suggestions")
    cipher = Fernet(Fernet.generate_key())
    s = await stack(db, setup_case=setup, cipher=cipher, case=case)
    s.driver.credential_cipher = cipher
    await isolated_round(
        db,
        make_client.app,
        monkeypatch,
        tmp_path,
        s,
        None,
        False,
        1,
        provider_output={"suggestions": [PROPOSAL]},
    )
    async with browser(db) as client:
        response = await client.get(
            RECEIPTS, params={"operation": case["approval"]["operation_id"]}
        )
        receipt = response.json()
        assert receipt["state"] == "ready" and receipt["meter"] == "measured"
        assert receipt["suggestions"] == [dict(**PROPOSAL, quote=LINE)]
        assert receipt["tokens"]["total"] > 0
        assert (await client.get(f"{BASE}/{preview}")).status_code == 200
