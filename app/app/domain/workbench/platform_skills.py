"""Platform release identity is supplied by KnowBench, never by instruction text."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from pydantic import Field

from app.domain.workbench.capabilities import Strict
from app.domain.workbench.errors import StaleStateVersion

LOCATIONS = {
    "web-interaction": ("cloud_browser", "local_browser"),
    "desktop-interaction": ("local_desktop",),
}


class PlatformPin(Strict):
    slug: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    release: int = Field(ge=1, strict=True)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class PlatformInput(PlatformPin):
    kind: Literal["platform"]

    def identity(self):
        return self.model_dump(exclude={"kind"})


class PlatformOffer(PlatformPin):
    name: str
    description: str
    version: str
    locations: list[Literal["cloud_browser", "local_browser", "local_desktop"]]


@dataclass(frozen=True)
class PublishedSkill:
    offer: PlatformOffer
    content: str

    def accepts(self, source: PlatformInput) -> bool:
        return (
            all(getattr(self.offer, k) == v for k, v in source.identity().items())
            and sha256(self.content.encode()).hexdigest() == source.sha256
        )


def published(catalog, source: PlatformInput) -> PublishedSkill:
    release = catalog.get(source.slug)
    if not release or not release.accepts(source):
        raise StaleStateVersion("Review the current platform publication")
    return release


def newer(catalog, detail):
    installed = detail.get("platform")
    if installed:
        release = catalog.get(installed["slug"])
        if release and release.offer.release > installed["release"]:
            return release.offer
    return None
