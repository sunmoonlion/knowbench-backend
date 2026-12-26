"""Check the recorded repository and directory without installing or executing anything."""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from app.application.ports.workbench import WorkbenchStore
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.skill_installation import repository_packages


class SkillReader(Protocol):
    async def fetch(self, url: str) -> dict[str, Any]: ...


def inspect_path(result: dict[str, Any], path: str) -> dict[str, str]:
    packages = repository_packages(
        result["archive"], result["prefix"], commit=result["commit"], only=path
    )
    if not packages:
        return {"issue": "missing"}
    item = packages[0][0]
    if item["nested"]:
        return {"issue": "invalid"}
    return {"commit": result["commit"], "digest": item["digest"]}


async def check_source(repo: WorkbenchStore, reader: SkillReader) -> int:
    async with repo.transaction():
        rows = await repo.claim_skill_source()
    if not rows:
        return 0
    try:
        result = await reader.fetch(rows[0]["source_url"])
    except CapabilityError:
        result = None
    observations = {}
    for row in rows:
        origin = row["origin"]
        if result is None:
            observation = {"issue": "unavailable"}
        elif (
            not origin
            or origin["repository"].casefold() != result["repository"].casefold()
        ):
            observation = {"issue": "invalid"}
        else:
            path = origin["path"]
            if path not in observations:
                try:
                    observations[path] = await asyncio.to_thread(
                        inspect_path, result, path
                    )
                except CapabilityError:
                    observations[path] = {"issue": "invalid"}
            observation = observations[path]
        row["observation"] = observation

    accepted = 0
    async with repo.transaction():
        for row in sorted(rows, key=lambda row: row["id"]):
            if await repo.finish_skill_check(row, **row["observation"]):
                accepted += 1
    return accepted
