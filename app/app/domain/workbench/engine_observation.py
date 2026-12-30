"""Only a handshake can supply the reported version. No host identifiers."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from app.domain.workbench.engine_release import (
    CODEX_VERSION,
    ENGINE_REVISION,
    LINK_VERSION,
)
from app.domain.workbench.native_target import reported_version


@dataclass(frozen=True)
class Handshake:
    at: datetime
    version: str | None

    @classmethod
    def read(cls, response: object) -> "Handshake":
        return cls(datetime.now(UTC), reported_version(response))

    @property
    def accepted(self) -> bool:
        return self.version == CODEX_VERSION


@dataclass(frozen=True)
class EngineUse:
    """Freeze only the combination checked at the last local dispatch decision."""

    handshake: Handshake
    uses_device: bool

    def __post_init__(self) -> None:
        if not isinstance(self.handshake, Handshake) or not self.handshake.accepted:
            raise ValueError("Missing native release evidence")

    def record(self) -> dict[str, str | None]:
        return {
            "release": ENGINE_REVISION,
            "codex": self.handshake.version,
            "handshake_at": self.handshake.at.isoformat(),
            "link": LINK_VERSION if self.uses_device else None,
        }


@dataclass(frozen=True)
class EnginePulse:
    connections: int
    versions: tuple[str, ...]
    last_handshake: datetime | None
    rejected: int
    unidentified: int

    @classmethod
    def collect(cls, links: Iterable[tuple[bool, Handshake | None]]) -> "EnginePulse":
        versions: set[str] = set()
        connections = rejected = unidentified = 0
        latest = None
        for connected, handshake in links:
            if connected:
                connections += 1
            if handshake is None:
                unidentified += int(connected)
                continue
            # A closed connection is no longer evidence of a working engine.
            if not connected and handshake.accepted:
                continue
            latest = max(latest, handshake.at) if latest else handshake.at
            if handshake.version is None:
                unidentified += 1
            else:
                versions.add(handshake.version)
                rejected += int(not handshake.accepted)
        return cls(connections, tuple(sorted(versions)), latest, rejected, unidentified)
