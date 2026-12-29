# Generated from sandbox-platform/provisioner/script_contract.py; do not edit.
"""Provider-owned v2 contract for isolated, credential-free package execution."""

from __future__ import annotations

import base64
import hashlib
import json
import keyword
import re
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

# An incompatible adapter or receipt revision must use a new route and Job binding.
SCRIPT_REVISION = "kube-script-2"
SCRIPT_API = "/v2/" + SCRIPT_REVISION


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def package_path(value: str) -> str:
    if (
        not value
        or len(value) > 500
        or "\\" in value
        or ":" in value
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or any(p in ("", ".", "..") for p in value.split("/"))
    ):
        raise ValueError("Expected a package-relative file path")
    return value


class ScriptFile(Strict):
    path: str
    data_base64: str = Field(max_length=699052, repr=False)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def valid_file(self):
        package_path(self.path)
        raw = base64.b64decode(self.data_base64, validate=True)
        if len(raw) > 512 * 1024 or hashlib.sha256(raw).hexdigest() != self.sha256:
            raise ValueError("Invalid file size or digest")
        return self


InputName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")]
MAX_INPUT_BYTES = 2 * 1024 * 1024
MAX_FRAME_BYTES = 10 * 1024 * 1024


class MaterialInput(Strict):
    kind: Literal["material"]
    name: InputName
    material_id: UUID
    version_no: int = Field(ge=1, strict=True)
    reading: str = Field(min_length=1, max_length=100)


class StepInput(Strict):
    kind: Literal["step_output"]
    name: InputName
    task_id: UUID
    artifact: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=1, strict=True)
    field: str = Field(min_length=1, max_length=128)


class ScriptCommand(Strict):
    path: str = Field(min_length=1, max_length=500)
    args: list[str] = Field(default_factory=list, max_length=64)
    stdin: str = Field(default="", max_length=32000, repr=False)

    @model_validator(mode="after")
    def valid_arguments(self):
        package_path(self.path)
        if PurePosixPath(self.path).suffix not in (".py", ".sh", ".js", ".mjs", ".cjs"):
            raise ValueError("Supported scripts: Python, Shell and Node.js")
        if any("\x00" in a or len(a) > 2000 for a in self.args):
            raise ValueError("Invalid script argument")
        return self


class ScriptArguments(ScriptCommand):
    inputs: list[MaterialInput | StepInput] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def unique_inputs(self):
        if len({ref.name for ref in self.inputs}) != len(self.inputs):
            raise ValueError("Duplicate script input name")
        return self


class InputFile(ScriptFile):
    path: InputName


PinnedDependency = Annotated[
    str,
    Field(
        pattern=(
            r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,78}[A-Za-z0-9])?=="
            r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,79}$"
        )
    ),
]
PinnedDependencies = Annotated[list[PinnedDependency], Field(max_length=64)]


def pinned_dependencies(values: PinnedDependencies) -> list[str]:
    """One canonical name per package. Keep versions and local version suffixes exact."""
    pins: dict[str, str] = {}
    for item in values:
        name, version = item.split("==")
        key = re.sub(r"[-_.]+", "-", name).lower()
        if key in pins:
            raise ValueError("Dependencies must be unique and pinned with ==")
        pins[key] = version
    return sorted(f"{key}=={value}" for key, value in pins.items())


