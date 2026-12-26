"""Keep immutable package identity separate from the owner's current choice."""

from __future__ import annotations

from typing import Any

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import StaleStateVersion
from app.domain.workbench.skill_execution import script_warnings
from app.domain.workbench.skill_installation import SkillConfirmation, SkillPin


def pin(row: dict[str, Any]) -> dict[str, Any]:
    return dict(
        installation_id=row["installation_id"],
        revision=row["installation_revision"],
        asset_id=row["id"],
    )


def edition(row: dict[str, Any]) -> dict[str, Any]:
    detail = row["detail"]
    return dict(
        id=row["id"],
        name=detail.get("display_name") or row["name"],
        description=detail["description"],
        version=detail["version"],
        digest=detail["digest"],
        files=detail["files"],
        source=detail.get("source"),
        imported_from=detail.get("imported_from"),
        platform=detail.get("platform"),
        **(
            {"program_requirements": detail["program_requirements"]}
            if detail.get("program_requirements")
            else {}
        ),
        tools=[
            {k: v for k, v in t.items() if k != "connection_id"}
            for t in detail.get("tool_requirements", [])
        ],
    )


def current(rows: list[dict[str, Any]]) -> dict[str, Any]:
    for row in rows:
        if row["id"] == row["current_id"]:
            return row
    raise StaleStateVersion("The current Skill is unavailable")


def history(rows: list[dict[str, Any]]) -> dict[str, Any]:
    selected = current(rows)
    return dict(
        pin=pin(selected),
        source_url=selected["source_url"],
        observation=dict(
            tracking=selected["tracking"],
            checked_at=selected["checked_at"],
            last_success=selected["last_success"],
            issue=selected["check_issue"],
            commit=selected["observed_commit"],
            digest=selected["observed_digest"],
        )
        if selected["source_url"]
        else None,
        editions=[
            dict(**edition(r), scripts=script_warnings(r["detail"]["files"]))
            for r in sorted(
                rows, key=lambda a: (a["created_at"], a["id"]), reverse=True
            )
        ],
    )


def match_target(rows: list[dict[str, Any]], target: dict[str, Any]) -> dict[str, Any]:
    head = current(rows)
    if pin(head) != target or head["status"] != "active":
        raise StaleStateVersion("Refresh the installation before comparing editions")
    return head


def same_source(
    rows: list[dict[str, Any]], data: dict[str, Any], path: str
) -> dict[str, Any] | None:
    matching = []
    for row in rows:
        if data["source"]["kind"] == "platform":
            if (row["detail"].get("platform") or {}).get("slug") == data["source"][
                "slug"
            ]:
                matching.append(row)
            continue
        source = row["detail"].get("source")
        if source and (source["repository"].casefold(), source["path"]) == (
            data["repository"].casefold(),
            path,
        ):
            matching.append(row)
    if len(matching) > 1:
        raise StaleStateVersion("Choose an unambiguous installation before comparing")
    return matching[0] if matching else None


def changed_release(other: dict[str, Any], data: dict[str, Any]) -> bool:
    if data["source"]["kind"] == "platform":
        prior = other["detail"]["platform"]
        candidate = data["source"]
        if candidate["release"] < prior["release"] or (
            candidate["release"] == prior["release"]
            and candidate["sha256"] != prior["sha256"]
        ):
            raise StaleStateVersion("Platform publication identity changed")
        return candidate["release"] > prior["release"]
    return other["detail"]["source"]["commit"] != data["commit"]


def compatible_source(head: dict[str, Any], source: dict[str, Any]) -> None:
    origin = head["detail"].get("imported_from")
    kind = source["kind"]
    if (
        origin == "repository"
        and kind == "repository"
        and head["source_url"] == source["url"]
    ):
        return
    if (
        origin == kind == "platform"
        and head["detail"]["platform"]["slug"] == source["slug"]
        and changed_release(head, {"source": source})
    ):
        return
    if origin in ("zip", "markdown") and kind in ("zip", "markdown"):
        return
    if origin == "written" and kind == "written":
        return
    raise StaleStateVersion("Use the original installation source")


def comparison(
    head: dict[str, Any], data: dict[str, Any], item: dict[str, Any]
) -> dict[str, Any]:
    old = edition(head)
    selected = {k: v for k, v in item.items() if k != "comparison"}
    return dict(
        current=old,
        switch=dict(
            pin=pin(head),
            difference=digest(
                dict(
                    current=old,
                    revision=head["revision"],
                    candidate=selected,
                    commit=data.get("commit"),
                    repository=data.get("repository"),
                    kind=data["source"]["kind"],
                    platform=data["source"]
                    if data["source"]["kind"] == "platform"
                    else None,
                )
            ),
        ),
    )


async def compare_import(
    repo: WorkbenchStore, owner: str, target: SkillPin | None, data: dict[str, Any]
) -> None:
    source = data["source"]
    if target:
        rows = await repo.skill_editions(owner, str(target.asset_id))
        head = match_target(rows, target.model_dump(mode="json"))
        compatible_source(head, source)
        if source["kind"] == "repository":
            path = head["detail"]["source"]["path"]
            data["candidates"] = [i for i in data["candidates"] if i["path"] == path]
            if not data["candidates"] or not same_source([head], data, path):
                raise StaleStateVersion("The original repository path disappeared")
        for item in data["candidates"]:
            item["comparison"] = comparison(head, data, item)
    elif source["kind"] in ("repository", "platform"):
        installed = await repo.skill_editions(owner)
        for item in data["candidates"]:
            other = same_source(installed, data, item["path"])
            if other and changed_release(other, data):
                item["comparison"] = comparison(other, data, item)


async def change_target(
    repo: WorkbenchStore,
    owner: str,
    data: dict[str, Any],
    item: dict[str, Any],
    body: SkillConfirmation,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    changes = item.get("comparison")
    if (body.switch.model_dump(mode="json") if body.switch else None) != (
        changes and changes["switch"]
    ):
        raise StaleStateVersion("Confirm the reviewed installation and difference")
    if not changes:
        return None, []
    target = changes["switch"]["pin"]
    rows = await repo.skill_editions(owner, target["asset_id"], lock=True)
    head = match_target(rows, target)
    if comparison(head, data, item) != changes:
        raise StaleStateVersion("The original version changed")
    return head, rows


def identical_version(
    rows: list[dict[str, Any]], fields: dict[str, Any], label: str
) -> dict[str, Any] | None:
    for row in rows:
        old = row["detail"]
        if fields.get("platform"):
            if fields["platform"] != old.get("platform"):
                continue
        elif fields.get("source"):
            if fields["source"] != old.get("source"):
                continue
        elif (fields["version"], fields["digest"]) != (old["version"], old["digest"]):
            continue
        if (
            any(old.get(k) != v for k, v in fields.items())
            or old.get("program_requirements", [])
            != fields.get("program_requirements", [])
            or (old.get("display_name") or row["name"]) != label
        ):
            raise StaleStateVersion("Review the existing version and dependencies")
        return row
    return None
