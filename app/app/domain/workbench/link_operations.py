"""Private, one-call form checks on a paired Link. No executable or path is sent."""

import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.workbench.browser_operations import (
    Binding,
    FileListing,
    LookupBinding,
    LookupResult,
    Proof,
)
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.formal_method_generated import ManifestLabels
from app.domain.workbench.link_inventory import PROTOCOL, require_driver

BEGIN = "ui/begin"
DECIDE = "ui/decision"
RECEIPT = "ui/receipt"
SELECT = "ui/selectOriginal"
RELEASE = "ui/releaseOriginal"

Caption = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9_().\-\u4e00-\u9fff][A-Za-z0-9 _()./\-\u4e00-\u9fff]{0,62}[A-Za-z0-9_().\-\u4e00-\u9fff]$"
    ),
]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Id = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    ),
]


class LookupForm(LookupResult[ManifestLabels]):
    heading: Caption
    textbox: Caption
    button: Caption
    echo: Caption
    label: Caption

    def labels(self):
        fields = [self.heading, self.textbox, self.button, self.echo, self.label]
        if isinstance(self.format, ManifestLabels):
            fields.extend(
                [
                    self.format.version_label,
                    self.format.bytes_label,
                    self.format.sha256_label,
                ]
            )
        return fields

    @model_validator(mode="after")
    def distinct(self):
        labels = self.labels()
        if isinstance(self.format, ManifestLabels):
            self.format.paired(self.echo, self.label)
        if (
            any(
                re.search(r"[\x80-\x9f\u2028-\u202e\u2066-\u2069]", item)
                for item in labels
            )
            or len(set(labels)) != len(labels)
            or self.echo.startswith(self.label)
            or self.label.startswith(self.echo)
        ):
            raise ValueError("Ambiguous form")
        return self

    def check_value(self, value: str | FileListing):
        super().check_value(value)
        if isinstance(value, FileListing) and re.match(
            r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", value.name, re.I
        ):
            raise CapabilityError("Reserved device name")


class LocalPage(Binding):
    mode: Literal["browser"]
    site: str = Field(
        max_length=512,
        pattern=r"^https://([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}/[a-zA-Z0-9_/-]*$",
    )

    @model_validator(mode="after")
    def exact_site(self):
        if "//" in self.site[8:] or self.site[8:].split("/", 1)[0].split(".")[-1] in (
            "local",
            "localhost",
            "internal",
        ):
            raise ValueError("Use the exact approved public page")
        return self


class LocalApp(Binding):
    mode: Literal["desktop"]
    image: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,63}\.exe$")
    binary: Proof
    version: str = Field(pattern=r"^[0-9]{1,5}(\.[0-9]{1,5}){1,3}$")


class LinkBinding(LookupBinding[LookupForm]):
    target: LocalPage | LocalApp
    driver_version: str
    driver_digest: Proof

    @model_validator(mode="after")
    def pinned(self):
        require_driver(self.driver_version, self.driver_digest)
        return self

    @property
    def location(self):
        return (
            "local_browser" if isinstance(self.target, LocalPage) else "local_desktop"
        )

    def preview(self):
        target = self.target
        return dict(
            location=self.location,
            source=target.site if isinstance(target, LocalPage) else target.image,
            application_version=None
            if isinstance(target, LocalPage)
            else target.version,
            heading=self.form.heading,
            input_label=self.form.textbox,
            submit_label=self.form.button,
            result_label=self.form.label,
            sends=self.argument_field,
            returns=self.result_field,
            format=self.form.model_dump(mode="json")["format"],
            driver="cua-driver",
            version=self.driver_version,
        )


class LocalTask(Binding):
    relay_user: str = Field(pattern=r"^[A-Za-z0-9:_@.\-]{1,128}$")
    session_id: Id
    turn_digest: Proof
    request_digest: Proof
    permission_digest: Proof
    driver_digest: Proof
    driver_version: str = Field(max_length=32)
    issued: int = Field(gt=0)
    expires: int = Field(gt=0)
    purpose: Literal["verify_record"]
    destination: Literal["original_question"]
    cost: Literal["0"]
    account: Caption
    key: Key
    form: LookupForm
    target: LocalPage | LocalApp

    @model_validator(mode="after")
    def limited(self):
        if (
            not 0 < self.expires - self.issued <= 300
            or not self.driver_version.strip()
            or self.account in self.form.labels()
        ):
            raise ValueError("Invalid local scope")
        return self


