"""Public repository sources and inert, reproducible Skill installation packages."""

from __future__ import annotations

import base64
import io
import re
import stat
import zipfile
import zlib
from datetime import datetime
from typing import Literal
from urllib.parse import unquote, urlsplit

import yaml
from pydantic import UUID4, Field, TypeAdapter, ValidationError, model_validator

from app.domain.workbench.capabilities import CapabilityError, Strict
from app.domain.workbench.platform_skills import PlatformInput, PlatformPin
from app.domain.workbench.skill_dependencies import (
    EditionRequirement,
    SkillOperationRequirement,
)
from app.domain.workbench.skill_package import (
    MAX_FILE,
    MAX_FILES,
    MAX_TOTAL,
    canonical_path,
    unpack_skill,
)
from app.domain.workbench.skill_programs import (
    EditionProgram,
    ProgramMatch,
    ProgramOption,
    ProgramRequirements,
)
from app.domain.workbench.skill_suggestions import ProgramChoice, SuggestionChoice


def repository_parts(url: str) -> tuple[str, str, str | None, str]:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "github.com"
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Use a public github.com repository or directory URL")
    segments = [unquote(p) for p in parts.path.strip("/").split("/")]
    if len(segments) < 2 or any(
        not re.fullmatch(r"[A-Za-z0-9_.-]+", p) or p in (".", "..") for p in segments
    ):
        raise ValueError("Invalid GitHub repository URL")
    owner, repo = segments[:2]
    repo = repo.removesuffix(".git")
    if repo in ("", ".", ".."):
        raise ValueError("Repository name is required")
    if len(segments) == 2:
        return owner, repo, None, ""
    if len(segments) < 4 or segments[2] not in ("tree", "blob"):
        raise ValueError("Use a repository, directory, or SKILL.md URL")
    path = "/".join(segments[4:])
    if segments[2] == "blob":
        if not path or path.split("/")[-1] != "SKILL.md":
            raise ValueError("File links must point to SKILL.md")
        path = path.removesuffix("SKILL.md").rstrip("/")
    return owner, repo, segments[3], path


class SkillSource(Strict):
    repository: str
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    path: str


class RepositoryInput(Strict):
    kind: Literal["repository"]
    url: str = Field(min_length=15, max_length=1000)

    @model_validator(mode="after")
    def public_repository(self):
        repository_parts(self.url)
        return self


class WrittenInput(Strict):
    kind: Literal["written", "markdown"]
    content: str = Field(min_length=1, max_length=65536, repr=False)

    @model_validator(mode="after")
    def instruction(self):
        if (
            len(self.content.encode()) > 65536
            or "\x00" in self.content
            or not self.content.strip()
        ):
            raise ValueError("SKILL.md must contain nonempty UTF-8 text up to 64 KiB")
        return self


class ArchiveInput(Strict):
    kind: Literal["zip"]
    archive_base64: str = Field(min_length=4, max_length=2796204, repr=False)


class SkillPin(Strict):
    installation_id: UUID4
    revision: int = Field(ge=1, strict=True)
    asset_id: UUID4


class SkillPreview(Strict):
    update: SkillPin | None = None
    preview_id: UUID4
    source: RepositoryInput | WrittenInput | ArchiveInput | PlatformInput = Field(
        discriminator="kind"
    )


class SkillFile(Strict):
    path: str
    size: int
    sha256: str
    media_type: str


class SkillEdition(Strict):
    platform: PlatformPin | None = None
    id: UUID4
    name: str
    description: str
    version: str
    digest: str
    files: list[SkillFile]
    tools: list[EditionRequirement]
    program_requirements: list[EditionProgram] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    source: SkillSource | None
    imported_from: (
        Literal["written", "markdown", "zip", "repository", "platform"] | None
    )


class SkillObservation(Strict):
    tracking: bool
    checked_at: datetime | None
    last_success: datetime | None
    issue: Literal["missing", "unavailable", "invalid"] | None
    commit: str | None
    digest: str | None


class SkillHistory(Strict):
    observation: SkillObservation | None
    pin: SkillPin
    source_url: str | None
    editions: list[SkillEdition]


class SkillSwitch(Strict):
    pin: SkillPin
    difference: str = Field(pattern=r"^[a-f0-9]{64}$")


class SkillComparison(Strict):
    current: SkillEdition
    switch: SkillSwitch


class SkillCandidate(Strict):
    comparison: SkillComparison | None = None
    path: str
    name: str | None
    description: str | None
    version: str | None
    digest: str
    files: list[SkillFile]
    scripts: list[str]
    nested: list[str]
    instructions: str
    requirements: list[SkillOperationRequirement]
    program_requirements: ProgramRequirements = Field(
        default_factory=list, exclude_if=lambda v: not v
    )


