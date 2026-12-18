"""Use the production preview and confirmation for dependent workbench tests."""

from dataclasses import dataclass, field
from uuid import UUID, uuid4

from app.application.workbench import skill_imports
from app.domain.workbench.skill_installation import (
    ArchiveInput,
    SkillConfirmation,
    SkillPreview,
    WrittenInput,
)

BASE = "/api/workbench/method-skill-center/skill-imports"


@dataclass
class Example:
    source: ArchiveInput | WrittenInput
    name: str
    description: str
    version: str
    tool_requirements: list = field(default_factory=list)
    preview_id: UUID = field(default_factory=uuid4)
    operation_id: UUID = field(default_factory=uuid4)

    def preview(self):
        return SkillPreview(preview_id=self.preview_id, source=self.source)

    def confirm(self, page):
        [item] = page["candidates"]
        return SkillConfirmation.model_validate(
            dict(
                operation_id=self.operation_id,
                kind=self.source.kind,
                path=item["path"],
                digest=item["digest"],
                tool_requirements=self.tool_requirements,
                **{
                    k: getattr(self, k)
                    for k in ("name", "description", "version")
                    if not item[k]
                },
            )
        )


async def install_example(svc, owner, example: Example):
    page = await skill_imports.preview(svc, owner, example.preview())
    return await skill_imports.install(
        svc, owner, example.preview_id, example.confirm(page)
    )
