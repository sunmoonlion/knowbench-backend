"""Pinned argument and result conversion in a fresh credential-free worker."""

import hashlib
import os
from uuid import uuid4

import pytest
from script_worker_support import run_script_image
from test_program_contracts import date_difference_contract

from app.domain.workbench.program_execution import program_input, program_outputs
from app.domain.workbench.registry_sources import ProgramContract, SourceRevision
from app.domain.workbench.script_io import OutputError

DATES = {"start_date": "2026-12-01", "end_date": "2026-12-20"}
FUNCTION = dict(
    kind="function",
    name="elapsed",
    bindings={"start_date": "start", "end_date": "end"},
    result_field="days",
)
OPTIONS = dict(
    kind="cli",
    input_mode="options",
    result="json_stdout",
    bindings={"start_date": "--from-date", "end_date": "--to-date"},
    file_option=None,
)
FILE = dict(OPTIONS, input_mode="file", file_option="--source", bindings={})
STDIN = dict(OPTIONS, input_mode="stdin", bindings={})
CALC = """from datetime import date
def elapsed(start, end):
    return (date.fromisoformat(end)-date.fromisoformat(start)).days
"""
CLI = (
    CALC
    + """
import argparse, json, sys, os
parser = argparse.ArgumentParser(allow_abbrev=False)
parser.add_argument('--from-date')
parser.add_argument('--to-date')
parser.add_argument('--source')
args = parser.parse_args()
if args.from_date:
    dates = [args.from_date, args.to_date]
else:
    values = json.load(open(args.source) if args.source else sys.stdin)
    dates = [values['start_date'], values['end_date']]
result = {'days': elapsed(*dates)}
"""
)
DATE_ENTRIES = {
    "function": (FUNCTION, CALC + "if __name__ == '__main__': raise AssertionError()"),
    "options": (OPTIONS, CLI + "print(json.dumps(result))"),
    "file": (FILE, CLI + "print(json.dumps(result))"),
    "stdin": (
        dict(STDIN, result="result_file"),
        CLI
        + "json.dump(result, open(os.environ['SUNMOON_OUTPUT_DIR']+'/result.json', 'w'))",
    ),
}


def mapped_contract(entry):
    contract = date_difference_contract().model_dump()
    contract["entrypoint"] = dict(entry, path="nested/difference.py")
    return ProgramContract.model_validate(contract)


def revision(entry, content):
    return SourceRevision(
        kind="script",
        name="interval",
        source_id=uuid4(),
        version=1,
        content=content,
        digest="sha256:" + hashlib.sha256(content.encode()).hexdigest(),
        program_contract=mapped_contract(entry),
    )


@pytest.mark.parametrize(
    "invalid",
    [
        dict(FUNCTION, name="os.system"),
        dict(FUNCTION, name="import"),
        dict(FUNCTION, result_field="missing"),
        dict(FUNCTION, bindings={"start_date": "start"}),
        dict(FUNCTION, bindings=dict.fromkeys(DATES, "start")),
        dict(OPTIONS, bindings=dict.fromkeys(DATES, "--from")),
        dict(OPTIONS, bindings={"start_date": "--a", "extra": "--b"}),
        dict(OPTIONS, bindings={"start_date": "--from=x", "end_date": "--to"}),
        dict(OPTIONS, command="python job.py"),
        dict(FILE, file_option=None),
        dict(STDIN, file_option="--from"),
        dict(FILE, bindings=OPTIONS["bindings"]),
    ],
)
def test_version_requires_unambiguous_argument_mapping(invalid):
    with pytest.raises(ValueError):
        mapped_contract(invalid)


def test_mapped_arguments_must_be_explicit_even_if_schema_allows_dynamic_keys():
    item = mapped_contract(OPTIONS).model_dump()
    item["input_schema"]["patternProperties"] = {"^data": {"type": "string"}}
    with pytest.raises(ValueError, match="Map every"):
        ProgramContract.model_validate(item)


