"""A private program with four independent exports, checked against a hand-worked result."""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from examples.fulfillment.fulfillment import reconcile
from examples.fulfillment.prepare import arguments
from jsonschema import ValidationError
from script_worker_support import run_script_image

from app.domain.workbench.program_execution import program_input, program_outputs
from app.domain.workbench.program_inspection import InspectionRequest, inspect_candidate
from app.domain.workbench.registry_sources import ProgramContract, SourceDraft
from app.domain.workbench.tool_schema import schema_validator

ROOT = Path(__file__).parent / "examples" / "fulfillment"


def document(name):
    return json.loads((ROOT / f"{name}.json").read_text(encoding="utf-8"))


def program():
    content = (ROOT / "fulfillment.py").read_text(encoding="utf-8")
    report = inspect_candidate(
        InspectionRequest(
            content=content, filename="fulfillment.py", candidate_id=uuid4(), revision=1
        )
    )
    assert report.status == "parsed" and report.name == "多仓订单履约核对"
    assert (
        report.purpose
        and report.entrypoint == "fulfillment.py"
        and report.python_version == "3.13"
    )
    return SourceDraft(
        kind="script",
        name=report.name,
        content=content,
        program_contract=ProgramContract.model_validate(
            {
                "purpose": report.purpose,
                "entrypoint": {"kind": "script_file", "path": report.entrypoint},
                "environment": {
                    "runtime": "python",
                    "version": report.python_version,
                    "dependencies": [],
                },
                "input_schema": document("input.schema"),
                "output_schema": document("output.schema"),
            }
        ),
    )


def run(params):
    return reconcile(params, params["tables"])


def expectation(*, packs):
    expected = document("expected")
    if packs:
        expected["summary"]["stock"] = document("packs/stock")
    return expected


@pytest.mark.parametrize("packs", [False, True])
def test_compare_complete_report_and_allocation_with_independent_expectation(packs):
    source = program()
    sample = arguments(packs=packs)
    program_input(source, sample)
    expected = expectation(packs=packs)
    schema_validator(source.program_contract.output_schema, program=True).validate(
        expected
    )
    assert run(sample) == expected
    assert sum(row["allocation"].get("WEST", 0) for row in expected["verified"]) == 2


@pytest.mark.parametrize(
    ("table", "old", "new"),
    [
        ("orders", "DEMO-12", "DEMO-01"),
        ("inventory", "2026-12-20", "2026-12-19"),
        ("inventory", "net-after-reserve", "includes-reserved"),
        ("inventory", "each-v1,net-after-reserve,piece,", ""),
        ("inventory", "each-v1", "each-v2"),
        ("inventory", "piece", "pack-of-two"),
        ("shipments", ",10\n", ",9\n"),
        ("returns", "R02,S07", "R02,S99"),
        ("shipments", "S03,A101", "S03,A999"),
        ("orders", "EAST,8,", "EAST,0,"),
        ("returns", "R01,S02,2,2026-12-20", "R01,S02,2,2026-12-21"),
    ],
)
def test_invalid_export_blocks_the_entire_report(table, old, new):
    sample = arguments()
    assert old in sample["tables"][table]
    sample["tables"][table] = sample["tables"][table].replace(old, new)
    with pytest.raises(ValueError):
        run(sample)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("WEST,Q,2,1", "WEST,Q,2,2"),
        ("WEST,Q,2,1", "WEST,Q,500000,0"),
        ("WEST,Q,2,1", "WEST,Q,2.5,0"),
        ("pack-of-two", "pack-of-ten"),
        ("net-after-reserve", "includes-reserved"),
        ("depot,product", "product,depot"),
    ],
)
def test_unreviewed_pack_exports_fail_before_allocation(old, new):
    sample = arguments(packs=True)
    original = sample["tables"]["inventory"]
    assert old in original
    sample["tables"]["inventory"] = original.replace(old, new)
    with pytest.raises(ValueError):
        run(sample)


@pytest.mark.parametrize("packs", [False, True])
def test_cannot_detect_or_substitute_the_other_layout(packs):
    sample = arguments(packs=packs)
    sample["tables"]["inventory"] = arguments(packs=not packs)["tables"]["inventory"]
    with pytest.raises(ValueError):
        run(sample)
    del sample["stock_format"]
    with pytest.raises(ValidationError, match="stock_format"):
        program_input(program(), sample)


