"""Selected device release for downloads and native commands only."""

from typing import Any

from app.domain.workbench.engine_release import CODEX_VERSION, LINK_VERSION


def approved_release(version: object, codex_version: object) -> bool:
    return version == LINK_VERSION and codex_version == CODEX_VERSION


def command_release(environment: dict[str, Any]) -> dict[str, str]:
    version, engine = environment.get("agent_version"), environment.get("codex_version")
    status = (
        "aligned"
        if approved_release(version, engine)
        else "missing"
        if not (version and engine)
        else "mismatch"
    )
    return {"status": status, "link": LINK_VERSION, "codex": CODEX_VERSION}
