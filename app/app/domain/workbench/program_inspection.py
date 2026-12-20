"""Static candidate review. No module resolution, program execution or model request."""

import ast
import hashlib
import io
import re
import sys
import tokenize
import tomllib
from typing import Literal
from uuid import UUID

from pydantic import Field, TypeAdapter

from app.domain.workbench.formal_method_generated import Strict
from app.domain.workbench.program_drafts import CandidateText
from app.domain.workbench.python_interface import Interface, Port, readable
from app.domain.workbench.registry_sources import ProgramEnvironment
from app.domain.workbench.script_contract_generated import (
    PinnedDependency,
    RequestedPython,
    program_baseline,
)


class InspectionRequest(CandidateText):
    candidate_id: UUID
    revision: int = Field(strict=True, ge=0, le=2147483647)


class ProgramInspection(Strict):
    candidate_id: UUID
    revision: int
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    status: Literal["parsed", "invalid", "unsupported", "limit"]
    line: int | None = None
    name: str | None = None
    purpose: str | None = None
    description_from: Literal["docstring", "comment"] | None = None
    entrypoint: str | None = None
    python_version: str | None = None
    version_from: Literal["declaration", "platform"] | None = None
    dependencies: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    inputs: list[Port] = Field(default_factory=list)
    outputs: list[Port] = Field(default_factory=list)
    cli: list[str] = Field(default_factory=list)
    function: str | None = None
    notices: list[
        Literal[
            "network",
            "transfer",
            "environment",
            "files",
            "process",
            "dynamic",
            "mapping",
            "dependency",
            "runtime",
            "entry",
            "result",
            "unknown_type",
        ]
    ] = Field(default_factory=list)


class _Limit(Exception):
    pass


def _parse(text):
    # Bound the parser input as well as the resulting tree. A long chain
    # of binary operators can exceed the Python compiler stack before ast.walk.
    line_ops = 0
    comments = {}
    for i, t in enumerate(tokenize.generate_tokens(io.StringIO(text).readline)):
        if i > 24000:
            raise _Limit()
        if t.type == tokenize.OP:
            line_ops += 1
            if line_ops > 400:
                raise _Limit()
        if t.type == tokenize.NEWLINE:
            line_ops = 0
        if t.type == tokenize.COMMENT and not t.start[1]:
            comments[t.start[0]] = t.string[1:].strip()
    tree = ast.parse(text, mode="exec")
    stack = [(tree, 0)]
    count = 0
    while stack:
        current, depth = stack.pop()
        count += 1
        if depth > 60 or count > 16000:
            raise _Limit()
        stack.extend((n, depth + 1) for n in ast.iter_child_nodes(current))
    return tree, comments


_PRIVATE = re.compile(
    r"(?:token|password|passwd|secret|api[ _-]?key|authorization|cookie|密码|密钥|令牌)"
    r"[\s'\x22]*[:：=]|(?:https?://|bearer\s+\S+|-----BEGIN )",
    re.I,
)


def _description(tree, comments):
    doc = ast.get_docstring(tree) or ""
    lines = [s.strip() for s in doc.splitlines() if s.strip()]
    basis = "docstring"
    if not lines:
        basis = "comment"
        start = tree.body[0].lineno if tree.body else 1
        for n, line in comments.items():
            if n >= start or line.startswith("///"):
                break
            if line and not line.startswith(("!", "-*-", "coding", "type:", "noqa")):
                lines.append(line)
    title = None
    description = []
    for line in lines:
        if not readable(line, 1000) or _PRIVATE.search(line):
            continue
        match = re.fullmatch(
            r"(name|title|名称|程序名|purpose|description|用途|说明)\s*[:：]\s*(.+)",
            line,
            re.I,
        )
        if not match and basis == "comment":
            continue
        if match and match[1].lower() in {"name", "title", "名称", "程序名"}:
            if len(match[2]) <= 200:
                title = match[2]
        else:
            description.append(match[2] if match else line)
    if not title and description and len(description[0]) <= 80:
        title = description[0]
    purpose = "\n".join(description)[:1000] or None
    return title, purpose, basis if title or purpose else None


def _metadata(comments, warnings):
    blocks = [n for n, v in comments.items() if v == "/// script"]
    if not blocks:
        return {}
    lines = []
    n = blocks[0] + 1
    while n in comments and comments[n] != "///":
        lines.append(comments[n])
        n += 1
    if len(blocks) == 1 and comments.get(n) == "///" and sum(map(len, lines)) <= 16384:
        try:
            return tomllib.loads("\n".join(lines))
        except (ValueError, RecursionError, OverflowError):
            pass
    warnings.update({"runtime", "dependency"})
    return {}


