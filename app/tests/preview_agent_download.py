"""Public fixture configuration only; no hosted installer or production credentials."""

from app.domain.workbench.engine_release import CODEX_VERSION, LINK_VERSION
from core.config import AgentDownload


def preview_download(scenario):
    if scenario == "empty":
        return None
    return AgentDownload(
        url=f"https://downloads.example/agent/{LINK_VERSION}/windows-x64.zip",
        version=LINK_VERSION,
        codex_version=CODEX_VERSION,
        size_bytes=174243923,
        zip_sha256="a" * 64,
        manifest_sha256="b" * 64,
    )