def test_zero_inventory_is_known_and_does_not_hide_a_missing_table():
    sample = arguments()
    sample["tables"]["inventory"] = sample["tables"]["inventory"].replace(
        "T,EAST,0", "S,EAST,0"
    )
    verified = run(sample)["verified"]
    row = next(x for x in verified if x["order"] == "A106")
    assert row["shortage"] == 1 and row["allocation"] == {}
    del sample["tables"]["returns"]
    with pytest.raises(ValueError):
        run(sample)


worker = pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_IMAGE_BASELINE"),
    reason="isolated Python 3.13 image required",
)


def multiple_entries():
    source = program()
    contract = source.program_contract
    assert contract
    path = contract.entrypoint.path
    fields = contract.input_schema["properties"]
    return SourceDraft.model_validate(
        dict(
            source.model_dump(),
            program_contract={
                **contract.model_dump(),
                "alternatives": [
                    dict(
                        kind="cli",
                        path=path,
                        input_mode="file",
                        file_option="--input",
                        bindings={},
                        result="json_stdout",
                    ),
                    dict(
                        kind="function",
                        path=path,
                        name="fulfillment",
                        bindings={field: field for field in fields},
                        result_field=None,
                    ),
                ],
            },
        )
    )


@worker
@pytest.mark.parametrize("key", ["script_file", "cli", "function:fulfillment"])
async def test_same_release_never_accepts_results_from_another_entry(key):
    source = multiple_entries()
    assert source.program_contract
    receipt = await run_script_image(
        program_input(source, arguments(packs=True), entry_key=key)
    )
    assert program_outputs(receipt, source, entry_key=key) == expectation(packs=True)
    for other in source.program_contract.entries():
        if key != other:
            with pytest.raises(ValueError, match="entrypoint"):
                program_outputs(receipt, source, entry_key=other)


@worker
async def test_full_raw_exports_in_the_isolated_worker():
    source = program()
    sample = arguments()
    receipt = await run_script_image(program_input(source, sample))
    assert receipt.get("exit_code") == 0, receipt
    assert program_outputs(receipt, source) == document("expected")


def test_disputed_shared_stock_blocks_other_reservations_and_cross_order_links():
    sample = arguments()
    tables = sample["tables"]
    tables["inventory"] = tables["inventory"].replace(",6\n", ",7\n") + "P,EAST,8\n"
    result = run(sample)
    verified, review = result["verified"], result["review"]
    assert [r["order"] for r in verified] == ["A102", "A107"]
    assert {r["order"] for r in review if r["reason"] == "同仓库存快照冲突"} == {
        "A100",
        "A101",
    }
    sample = arguments()
    tables = sample["tables"]
    tables["shipments"] = tables["shipments"].replace(
        "S06,A104,R,WEST,4", "S06,A100,P,WEST,4"
    )
    review = run(sample)["review"]
    assert {r["order"] for r in review if r["reason"] == "同号发货记录冲突"} == {
        "A104",
        "A100",
    }
    assert [r["order"] for r in review if r["reason"].startswith("同商品")] == ["A101"]


def test_duplicate_return_is_counted_once_and_split_excess_is_disputed():
    sample = arguments()
    rows = sample["tables"]
    rows["returns"] = rows["returns"].replace(",2\n", ",3\n") + "R01,S02,2,2026-12-20\n"
    result = run(sample)
    verified, duplicates = result["verified"], result["duplicates"]
    assert verified[0]["net_signed"] == 6 and "returns/3" in duplicates
    rows["returns"] = rows["returns"].replace("R01,S02,2", "R03,S02,4", 1)
    review = run(sample)["review"]
    assert review[0]["order"] == "A100" and review[0]["reason"] == "累计退货超过签收量"


@worker
async def test_wrong_period_must_not_produce_a_report():
    source = program()
    sample = arguments()
    sample["tables"]["returns"] = sample["tables"]["returns"].replace(
        "2026-12-20", "2026-12-19", 1
    )
    receipt = await run_script_image(program_input(source, sample))
    assert receipt["exit_code"] != 0
    with pytest.raises(ValueError):
        program_outputs(receipt, source)
