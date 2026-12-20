"""Small explicit program interfaces for isolated registered-source tests."""

import base64
import hashlib
import json
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError

from app.domain.workbench.program_execution import (
    program_environment_fingerprint,
    program_input,
    program_outputs,
    validate_program_environment,
)
from app.domain.workbench.registry_sources import (
    ProgramContract,
    RegisteredSource,
    SourceDraft,
    SourceRevision,
)
from app.domain.workbench.script_contract_generated import ScriptExecution

DATE_DIFFERENCE_PROGRAM = """import json, os
from datetime import date
from pathlib import Path
arguments = json.loads((Path(os.environ["SUNMOON_INPUT_DIR"]) / "arguments.json").read_text())
days = (date.fromisoformat(arguments["end_date"]) - date.fromisoformat(arguments["start_date"])).days
Path(os.environ["SUNMOON_OUTPUT_DIR"], "result.json").write_text(json.dumps({"days": days}))
"""


def date_difference_contract():
    return ProgramContract.model_validate(
        {
            "purpose": "Calculate the calendar-day difference between two dates.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "start_date": {"type": "string", "format": "date"},
                    "end_date": {"type": "string", "format": "date"},
                },
                "required": ["start_date", "end_date"],
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"days": {"type": "integer"}},
                "required": ["days"],
                "additionalProperties": False,
            },
            "entrypoint": {"kind": "script_file", "path": "date_difference.py"},
            "environment": {"runtime": "python", "version": "3.13", "dependencies": []},
        }
    )


def test_date_difference_request_frame_pins_typed_inputs_and_entrypoint():
    source = SourceRevision(
        source_id=uuid4(),
        version=7,
        kind="script",
        name="Date difference",
        content=DATE_DIFFERENCE_PROGRAM,
        digest="sha256:" + hashlib.sha256(DATE_DIFFERENCE_PROGRAM.encode()).hexdigest(),
        program_contract=date_difference_contract(),
    )
    arguments = {"start_date": "2026-12-01", "end_date": "2026-12-20"}
    request = program_input(source, arguments)
    with pytest.raises(ValueError, match="digest"):
        program_input(source.model_copy(update={"content": "print(0)"}), arguments)
    assert request["path"] == "date_difference.py"
    assert request["environment"] == date_difference_contract().environment.model_dump()
    assert request["inputs"][0]["path"] == "arguments.json"
    assert base64.b64decode(request["inputs"][0]["data_base64"]) == (
        b'{"end_date":"2026-12-20","start_date":"2026-12-01"}'
    )
    assert request["files"][0]["path"] == "date_difference.py"
    with pytest.raises(JsonSchemaValidationError):
        program_input(
            source,
            {"start_date": "2026-13-40", "end_date": "2026-12-20"},
        )


def test_program_receipt_must_match_the_pinned_runtime_fingerprint():
    source = RegisteredSource(
        source_id=uuid4(),
        version=1,
        kind="script",
        name="Date difference",
        digest="sha256:" + "c" * 64,
        program_contract=date_difference_contract(),
    )
    assert source.program_contract is not None
    environment = source.program_contract.environment
    receipt = {
        "environment": {
            "runtime": "python",
            "version": "3.13.14",
            "dependencies": [],
            "fingerprint": program_environment_fingerprint(environment),
        }
    }
    validate_program_environment(receipt, source)
    receipt["environment"]["fingerprint"] = "f" * 64
    with pytest.raises(ValueError, match="pinned program environment"):
        validate_program_environment(receipt, source)


def test_date_difference_program_reports_only_the_runtime_it_actually_gets():
    import importlib.util

    provider = (
        Path(__file__).parents[4]
        / "sunmoonun/infrastructure/build/component-images/sandbox-platform/image/skill_execute.py"
    )
    spec = importlib.util.spec_from_file_location("skill_execute", provider)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = SourceRevision(
        source_id=uuid4(),
        version=1,
        kind="script",
        name="Date difference",
        content=DATE_DIFFERENCE_PROGRAM,
        digest="sha256:" + hashlib.sha256(DATE_DIFFERENCE_PROGRAM.encode()).hexdigest(),
        program_contract=date_difference_contract(),
    )
    request = ScriptExecution.model_validate(
        program_input(
            source,
            {"start_date": "2026-12-01", "end_date": "2026-12-20"},
        )
    )
    if __import__("sys").version_info[:2] != (3, 13):
        with tempfile.TemporaryDirectory() as directory:
            with pytest.raises(ValueError, match="declared program environment"):
                module.execute(
                    request.model_dump(mode="json"), Path(directory) / "package"
                )
        return
    with tempfile.TemporaryDirectory() as directory:
        result = module.execute(
            request.model_dump(mode="json"), Path(directory) / "package"
        )
    environment = result["environment"]
    assert environment["runtime"] == "python"
    assert environment["version"].startswith("3.13.")
    assert environment["dependencies"] == []
    assert len(environment["fingerprint"]) == 64
    assert program_outputs(result, source) == {"days": 19}
    assert json.loads(base64.b64decode(result["artifacts"][0]["data_base64"])) == {
        "days": 19
    }


