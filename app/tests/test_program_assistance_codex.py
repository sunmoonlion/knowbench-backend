"""Real isolated Codex, synthetic provider, PG receipt and an explicit author decision."""

import os
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from test_direct_registry_db import DRAFTS
from test_instruction_runner_codex import isolated_round
from test_instruction_runner_db import stack
from test_program_assistance_db import EXPLANATION, browser, prepare
from test_program_contracts import DATE_DIFFERENCE_PROGRAM
from test_workbench_ledger_db import db as db
from test_workbench_routes import make_client as make_client


@pytest.mark.skipif(
    os.getenv("RUN_CODEX_INSTRUCTION_PROBE") != "1",
    reason="requires pinned local Codex and Docker",
)
@pytest.mark.parametrize("action", ["compose", "explain", "preapproved"])
async def test_codex_suggestion_recovers_by_original_charge(
    db, make_client, monkeypatch, tmp_path, action
):
    identifier = uuid4()
    cipher = Fernet(Fernet.generate_key())
    deferred = action == "preapproved"
    if deferred:
        action = "explain"
    s = await stack(
        db,
        setup_case=prepare,
        action=action,
        cipher=cipher,
        identifier=identifier,
        deferred=deferred,
    )
    s.driver.credential_cipher = cipher
    result = (
        EXPLANATION
        if action == "explain"
        else {"code": DATE_DIFFERENCE_PROGRAM, "changes": "计算日期差", "questions": ""}
    )
    await isolated_round(
        db,
        make_client.app,
        monkeypatch,
        tmp_path,
        s,
        None,
        action == "explain",
        1,
        provider_output=result,
    )
    async with browser(db) as client:
        path = f"{DRAFTS}/{identifier}"
        receipt = (await client.get(path + "/assistance")).json()
        assert receipt["meter"] == "measured" and receipt["proposal"] == result
        current = (await client.get(path)).json()
        assert current["revision"] == 1 and current["saved"] is None
        decision = await client.post(
            path + "/assistance/" + receipt["operation_id"] + "/decisions",
            json=dict(
                action="adopt",
                decision_id=str(uuid4()),
                revision=1,
                stamp=current["stamp"],
                proposal_digest=receipt["proposal_digest"],
            ),
        )
        assert decision.status_code == 200 and decision.json()["state"] == "adopted"
        adopted = (await client.get(path)).json()
        assert adopted["revision"] == 2 and adopted["saved"] is None
        if action == "explain":
            assert current["fields"]["content"] == adopted["fields"]["content"]
        else:
            assert adopted["fields"]["content"] == result["code"]
