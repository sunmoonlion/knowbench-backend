"""The reviewed release manifest ships with the service. No user input selects a file."""

import logging
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.platform_skills import PlatformOffer, PublishedSkill
from app.domain.workbench.skill_installation import metadata

# slug, display name, revision, version, supported locations, raw SKILL.md digest
RELEASES = (
    (
        "web-interaction",
        "网页操作",
        1,
        "1.0.0",
        ["cloud_browser", "local_browser"],
        "9a5d8baf4f2c8fba05e9ab1effbea4fd4cc40d8298ea285f481ed195edab09c5",
    ),
    (
        "desktop-interaction",
        "桌面操作",
        1,
        "1.0.0",
        ["local_desktop"],
        "3c18473b231ea68fada88f7cad53998ef861a8ab9d0e576b46264a78c9176f05",
    ),
)


@lru_cache(maxsize=1)
def platform_catalog():
    catalog = {}
    for slug, name, release, version, locations, checksum in RELEASES:
        try:
            data = (Path(__file__).with_name("skills") / slug / "SKILL.md").read_bytes()
            if sha256(data).hexdigest() != checksum:
                raise ValueError("Platform Skill publication digest mismatch")
            content = data.decode()
            fields = metadata(content, repository=True)
            if fields["name"] != slug or not fields["description"] or slug in catalog:
                raise ValueError("Invalid platform Skill metadata")
            offer = PlatformOffer.model_validate(
                dict(
                    slug=slug,
                    name=name,
                    description=fields["description"],
                    release=release,
                    version=version,
                    locations=locations,
                    sha256=checksum,
                )
            )
            catalog[slug] = PublishedSkill(offer, content)
        except (OSError, ValueError, CapabilityError):
            catalog.pop(slug, None)
            logging.getLogger(__name__).error(
                "Platform Skill excluded after publication validation: %s", slug
            )
    return MappingProxyType(catalog)
