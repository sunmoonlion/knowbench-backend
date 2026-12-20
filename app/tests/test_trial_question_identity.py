"""Exercise publication and consumption of the same clarification in KnowBench."""

from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

from app.application.ports.workbench import WorkbenchStore, WorkbenchStores
from app.application.workbench import test_runs as runs
from app.domain.workbench.test_runs import Answer, CaseInput, RunCase


def clarification(question, labels):
    return {
        "id": str(uuid4()),
        "session_id": "session",
        "target_state_version": 7,
        "kind": "question",
        "created_at": "2026-11-26T04:00:00Z",
        "prompt": {
            "subject": {
                "questions": [
                    {
                        "id": question,
                        "question": "选哪个统计口径？",
                        "options": [
                            {"label": label, "description": ""} for label in labels
                        ],
                    }
                ]
            }
        },
    }


async def roundtrip(monkeypatch, interaction, index):
    (published,) = runs._questions_of(interaction, set())
    choice = Answer(
        question_id=published["question_id"],
        option_id=published["options"][index]["id"],
        answered_by="user",
    )

    async def lookup(run_id, question_id):
        if question_id == choice.question_id:
            return {"answer": {"option_id": choice.option_id}}
        return None

    repo = create_autospec(WorkbenchStore, instance=True, spec_set=True)
    repo.get_test_answer.side_effect = lookup
    repo.interaction_token.return_value = "test"
    handoff = AsyncMock()
    monkeypatch.setattr(runs, "answer_interaction", handoff)
    stores = create_autospec(WorkbenchStores, instance=True)
    handled = await runs.KnowbotTestConductor(stores)._respond_if_ready(
        repo,
        {"run_id": "run"},
        RunCase(case_id="c1", input=CaseInput(question="选口径")),
        interaction,
        runs.Account(actor_id="author", environment_id="env", project_id="project"),
    )
    handoff.assert_awaited_once()
    assert handoff.await_args is not None
    assert (
        handoff.await_args.kwargs["target_state_version"]
        == interaction["target_state_version"]
    )
    return published, handled, handoff.await_args.kwargs


async def test_published_long_question_reference_can_be_answered(monkeypatch):
    key = "revenue_reporting_scope_" * 5
    published, handled, _ = await roundtrip(
        monkeypatch, clarification(key, ["合并"]), 0
    )
    assert len(published["question_id"]) <= 128
    assert handled


async def test_two_similar_long_labels_roundtrip_separately(monkeypatch):
    prefix = "年度财务报表的披露口径" * 6
    labels = [prefix + "按合并报表", prefix + "按母公司报表"]
    interaction = clarification("scope", labels)
    for i in range(2):
        published, handled, params = await roundtrip(monkeypatch, interaction, i)
        assert [option["label"] for option in published["options"]] == labels
        assert handled
        assert params["response"]["answers"]["scope"] == labels[i]