def _fingerprint(descriptor: Strict) -> str:
    return hashlib.sha256(
        json.dumps(
            descriptor.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


ImageDigest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
_MINOR = r"3\.(?:1[0-9]|[0-9])"
_PATCH = r"\.(?:0|[1-9][0-9]*)"
RequestedPython = Annotated[str, Field(pattern=rf"^{_MINOR}(?:{_PATCH})?$")]
ExactPython = Annotated[str, Field(pattern=rf"^{_MINOR}{_PATCH}$")]


class ProgramImage(Strict):
    """Pinned build in the sandbox repository. The caller cannot supply a registry or tag."""

    runtime: Literal["python"]
    version: ExactPython
    dependencies: PinnedDependencies
    image_digest: ImageDigest

    @model_validator(mode="after")
    def canonical(self):
        if self.dependencies != pinned_dependencies(self.dependencies):
            raise ValueError("The image must declare the canonical dependency set")
        return self

    def fingerprint(self) -> str:
        return _fingerprint(self)


class ScriptEnvironment(Strict):
    """A runtime request must name the interpreter image baked into this executor."""

    runtime: Literal["python"]
    version: Literal["3.13"]
    dependencies: list[str] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def supported_runtime(self):
        if self.dependencies:
            raise ValueError(
                "The isolated executor has no approved Python dependencies"
            )
        return self

    def fingerprint(self) -> str:
        return _fingerprint(self)


def program_baseline() -> ScriptEnvironment:
    """The base specification accepted by this generation of isolated workers."""
    return ScriptEnvironment(runtime="python", version="3.13")


class ResolvedScriptEnvironment(Strict):
    runtime: Literal["python"]
    version: ExactPython
    dependencies: PinnedDependencies
    image_digest: ImageDigest | None = None
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def consistent_resolution(self):
        if self.image_digest:
            requested = ProgramImage.model_validate(
                self.model_dump(exclude={"fingerprint"})
            )
        else:
            # The platform baseline pins the minor version and has no add-ons.
            requested = ScriptEnvironment.model_validate(
                {
                    "runtime": self.runtime,
                    "version": self.version.rsplit(".", 1)[0],
                    "dependencies": self.dependencies,
                }
            )
        if requested.fingerprint() != self.fingerprint:
            raise ValueError("Resolved environment does not match its fingerprint")
        return self


class ReceivedInput(Strict):
    """Contents verified in the input directory before invoking user code."""

    name: InputName
    bytes: int = Field(ge=0, le=512 * 1024, strict=True)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @classmethod
    def expected(cls, file: InputFile):
        return cls(
            name=file.path,
            bytes=len(base64.b64decode(file.data_base64, validate=True)),
            sha256=file.sha256,
        )


def inputs_fingerprint(files: list[ReceivedInput]) -> str:
    if (
        len(files) > 8
        or len({item.name for item in files}) != len(files)
        or sum(item.bytes for item in files) > MAX_INPUT_BYTES
    ):
        raise ValueError("Invalid execution input manifest")
    ordered = [item.model_dump() for item in sorted(files, key=lambda item: item.name)]
    return hashlib.sha256(
        json.dumps(ordered, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class ScriptFrame(Strict):
    inputs_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(ge=1, le=MAX_FRAME_BYTES, strict=True)
    environment_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class PythonEntry(Strict):
    path: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def python_path(self):
        if PurePosixPath(package_path(self.path)).suffix != ".py":
            raise ValueError("A Python program requires a .py entrypoint")
        return self


class ScriptEntrypoint(PythonEntry):
    kind: Literal["script_file"]


Option = Annotated[str, Field(pattern=r"^--[a-zA-Z][a-zA-Z0-9_-]{0,78}$")]
Parameter = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,99}$")]
FieldName = Annotated[str, Field(min_length=1, max_length=128)]


class MappedEntry(PythonEntry):
    def fingerprint(self) -> str:
        return _fingerprint(self)


class CliEntrypoint(MappedEntry):
    kind: Literal["cli"]
    input_mode: Literal["options", "file", "stdin"]
    bindings: dict[FieldName, Option] = Field(max_length=64)
    file_option: Option | None
    result: Literal["result_file", "json_stdout"]

    @model_validator(mode="after")
    def consistent_options(self):
        if (
            (self.input_mode == "file") != bool(self.file_option)
            or (self.input_mode != "options" and self.bindings)
            or len(set(self.bindings.values())) != len(self.bindings)
        ):
            raise ValueError("Select one input mode and use unique named options")
        return self


class FunctionEntrypoint(MappedEntry):
    kind: Literal["function"]
    name: Parameter
    bindings: dict[FieldName, Parameter] = Field(max_length=100)
    result_field: FieldName | None

    @model_validator(mode="after")
    def valid_parameters(self):
        if len(set(self.bindings.values())) != len(self.bindings) or any(
            keyword.iskeyword(name) for name in [self.name, *self.bindings.values()]
        ):
            raise ValueError("Expected a public function and unique keyword arguments")
        return self


ProgramEntrypoint = Annotated[
    ScriptEntrypoint | CliEntrypoint | FunctionEntrypoint, Field(discriminator="kind")
]


class ScriptExecution(ScriptCommand):
    invocation: (
        Annotated[CliEntrypoint | FunctionEntrypoint, Field(discriminator="kind")]
        | None
    ) = None
    environment: ScriptEnvironment | ProgramImage | None = None
    inputs: list[InputFile] = Field(default_factory=list, max_length=8)
    files: list[ScriptFile] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def complete_package(self):
        if (
            len({f.path for f in self.inputs}) != len(self.inputs)
            or sum(len(base64.b64decode(f.data_base64)) for f in self.inputs)
            > MAX_INPUT_BYTES
        ):
            raise ValueError("Duplicate input name or business inputs exceed 2 MiB")
        paths = {f.path for f in self.files}
        if self.invocation and (
            self.environment is None
            or self.invocation.path != self.path
            or paths != {self.path}
            or not any(f.path == "arguments.json" for f in self.inputs)
            or self.args
            or self.stdin
        ):
            raise ValueError(
                "A mapped entry requires one program and controlled inputs"
            )
        if (
            len(paths) != len(self.files)
            or self.path not in paths
            or ("SKILL.md" not in paths and paths != {self.path})
        ):
            raise ValueError("Duplicate paths or incomplete Skill package")
        if self.environment is not None and PurePosixPath(self.path).suffix != ".py":
            raise ValueError(
                "A declared Python environment requires a Python entrypoint"
            )
        if (
            sum(len(base64.b64decode(f.data_base64)) for f in self.files)
            > 4 * 1024 * 1024
        ):
            raise ValueError("Package exceeds 4 MiB")
        for path in paths:
            if any(str(parent) in paths for parent in PurePosixPath(path).parents):
                raise ValueError("A package file cannot also be a directory")
        return self


def execution_frame(body: ScriptExecution) -> tuple[ScriptFrame, bytes]:
    # Only a mapped worker can derive the path. An older image must fail
    # before Popen instead of running a function module as a script.
    omit = {"path", "args", "stdin"} if body.invocation else {"invocation"}
    raw = body.model_dump_json(exclude=omit).encode()
    return ScriptFrame(
        inputs_fingerprint=inputs_fingerprint(
            [ReceivedInput.expected(file) for file in body.inputs]
        ),
        sha256=hashlib.sha256(raw).hexdigest(),
        size=len(raw),
        environment_fingerprint=body.environment.fingerprint()
        if body.environment
        else None,
    ), raw


class ScriptArtifact(ScriptFile):
    pass


StreamState = Literal["complete", "truncated", "invalid_encoding"]


class ScriptCapture(Strict):
    stdout: StreamState
    stderr: StreamState


class ScriptEvidence(Strict):
    invocation_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    exit_code: int | None
    stdout: str = Field(max_length=65536)
    stderr: str = Field(max_length=65536)
    timed_out: bool
    artifacts: list[ScriptArtifact] = Field(default_factory=list, max_length=32)
    artifact_error: str | None = None
    environment: ResolvedScriptEnvironment | None = None


class CapturedOutput(ScriptEvidence):
    capture: ScriptCapture
    function_error: Literal["entry", "return"] | None = None

    @model_validator(mode="after")
    def check_function(self):
        if self.function_error and (self.artifacts or not self.invocation_fingerprint):
            raise ValueError("A failed function cannot deliver artifacts")
        return self


class ScriptResult(CapturedOutput):
    received_inputs: list[ReceivedInput] = Field(max_length=8)

    @model_validator(mode="after")
    def check_inputs(self):
        inputs_fingerprint(self.received_inputs)
        return self


class ScriptStatus(Strict):
    state: Literal["running", "finished", "failed", "absent"]
    result: ScriptResult | None = None
    error: str | None = None

    @model_validator(mode="after")
    def has_result(self):
        if (self.state == "finished") != (self.result is not None):
            raise ValueError("Only a finished execution must carry its result")
        return self


class ScriptContainerMeter(Strict):
    """Kubelet timestamps for one container. Missing timestamps are unknown usage."""

    run_id: UUID
    job_uid: UUID
    pod_uid: UUID
    container_id: str = Field(min_length=1, max_length=512)
    started_at: datetime
    finished_at: datetime | None = None

    @model_validator(mode="after")
    def valid_interval(self):
        if self.started_at.tzinfo is None or (
            self.finished_at is not None
            and (self.finished_at.tzinfo is None or self.finished_at < self.started_at)
        ):
            raise ValueError("Invalid metered container interval")
        return self


class ScriptNotStarted(Strict):
    """Terminal Pod evidence for an execution that never acquired a container."""

    run_id: UUID
    job_uid: UUID
    pod_uid: UUID
    reason: Literal[
        "unscheduled", "ErrImagePull", "ImagePullBackOff", "CreateContainerConfigError"
    ]


class ScriptStopped(Strict):
    stopped: Literal[True]