def program_contract(inputs=None, outputs=None, *, entry="run.py"):
    return ProgramContract.model_validate(
        {
            "purpose": "Run the isolated test program with its typed business inputs.",
            "input_schema": {
                "type": "object",
                "properties": inputs or {},
                "required": [],
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": outputs or {},
                "required": [],
                "additionalProperties": False,
            },
            "entrypoint": {"kind": "script_file", "path": entry},
            "environment": {"runtime": "python", "version": "3.13", "dependencies": []},
        }
    )


@pytest.mark.parametrize("field", ["input_schema", "output_schema"])
@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "string", "format": "not-a-checked-format"},
        {"description": "\x00"},
        {"description": "x" * 65536},
        {"$id": "https://example.test/other"},
        {"enum": list(range(5001))},
    ],
)
def test_program_rejects_unverifiable_interface_before_registration(field, invalid):
    contract = program_contract().model_dump()
    contract[field]["properties"] = {"value": invalid}
    with pytest.raises(ValidationError):
        SourceDraft.model_validate(
            dict(kind="script", name="demo", content="pass", program_contract=contract)
        )


def test_program_contract_rejects_external_schema_references():
    contract = program_contract().model_dump()
    contract["input_schema"] = {
        "type": "object",
        "properties": {"value": {"$ref": "https://example.test/schema.json"}},
        "additionalProperties": False,
    }
    with pytest.raises(ValidationError):
        SourceDraft(
            kind="script",
            name="Calculator",
            content="pass",
            program_contract=ProgramContract.model_validate(contract),
        )


@pytest.mark.parametrize(
    "environment",
    [
        {"runtime": "python", "version": "3.12", "dependencies": []},
        {"runtime": "python", "version": "3.13.0", "dependencies": []},
        {"runtime": "python", "version": "3.13", "dependencies": ["demo==1.0"]},
    ],
)
def test_registered_program_requires_an_environment_the_executor_provides(environment):
    contract = program_contract().model_dump()
    contract["environment"] = environment
    source = SourceRevision(
        source_id=uuid4(),
        version=1,
        kind="script",
        name="Calculator",
        content=DATE_DIFFERENCE_PROGRAM,
        digest="sha256:" + hashlib.sha256(DATE_DIFFERENCE_PROGRAM.encode()).hexdigest(),
        program_contract=ProgramContract.model_validate(contract),
    )
    with pytest.raises(ValueError, match="cannot provide this program environment"):
        program_input(source, {})


@pytest.mark.parametrize(
    ("entry", "dependencies"),
    [
        ("run.py", ["example-package"]),
        ("run.py", ["demo-==1"]),
        ("run.py", ["Demo-Pkg==1.0", "demo_pkg==2.0"]),
        ("run.py", ["Demo..Pkg==1.0", "demo-pkg==1.0"]),
        ("run.sh", []),
        ("run.js", []),
        (".py", []),
    ],
)
def test_program_contract_requires_python_and_unique_pinned_packages(
    entry, dependencies
):
    contract = program_contract().model_dump()
    contract["entrypoint"]["path"] = entry
    contract["environment"]["dependencies"] = dependencies
    with pytest.raises(ValidationError):
        SourceDraft(
            kind="script",
            name="Calculator",
            content="pass",
            program_contract=ProgramContract.model_validate(contract),
        )


def test_program_patch_version_must_be_unambiguous():
    contract = program_contract().model_dump()
    contract["environment"]["version"] = "3.13.00"
    with pytest.raises(ValidationError):
        ProgramContract.model_validate(contract)
