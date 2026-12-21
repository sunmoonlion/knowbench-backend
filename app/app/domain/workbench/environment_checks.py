"""An operator can exercise only the approved image with this fixed probe."""

import base64
import hashlib
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.domain.workbench.capabilities import digest
from app.domain.workbench.environment_review import BASELINE, CLOUD_SCOPE
from app.domain.workbench.registry_sources import ProgramEnvironment
from app.domain.workbench.script_contract_generated import (
    ProgramImage,
    ScriptExecution,
    ScriptResult,
)
from app.domain.workbench.script_io import (
    arguments_file,
    program_input_receipt,
    script_outputs,
)

OPERATIONS = "knowbench.operations"
_PROBE = b"""import json
import os
import platform
from pathlib import Path

def verify():
    if os.getuid() != 10001 or os.getgid() != 10001:
        return False
    if not os.statvfs('/').f_flag & os.ST_RDONLY:
        return False
    if Path('/var/run/secrets/kubernetes.io/serviceaccount').exists():
        return False
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    if int(status['CapEff'], 16) or int(status['NoNewPrivs']) != 1:
        return False
    return True

args = json.loads((Path(os.environ['SUNMOON_INPUT_DIR']) / 'arguments.json').read_text())
out = {'challenge': args['challenge'], 'python': platform.python_version(), 'isolated': verify()}
(Path(os.environ['SUNMOON_OUTPUT_DIR']) / 'result.json').write_text(json.dumps(out))
"""


class EnvironmentAccess(BaseModel):
    """Personal use rights are separate from the right to check a build."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    actor_id: UUID
    scope: Literal["cloud"]
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: AwareDatetime

    def active(self, actor, fingerprint):
        return (
            self.scope == CLOUD_SCOPE
            and self.fingerprint == fingerprint
            and str(self.actor_id) == str(actor)
            and self.expires_at > datetime.now(UTC)
        )


class BuildGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    actor_id: UUID
    scope: Literal["cloud"]
    base_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    requirements_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: AwareDatetime
    image: ProgramImage

    def key(self):
        return digest(self.model_dump(mode="json"))

    def active(self, who):
        return (
            self.actor_id == who
            and self.expires_at > datetime.now(UTC)
            and self.scope == CLOUD_SCOPE
            and self.base_revision == BASELINE.fingerprint()
        )

    def matches(self, job):
        return (
            job.scope == self.scope
            and job.base_revision == self.base_revision
            and job.requirements_digest == self.requirements_digest
            and digest(job.requirements) == self.requirements_digest
            and satisfies(self.image, job.requirements)
        )


def satisfies(image: ProgramImage, requirements: dict) -> bool:
    wanted = ProgramEnvironment.model_validate(requirements)
    return (
        not wanted.is_baseline()
        and wanted.runtime == image.runtime
        and wanted.version in (image.version, image.version.rsplit(".", 1)[0])
        and wanted.canonical_requirements()["dependencies"] == image.dependencies
    )


def verified_image(row) -> ProgramImage | None:
    if not row or not row.image or row.base_revision != BASELINE.fingerprint():
        return None
    image = ProgramImage.model_validate(row.image)
    expected = ProgramEnvironment.model_validate(
        row.environment
    ).canonical_requirements()
    if (
        expected != row.requirements
        or digest(expected) != row.requirements_digest
        or not satisfies(image, expected)
    ):
        return None
    return image


def probe(image: ProgramImage, challenge: str):
    path = "check.py"
    return ScriptExecution.model_validate(
        dict(
            path=path,
            environment=image,
            files=[
                dict(
                    path=path,
                    data_base64=base64.b64encode(_PROBE).decode(),
                    sha256=hashlib.sha256(_PROBE).hexdigest(),
                )
            ],
            inputs=[arguments_file({"challenge": challenge})],
        )
    ).model_dump(mode="json")


def failure(result: ScriptResult, image: ProgramImage, challenge: str):
    if not result.environment or result.environment.fingerprint != image.fingerprint():
        return "environment_mismatch"
    try:
        evidence = result.model_dump()
        program_input_receipt(evidence, {"challenge": challenge})
        values = script_outputs(evidence)
    except ValueError:
        return "entry_failed"
    if (
        values.get("challenge") != challenge
        or values.get("python") != image.version
        or set(values) != {"challenge", "python", "isolated"}
    ):
        return "entry_failed"
    if values["isolated"] is not True:
        return "isolation_failed"
    return None