def _environment(comments, imports, warnings):
    baseline = program_baseline()
    version: str | None = baseline.version
    basis: str | None = "platform"
    meta = _metadata(comments, warnings)
    if "requires-python" in meta:
        requirement = meta["requires-python"]
        pinned = (
            re.fullmatch(r"==\s*(3\.\d+(?:\.\d+)?)", requirement.strip())
            if isinstance(requirement, str)
            else None
        )
        if pinned:
            try:
                version = TypeAdapter(RequestedPython).validate_python(pinned[1])
                basis = "declaration"
            except ValueError:
                warnings.add("runtime")
        else:
            warnings.add("runtime")
    if "runtime" in warnings:
        # Do not show the platform default as a verified match for an unknown range.
        version = None
        basis = None
    pins = []
    deps = meta.get("dependencies", [])
    if not isinstance(deps, list) or len(deps) > 64:
        warnings.add("dependency")
    else:
        pin = TypeAdapter(PinnedDependency)
        for dep in deps:
            try:
                pins.append(pin.validate_python(dep))
            except ValueError:
                warnings.add("dependency")
    try:
        env = ProgramEnvironment(
            runtime="python", version=version or baseline.version, dependencies=pins
        )
    except ValueError:
        warnings.add("dependency")
        pins = []
    else:
        if not env.is_baseline():
            warnings.add("runtime")
    known = {re.sub("[-_.]+", "-", s.split("==")[0].lower()) for s in pins}
    missing = sorted(
        name
        for name in imports
        if name not in sys.stdlib_module_names
        and re.sub("[-_.]+", "-", name.lower()) not in known
    )
    if missing:
        warnings.add("dependency")
    return version, basis, pins, missing[:64]


def _imports(tree, warnings):
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(i.name.partition(".")[0] for i in node.names)
        if isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                warnings.add("dynamic")
            else:
                imports.add(node.module.partition(".")[0])
    if imports & {
        "socket",
        "requests",
        "urllib",
        "http",
        "httpx",
        "aiohttp",
        "smtplib",
        "ftplib",
        "websockets",
        "paramiko",
    }:
        warnings.add("network")
    if imports & {"subprocess", "multiprocessing", "pty"}:
        warnings.add("process")
    if imports & {"ctypes", "importlib", "runpy", "pickle"}:
        warnings.add("dynamic")
    if any(not readable(name) for name in imports):
        warnings.add("dynamic")
    return {name for name in imports if readable(name)}


def inspect_candidate(candidate: InspectionRequest) -> ProgramInspection:
    text = candidate.content
    filename = candidate.filename
    pin = dict(
        candidate_id=candidate.candidate_id,
        revision=candidate.revision,
        digest="sha256:" + hashlib.sha256(text.encode()).hexdigest(),
    )
    if filename and (filename == ".py" or not filename.endswith((".py", ".txt"))):
        return ProgramInspection.model_validate(dict(**pin, status="unsupported"))
    try:
        tree, comments = _parse(text.removeprefix("\ufeff"))
        info = Interface()
        info.visit(tree)
        function = info.signature()
        notices = info.uncertain
        modules = _imports(tree, notices)
        version, basis, pins, missing = _environment(comments, modules, notices)
        name, purpose, source = _description(tree, comments)
        if function or info.cli or not tree.body:
            notices.add("entry")
        if not info.has_output:
            notices.add("result")
        if any(
            p.kind == "unknown" for p in (*info.inputs.values(), *info.outputs.values())
        ):
            notices.add("unknown_type")
        entry = (
            filename
            if filename and filename.endswith(".py") and filename != ".py"
            else "main.py"
        )
        return ProgramInspection.model_validate(
            dict(
                **pin,
                status="parsed",
                name=name or filename,
                purpose=purpose,
                description_from=source,
                entrypoint=entry,
                python_version=version,
                version_from=basis,
                dependencies=pins,
                missing=missing,
                inputs=list(info.inputs.values()),
                outputs=list(info.outputs.values()),
                cli=info.cli,
                function=function,
                notices=sorted(notices),
            )
        )
    except (OverflowError, RecursionError, _Limit):
        return ProgramInspection.model_validate(dict(**pin, status="limit"))
    except (SyntaxError, tokenize.TokenError, ValueError) as error:
        line = error.lineno if isinstance(error, SyntaxError) else None
        return ProgramInspection.model_validate(
            dict(**pin, status="invalid", line=line)
        )