class SkillPreviewCandidate(SkillCandidate):
    program_status: list[ProgramMatch] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )


class SkillPage(Strict):
    preview_id: UUID4
    kind: Literal["repository", "written", "markdown", "zip", "platform"]
    repository: str | None
    commit: str | None
    expires_at: datetime
    count: int
    total: int
    candidates: list[SkillPreviewCandidate]
    program_options: list[ProgramOption] = Field(
        default_factory=list, exclude_if=lambda v: not v
    )


class SkillConfirmation(Strict):
    switch: SkillSwitch | None = None
    operation_id: UUID4
    kind: Literal["repository", "written", "markdown", "zip", "platform"]
    path: str = Field(max_length=500)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, min_length=1, max_length=1000)
    version: str | None = Field(default=None, min_length=1, max_length=50)
    program_requirements: ProgramRequirements = Field(
        default_factory=list, exclude_if=lambda v: not v
    )
    adoptions: list[SuggestionChoice | ProgramChoice] = Field(
        default_factory=list, max_length=30, exclude_if=lambda v: not v
    )
    tool_requirements: list[SkillOperationRequirement] = Field(
        default_factory=list, max_length=30
    )

    @model_validator(mode="after")
    def check(self):
        if self.path:
            canonical_path(self.path)
        for value in (self.name, self.description, self.version):
            if value is not None and (not value.strip() or "\x00" in value):
                raise ValueError("Enter nonempty Skill metadata")
        targets = [
            ("program", r.program)
            if isinstance(r, ProgramChoice)
            else ("tool", r.requirement)
            for r in self.adoptions
        ]
        limits = {
            "program": len(self.program_requirements),
            "tool": len(self.tool_requirements),
        }
        if (
            len({(r.operation_id, r.index) for r in self.adoptions})
            != len(self.adoptions)
            or len(set(targets)) != len(targets)
            or any(index >= limits[kind] for kind, index in targets)
        ):
            raise ValueError("Review each suggestion and matching requirement once")
        if len({(r.url, r.name) for r in self.tool_requirements}) != len(
            self.tool_requirements
        ):
            raise ValueError("Duplicate Skill requirements")
        return self


def _distinct(node):
    if isinstance(node, yaml.MappingNode):
        keys = {
            key.value
            for key, _ in node.value
            if isinstance(key, yaml.ScalarNode) and key.tag == "tag:yaml.org,2002:str"
        }
        return len(keys) == len(node.value) and all(
            _distinct(child) for _, child in node.value
        )
    if isinstance(node, yaml.SequenceNode):
        return all(_distinct(child) for child in node.value)
    return True