class LocalKey(Binding):
    protocol: Literal["link-ui/v1"]
    action_id: Id
    device_id: Id
    generation: int = Field(gt=0, le=2147483647)
    task_digest: Proof

    @classmethod
    def for_task(
        cls, action_id: UUID, device_id: str, generation: int, task: LocalTask
    ):
        return cls(
            protocol=PROTOCOL,
            action_id=str(action_id),
            device_id=device_id,
            generation=generation,
            task_digest=digest(task.model_dump()),
        )


class RecordedAction(LocalKey):
    """Check a saved action against its own immutable task, even after an upgrade."""

    task: LocalTask

    @model_validator(mode="after")
    def bound(self):
        if self.task_digest != digest(self.task.model_dump()):
            raise ValueError("Mismatched local task")
        return self


class Begin(RecordedAction):
    @model_validator(mode="after")
    def current_driver(self):
        require_driver(self.task.driver_version, self.task.driver_digest)
        return self


class PickOriginal(Binding):
    """A fresh permission referencing a finished lookup, never a filesystem path."""

    request: Begin
    receipt_digest: Proof
    basis: Proof
    file: FileListing
    workspace: Id
    workspace_revision: Id
    purpose: Literal["personal_program_trial"]
    retention_minutes: Literal[30]
    issued: int = Field(gt=0)
    expires: int = Field(gt=0)


class ReleaseOriginal(Binding):
    transfer_digest: Proof
    challenge: Id


class OriginalBytes(ReleaseOriginal):
    content: str = Field(min_length=4, max_length=699052)


class Decision(LocalKey):
    revision: int = Field(ge=0, le=10000)
    directive: Literal["poll", "allow", "pause", "resume", "stop", "revoke"]
    challenge: Id | None

    @model_validator(mode="after")
    def permit(self):
        if (self.directive == "allow") != (self.challenge is not None):
            raise ValueError("One challenge per action")
        return self


Stage = Literal[
    "claimed",
    "launch_sent",
    "launched",
    "approved",
    "fill_sent",
    "filled",
    "query_sent",
    "verified",
]
Status = Literal["active", "waiting", "paused", "stopped", "unknown", "completed"]


class LocalEvent(Binding):
    stage: Stage
    proof: Proof


Reason = Literal[
    "none",
    "cancelled",
    "disconnected",
    "expired",
    "refused",
    "changed",
    "takeover",
    "unavailable",
    "revoked",
]


class LocalReceipt(LocalKey):
    revision: int = Field(ge=0, le=10000)
    status: Status
    reason: Reason
    events: list[LocalEvent] = Field(min_length=1, max_length=8)
    challenge: Id | None
    pending: Literal["launch", "fill", "query"] | None
    value: Annotated[str, Field(max_length=32)] | FileListing | None

    @model_validator(mode="after")
    def ordered(self):
        trace = [event.stage for event in self.events]
        expected = ["claimed"]
        if trace[1:2] == ["launch_sent"]:
            expected.extend(["launch_sent", "launched"])
        expected.extend(["approved", "fill_sent", "filled", "query_sent", "verified"])
        current = trace[-1]
        if trace != expected[: len(trace)] or self.revision < len(trace):
            raise ValueError("Invalid event sequence")
        if self.status == "waiting":
            if (
                self.challenge is None
                or self.pending is None
                or self.pending
                != {"claimed": "launch", "approved": "fill", "filled": "query"}.get(
                    current
                )
            ):
                raise ValueError("Unexpected step")
        elif self.challenge is not None or self.pending is not None:
            raise ValueError("Unexpected permission request")
        if (self.status in ("completed", "active", "waiting", "paused")) != (
            self.reason == "none"
        ):
            raise ValueError("Missing local disposition")
        if self.status == "completed":
            if current != "verified" or not self.value:
                raise ValueError("Missing readback")
        elif self.value is not None or (
            self.status == "stopped" and current.endswith("_sent")
        ):
            raise ValueError("Unverified local outcome")
        return self
