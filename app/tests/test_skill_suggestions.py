"""A Skill suggestion is scoped to literal lines, without account or installation authority."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.instruction_requests import instruction_guidance
from app.domain.workbench.skill_suggestions import (
    SuggestionApproval,
    SuggestionChoice,
    SuggestionRequest,
    SuggestionTurn,
)

REQUEST = dict(path="", digest="b" * 64, first_line=2, last_line=4)
TEXT = "private header\r\n对比三仓可用库存。\r\n\r\n再从签收邮件查回执。\r\nprivate attachment"
PROPOSED = dict(line=4, resource="邮件查询", purpose="核对实际签收日期")


def turn():
    approval = SuggestionApproval.model_validate(
        dict(**REQUEST, operation_id=uuid4(), basis="c" * 64)
    )
    return SuggestionTurn(
        owner=uuid4(),
        sandbox=uuid4(),
        quote={},
        request=approval,
        preview_id=uuid4(),
        lines=[2, 4],
        source="d" * 64,
    )


def test_fragment_is_exact_and_its_source_is_not_chosen_by_the_model():
    snap = turn()
    lines = snap.request.excerpt(TEXT)
    assert lines == {2: "对比三仓可用库存。", 4: "再从签收邮件查回执。"}
    job = snap.job(lines)
    assert job["input"] == {"lines": [{"line": n, "text": v} for n, v in lines.items()]}
    assert "private" not in str(job) and "private" not in str(snap.task_columns())
    assert "untrusted" in instruction_guidance(job)
    assert snap.validate_output({"suggestions": [PROPOSED]}).suggestions[0].line == 4
    assert not snap.validate_output({"suggestions": []}).suggestions


@pytest.mark.parametrize(
    "change",
    [
        {"first_line": 0},
        {"first_line": 5},
        {"last_line": 5.2},
        {"first_line": True},
        {"path": "../a"},
        {"last_line": 50},
        {"excerpt": "replacement"},
    ],
)
def test_invalid_fragment_request(change):
    with pytest.raises(ValidationError):
        SuggestionRequest.model_validate(REQUEST | change)


@pytest.mark.parametrize(
    "text", ["one line", "\n\n \n\n", "\n" + "a" * 4001 + "\n\nend"]
)
def test_out_of_bounds_or_empty_fragment(text):
    with pytest.raises(CapabilityError):
        turn().request.excerpt(text)


@pytest.mark.parametrize(
    "proposal",
    [
        [{"line": 1}],
        [{"line": 3}],
        [{"line": "4"}],
        [{"quote": "fake"}],
        [{"purpose": " "}],
        [{"resource": "\x00bad"}],
        [{"url": "https://example.test"}],
        [{"account": "personal"}],
        [{}, {}],
    ],
)
def test_reject_unreleased_lines_account_selection_and_duplicate_proposals(proposal):
    with pytest.raises(CapabilityError):
        turn().validate_output(
            {"suggestions": [PROPOSED | change for change in proposal]}
        )


def test_choice_only_references_the_original_output_and_the_selected_operation():
    row = dict(operation_id=uuid4(), proof="d" * 64, index=0, requirement=0)
    SuggestionChoice.model_validate(row)
    for change in (dict(quote="instead"), dict(index=-1), dict(requirement=True)):
        with pytest.raises(ValidationError):
            SuggestionChoice.model_validate(row | change)
