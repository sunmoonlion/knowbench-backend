"""Lock private order exports while an executor supplies only the cut-off date."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
from examples.fulfillment.prepare import arguments
from jsonschema import Draft202012Validator
from test_formal_method_admission_db import validation_request
from test_fulfillment_example import document, run
from test_program_contracts import date_difference_contract

from app.domain.workbench.formal_execution import (
    FORMAL_RUNTIME,
    FormalTaskSnapshot,
    direct_procedure,
    probe_procedure,
)
from app.domain.workbench.formal_method_admission_generated import FormalMethodDraft
from app.domain.workbench.program_extraction import (
    extraction_prompt,
    extraction_schema,
    program_arguments,
    program_trace,
    retained_arguments,
)

TEXT = "签收日期：2026-12-02\n核对截止日：2026年12月20日\n生成日期：2026-12-21"
EVENT = {"as_of": {"line": 2, "value": "2026-12-20"}}


def snapshot(text=TEXT, *, fields=None, values=None, anchors=None):
    request = validation_request(
        dict(
            kind="registered_script",
            source=str(uuid4()),
            version="7",
            digest="sha256:" + "a" * 64,
            entry="main.py",
            asset_id=None,
            asset_revision=None,
            license_basis="author",
        )
    )
    draft = request.draft.model_dump(mode="json", by_alias=True)
    p = draft["definition"]["procedure"]
    slots = fields or document("input.schema")["properties"]
    p.update(
        inputs={k: dict(p["inputs"]["to"], schema=v) for k, v in slots.items()},
        instructions="按回执逐项提取",
        ai_role="executor",
        max_model_turns=1,
        program_extraction={"anchors": anchors or {"as_of": "核对截止日"}},
    )
    frozen = FormalMethodDraft.model_validate(draft)
    return FormalTaskSnapshot.model_validate(
        dict(
            runtime_contract=FORMAL_RUNTIME,
            run_id=request.run_id,
            case_id="orders",
            repetition=1,
            request_digest="sha256:" + "b" * 64,
            method_id=request.method_id,
            draft=draft,
            definition_digest=frozen.definition.digest(),
            arguments={k: v for k, v in arguments().items() if k != "as_of"}
            if values is None
            else values,
            program_excerpt={"reference": "original", "text": text},
            model_probe={"max_turns": 1, "max_method_calls": 1},
        )
    )


def test_four_private_exports_and_pinned_batch_stay_outside_the_model():
    bound = snapshot()
    assert bound.caller == "host" and bound.driver == "model"
    with pytest.raises(ValueError):
        direct_procedure(bound.draft)
    schema = extraction_schema(probe_procedure(bound))
    prompt = extraction_prompt(bound, "pinned")
    assert "DEMO-12" not in prompt and "tables" not in json.dumps(schema)
    assert set(schema["properties"]) == {"as_of"}
    validator = Draft202012Validator(schema)
    validator.validate(EVENT)
    assert not validator.is_valid({**EVENT, "batch": "other"})
    supplied = program_arguments(bound, EVENT)
    assert supplied == arguments()
    assert run(supplied) == run(arguments()) == document("expected")
    trace = program_trace(bound, {"arguments": supplied, "extraction_event": EVENT})
    assert trace.locked == ("batch", "source_mode", "stock_format", "tables")
    assert "each-v1" not in prompt
    assert trace.lines == {"as_of": 2}
    assert retained_arguments(bound, trace) == arguments()
    assert "DEMO-12" not in trace.model_dump_json()
    with pytest.raises(ValueError):
        retained_arguments(bound, trace.model_copy(update={"lines": {"as_of": 1}}))
    altered = deepcopy(supplied)
    altered["tables"]["orders"] += "x"
    with pytest.raises(ValueError):
        program_trace(bound, {"arguments": altered, "extraction_event": EVENT})


@pytest.mark.parametrize(
    "event",
    [
        {},
        {**EVENT, "batch": "other"},
        {**EVENT, "stock_format": "packs-v2"},
        {**EVENT, "source_mode": "originals"},
        {**EVENT, "tables": {}},
        {**EVENT, "entry": "other.py"},
        {"as_of": {"line": 2, "value": "2026-12-02"}},
        {"as_of": {"line": True, "value": "2026-12-20"}},
        {"as_of": {"line": 1, "value": "2026-12-20"}},
        {"as_of": {"line": 2, "value": "2026-12-20", "version": "8"}},
    ],
)
def test_invalid_model_event_cannot_supply_arguments(event):
    with pytest.raises(ValueError):
        program_arguments(snapshot(), event)


@pytest.mark.parametrize(
    "text",
    [
        TEXT + "\n核对截止日=2026-12-21",
        "回执\n核对截止日：上周",
        "回执\n核对截止日：2026-02-30",
        "回执\n生成日期：2026-12-20",
        "回执\n核对截止日：2026-12-20 或 2026-12-21",
    ],
)
def test_ambiguous_wrong_label_or_invalid_dates_require_clarification(text):
    with pytest.raises(ValueError):
        program_arguments(snapshot(text), EVENT)


def test_cannot_preload_expected_value_or_extract_a_structured_table():
    with pytest.raises(ValueError):
        snapshot(values=arguments())
    with pytest.raises(ValueError):
        snapshot(anchors={"tables": "明细"})


def test_date_difference_regression_preserves_start_date():
    bound = snapshot(
        "截止：2026年12月4日",
        fields=date_difference_contract().input_schema["properties"],
        values={"start_date": "2026-12-01"},
        anchors={"end_date": "截止"},
    )
    actual = program_arguments(bound, {"end_date": {"value": "2026-12-04", "line": 1}})
    assert actual == {"start_date": "2026-12-01", "end_date": "2026-12-04"}


def test_require_explicit_number_unit_and_boolean():
    bound = snapshot(
        "重量：2.5 kg\n收齐：true",
        fields={
            "weight": {"type": "number", "x-unit": "kg"},
            "complete": {"type": "boolean"},
        },
        values={},
        anchors={"weight": "重量", "complete": "收齐"},
    )
    event = {
        "weight": {"line": 1, "value": 2.5},
        "complete": {"line": 2, "value": True},
    }
    assert program_arguments(bound, event) == {"weight": 2.5, "complete": True}
    with pytest.raises(ValueError):
        program_arguments(bound, {**event, "complete": {"line": 2, "value": 1}})
    with pytest.raises(ValueError):
        program_arguments(bound, {**event, "weight": {"line": 1, "value": 2500}})


@pytest.mark.parametrize(
    "units",
    [{"unit": "kg"}, {"unit": "lb", "x-unit": "kg"}, {"x-unit": ""}],
)
def test_no_unit_inference_or_conflicting_units(units):
    bound = snapshot(
        "重量：2.5" if len(units) == 1 else "重量：2.5 kg",
        fields={"weight": {"type": "number", **units}},
        values={},
        anchors={"weight": "重量"},
    )
    with pytest.raises(ValueError):
        program_arguments(bound, {"weight": {"line": 1, "value": 2.5}})