worker = pytest.mark.skipif(
    not os.environ.get("SCRIPT_TEST_IMAGE_BASELINE"),
    reason="isolated Python 3.13 image required",
)


@worker
@pytest.mark.parametrize(
    "entry,code",
    [
        (FUNCTION, CALC.replace("elapsed", "another")),
        (FUNCTION, CALC + "raise SystemExit(0)"),
        (FUNCTION, CALC.replace("return (date", "return 1/0 # (date")),
        (OPTIONS, "print('diagnostic')"),
        (OPTIONS, "print('{\"days\":19}'); raise SystemExit(2)"),
        (OPTIONS, 'print(\'{"days":19,"days":77}\')'),
        (OPTIONS, "print('{\"days\":19}' + ' ' * 66000)"),
        (
            OPTIONS,
            "print('{\"days\":19}'); open('outputs/result.json','w').write('{}')",
        ),
        (dict(OPTIONS, result="result_file"), "print('{\"days\":19}')"),
    ],
)
async def test_missing_ambiguous_or_unsuccessful_output_is_never_delivered(entry, code):
    source = revision(entry, code)
    receipt = await run_script_image(program_input(source, DATES))
    with pytest.raises(ValueError):
        program_outputs(receipt, source)


@worker
async def test_entry_fingerprint_is_checked_even_when_the_business_result_is_correct():
    source = revision(*DATE_ENTRIES["options"])
    receipt = await run_script_image(program_input(source, DATES))
    assert program_outputs(receipt, source) == {"days": 19}
    with pytest.raises(ValueError, match="entrypoint"):
        program_outputs(receipt, revision(*DATE_ENTRIES["file"]))
    receipt.pop("invocation_fingerprint")
    with pytest.raises(ValueError, match="entrypoint"):
        program_outputs(receipt, source)


@worker
@pytest.mark.parametrize(
    "entry,code,reason",
    [
        (FUNCTION, CALC.replace("elapsed", "unavailable"), "entry"),
        (FUNCTION, CALC.replace("start, end", "start, end, missing"), "entry"),
        (FUNCTION, CALC + "raise SystemExit(0)", "format"),
        (FUNCTION, "def elapsed(start,end): return object()", "format"),
        (OPTIONS, "raise SystemExit(7)", "exit"),
        (OPTIONS, "print('')", "missing"),
        (OPTIONS, "print('debug')", "format"),
        (OPTIONS, "print('{}')", "schema"),
        (OPTIONS, "print('x'*70000)", "incomplete"),
        (OPTIONS, "import os; os.write(1,b'\\xff')", "encoding"),
    ],
)
async def test_explicit_failure_from_the_actual_worker(entry, code, reason):
    source = revision(entry, code)
    result = await run_script_image(program_input(source, DATES))
    with pytest.raises(OutputError) as exc:
        program_outputs(result, source)
    assert exc.value.reason == reason


@worker
async def test_stdout_delivery_does_not_depend_on_diagnostic_size_or_guess_from_old_receipts():
    source = revision(
        OPTIONS, "import sys\nprint('x'*80000,file=sys.stderr)\nprint('{\"days\":19}')"
    )
    result = await run_script_image(program_input(source, DATES))
    assert result["capture"] == {"stdout": "complete", "stderr": "truncated"}
    assert program_outputs(result, source) == {"days": 19}
    result.pop("received_inputs")
    with pytest.raises(ValueError):
        program_outputs(result, source)
    assert program_outputs(result, source, archived=True) == {"days": 19}
    result.pop("capture")
    result["output_truncated"] = True
    with pytest.raises(OutputError, match="original stdout"):
        program_outputs(result, source, archived=True)
    result["output_truncated"] = False
    with pytest.raises(ValueError):
        program_outputs(result, source)
    assert program_outputs(result, source, archived=True) == {"days": 19}