def metadata(content: str, *, repository: bool) -> dict:
    lines = content.removeprefix("\ufeff").splitlines()
    values = {}
    if lines and lines[0].strip() == "---":
        end = next(
            (i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None
        )
        if end is None:
            raise CapabilityError("Invalid SKILL.md frontmatter")
        header = "\n".join(lines[1:end])
        try:
            depth = 0
            for index, event in enumerate(yaml.parse(header)):
                if isinstance(event, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
                    depth += 1
                elif isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
                    depth -= 1
                if index > 2000 or depth > 20 or isinstance(event, yaml.AliasEvent):
                    raise CapabilityError("Skill metadata exceeds structural limits")
            node = yaml.compose(header, Loader=yaml.SafeLoader)
            if node is not None and (
                not isinstance(node, yaml.MappingNode) or not _distinct(node)
            ):
                raise CapabilityError("Use distinct text fields in Skill metadata")
            values = yaml.safe_load(header) or {}
        except (yaml.YAMLError, RecursionError, ValueError) as exc:
            raise CapabilityError("Invalid Skill metadata") from exc

    def field(key, limit):
        value = values.get(key)
        if value is None:
            return None
        if key == "version" and type(value) in (int, float):
            value = str(value)
        if not isinstance(value, str) or len(value.strip()) > limit or "\x00" in value:
            raise CapabilityError(f"Invalid Skill {key}")
        return value.strip() or None

    name = field("name", 100)
    if repository and (not name or not TECHNICAL_NAME.fullmatch(name)):
        raise CapabilityError("Repository SKILL.md requires a valid technical name")
    try:
        programs = TypeAdapter(ProgramRequirements).validate_python(
            values.get("program_requirements", [])
        )
        requirements = TypeAdapter(list[SkillOperationRequirement]).validate_python(
            values.get("tool_requirements", [])
        )
    except ValidationError as exc:
        raise CapabilityError("Invalid declared Skill dependencies") from exc
    if len(requirements) > 30 or len({(r.url, r.name) for r in requirements}) != len(
        requirements
    ):
        raise CapabilityError("Invalid declared Skill dependencies")
    return dict(
        name=name,
        description=field("description", 1000),
        version=field("version", 50),
        requirements=[r.model_dump() for r in requirements],
        program_requirements=programs,
    )


TECHNICAL_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def candidate(package: dict, *, path: str = "", repository=False) -> dict:
    instructions = package["resources"]["SKILL.md"].decode("utf-8")
    paths = sorted(package["resources"])
    return SkillCandidate(
        path=path,
        **metadata(instructions, repository=repository),
        digest=package["digest"],
        files=package["files"],
        instructions=instructions,
        scripts=[
            p
            for p in paths
            if p.startswith("scripts/")
            or p.lower().endswith(
                (
                    ".py",
                    ".sh",
                    ".exe",
                    ".bat",
                    ".cmd",
                    ".ps1",
                    ".js",
                    ".mjs",
                    ".ts",
                    ".vbs",
                    ".com",
                    ".dll",
                    ".rb",
                    ".jar",
                    ".wasm",
                )
            )
        ],
        nested=[p for p in paths if p.casefold().endswith("/skill.md")],
    ).model_dump(mode="json", exclude_unset=True)


def repository_packages(
    raw: bytes, prefix: str = "", *, commit: str, only: str | None = None
) -> list[tuple[dict, str]]:
    """Never extract the repository, execute scripts, or follow archive links."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            # Git's ZIP archive stores the commit ID in the archive comment.
            # Check it before accepting a preview, installation or update.
            if not re.fullmatch(
                r"[a-f0-9]{40}", commit
            ) or archive.comment != commit.encode("ascii"):
                raise CapabilityError(
                    "Repository archive does not match the requested commit"
                )
            entries = archive.infolist()
            if len(entries) > 10000:
                raise CapabilityError(
                    "Repository contains too many files; upload a Skill ZIP instead"
                )
            names = {}
            roots = set()
            for entry in entries:
                if entry.orig_filename != entry.filename:
                    raise CapabilityError("Invalid repository filename")
                full = canonical_path(entry.filename.rstrip("/"))
                root, _, path = full.partition("/")
                roots.add(root)
                if entry.is_dir():
                    continue
                if not path:
                    raise CapabilityError(
                        "Repository entries must be below the repository root"
                    )
                if path in names:
                    raise CapabilityError("Duplicate repository path")
                names[path] = entry
            if len(roots) != 1:
                raise CapabilityError("Repository archive must have one root")
            directories = sorted(
                p.removesuffix("SKILL.md").rstrip("/")
                for p in names
                if p == "SKILL.md" or p.endswith("/SKILL.md")
            )
            directories = [
                d
                for d in directories
                if not prefix or d == prefix or d.startswith(prefix + "/")
            ]
            if only is not None:
                directories = [d for d in directories if d == only]
            if len(directories) > 50:
                raise CapabilityError(
                    "More than 50 Skills found; use a specific directory URL"
                )
            result = []
            preview_bytes = 0
            for directory in directories:
                output, count, total = io.BytesIO(), 0, 0
                with zipfile.ZipFile(
                    output, "w", compression=zipfile.ZIP_DEFLATED
                ) as target:
                    for path, entry in sorted(names.items()):
                        if directory and not path.startswith(directory + "/"):
                            continue
                        local = path[len(directory) + 1 :] if directory else path
                        mode = entry.external_attr >> 16
                        if (
                            stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                            or entry.flag_bits & 1
                        ):
                            raise CapabilityError(
                                "Skill packages cannot contain links, special or encrypted files"
                            )
                        count += 1
                        total += entry.file_size
                        if (
                            count > MAX_FILES
                            or total > MAX_TOTAL
                            or entry.file_size > MAX_FILE
                        ):
                            raise CapabilityError("Skill exceeds package size limits")
                        with archive.open(entry) as stream:
                            data = stream.read(MAX_FILE + 1)
                        if len(data) != entry.file_size:
                            raise CapabilityError("Invalid Skill file size")
                        info = zipfile.ZipInfo(local, date_time=(1980, 1, 1, 0, 0, 0))
                        info.compress_type = zipfile.ZIP_DEFLATED
                        target.writestr(info, data)
                encoded = base64.b64encode(output.getvalue()).decode("ascii")
                preview_bytes += total
                if preview_bytes > 8 * 1024 * 1024:
                    raise CapabilityError(
                        "Skill previews exceed 8 MiB; use a specific directory URL"
                    )
                package = unpack_skill(encoded)
                result.append(
                    (candidate(package, path=directory, repository=True), encoded)
                )
            return result
    except (
        zipfile.BadZipFile,
        OSError,
        ValueError,
        RuntimeError,
        NotImplementedError,
        EOFError,
        zlib.error,
    ) as exc:
        raise CapabilityError("Invalid repository archive") from exc
