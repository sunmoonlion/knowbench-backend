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


async def decide_example(svc, owner, asset_id, action):
    from app.application.workbench import skill_changes
    from app.domain.workbench.skill_changes import SkillChange

    review, _, _ = await skill_changes.preview(svc, owner, asset_id, action)
    await skill_changes.change(
        svc,
        owner,
        asset_id,
        SkillChange(
            pin=review.pin,
            operation_id=uuid4(),
            action=action,
            target=review.target,
            basis=review.basis,
        ),
    )
    return await svc.repo.capability_asset(owner, asset_id)


async def review_and_decide(http, asset, action):
    root = "/api/workbench/method-skill-center/skills/"
    url = root + asset["id"]
    impact = await http.get(url + "/impact", params={"action": action})
    assert impact.is_success, impact.text
    fields = {k: impact.json()[k] for k in ("action", "pin", "basis", "target")}
    key = str(uuid4())
    request = dict(operation_id=key, **fields)
    response = await http.post(url + "/decisions", json=request)
    assert response.is_success, response.text
    assert response.json()["action"] == action
    assert (await http.get(root + "decisions/" + key)).json() == response.json()
    assert (await http.post(url + "/decisions", json=request)).json() == response.json()
    return response.json()
