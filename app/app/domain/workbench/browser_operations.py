"""Reviewed read-only HTML form bindings and their single-use execution evidence."""

from __future__ import annotations

import re
from datetime import date
from hashlib import sha256
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_generated import FileManifestFields
from app.domain.workbench.script_contract_generated import InputName

Proof = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Caption = Annotated[
    str, Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")
]
FieldName = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")]
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


class Binding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class BrowserTools(Binding):
    browser_navigate: Proof
    browser_snapshot: Proof
    browser_type: Proof
    browser_click: Proof


class BrowserInventory(Binding):
    driver: Literal["@playwright/mcp"]
    version: Caption
    protocol: Literal["2025-06-18"]
    engine: Caption
    browser: Caption
    tools: BrowserTools


class LookupResult(Binding):
    format: Literal["date", "decimal"]

    def check_value(self, value: str):
        if self.format == "date":
            try:
                if date.fromisoformat(value).isoformat() == value:
                    return
            except ValueError:
                pass
        elif re.fullmatch(r"-?(0|[1-9][0-9]{0,19})(\.[0-9]{1,10})?", value):
            return
        raise CapabilityError("Invalid result format")


class FileListing(Binding):
    """Metadata observed on the source page. No document has been transferred."""

    name: InputName
    bytes: int = Field(ge=1, le=512 * 1024)
    sha256: Proof
    version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

    @model_validator(mode="after")
    def transferable(self):
        if (
            self.name.lower() == "arguments.json"
            or self.name.endswith(".")
            or ".." in self.name
        ):
            raise ValueError("Invalid source file listing")
        return self


class ReadForm(Binding):
    format: Literal["date", "decimal"] | FileManifestFields
    entry: str = Field(min_length=10, max_length=512)
    result_path: str = Field(min_length=1, max_length=512)
    parameter: FieldName
    textbox: Caption
    button: Caption
    heading: Caption
    label: Caption

    @model_validator(mode="after")
    def site(self):
        site = urlsplit(self.entry)
        host = site.hostname or ""
        if (
            site.scheme != "https"
            or self.entry != f"https://{host}{site.path}"
            or len(host) > 253
            or "." not in host
            or host.split(".")[-1].isdigit()
            or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in host.split(".")
            )
            or any(
                not re.fullmatch(r"/[a-zA-Z0-9_/-]*", p) or "//" in p
                for p in (site.path, self.result_path)
            )
        ):
            raise ValueError(
                "A reviewed HTTPS origin and exact form paths are required"
            )
        if isinstance(self.format, FileManifestFields) and self.format.path in (
            site.path,
            self.result_path,
        ):
            raise ValueError("A file must have its own reviewed path")
        return self

    def check_value(self, value: str | FileListing):
        if isinstance(self.format, FileManifestFields):
            if isinstance(value, FileListing):
                return
        elif isinstance(value, str):
            return LookupResult(format=self.format).check_value(value)
        raise CapabilityError("Result differs from the approved format")

    def target(self, key: str):
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise CapabilityError("Invalid lookup key")
        return (
            f"https://{urlsplit(self.entry).hostname}{self.result_path}?"
            + urlencode({self.parameter: key})
        )


class LookupBinding(Binding):
    description: Caption
    argument_field: FieldName
    result_field: FieldName

    @model_validator(mode="after")
    def distinct(self):
        if self.argument_field == self.result_field:
            raise ValueError("Lookup key and result need distinct names")
        return self

    def result_schema(self) -> dict:
        return dict(type="string")

    def descriptor(self, name):
        return dict(
            name=name,
            description=self.description,
            inputSchema=dict(
                type="object",
                additionalProperties=False,
                required=[self.argument_field],
                properties={
                    self.argument_field: dict(
                        type="string", pattern="^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
                    )
                },
            ),
            outputSchema=dict(
                type="object",
                additionalProperties=False,
                required=[self.argument_field, self.result_field],
                properties={
                    self.argument_field: dict(type="string"),
                    self.result_field: self.result_schema(),
                },
            ),
        )

    def key(self, arguments):
        if set(arguments) != {self.argument_field}:
            raise CapabilityError("Only the reviewed lookup key may leave the sandbox")
        key = arguments[self.argument_field]
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise CapabilityError("Invalid lookup key")
        return key


class BrowserBinding(LookupBinding):
    inventory: BrowserInventory
    form: ReadForm

    def result_schema(self) -> dict:
        if not isinstance(self.form.format, FileManifestFields):
            return super().result_schema()
        schema = FileListing.model_json_schema()
        schema["description"] = "Source listing only. No file downloaded or delivered."
        return schema

    def preview(self):
        return dict(
            location="cloud_browser",
            site=self.form.entry,
            result_path=self.form.result_path,
            input_label=self.form.textbox,
            result_label=self.form.label,
            sends=self.argument_field,
            returns=self.result_field,
            format=self.form.model_dump(mode="json")["format"],
            driver=self.inventory.driver,
            version=self.inventory.version,
            browser=self.inventory.browser,
        )


class InventoryReport(Binding):
    kind: Literal["inventory"]
    challenge: UUID
    inventory: BrowserInventory


class Inspected(Binding):
    kind: Literal["inspected"]
    challenge: UUID


class Stopped(Binding):
    kind: Literal["stopped"]
    reason: Literal[
        "target",
        "shape",
        "site",
        "scope",
        "evidence",
        "permission",
        "expired",
        "changed",
        "restricted",
        "version",
        "listing",
        "driver",
    ]


class Message(Binding):
    action: UUID
    generation: int = Field(ge=1)
    seq: int = Field(ge=1, le=4)


class Step(Message):
    kind: Literal["step"]
    proof: Proof
    step: Literal["navigate", "type", "submit", "verify"]


class Document(Message):
    kind: Literal["document"]


class Verified(Message):
    kind: Literal["verified"]
    proof: Proof
    entryDigest: Proof
    resultDigest: Proof
    argument: str = Field(min_length=1, max_length=64)
    value: Annotated[str, Field(min_length=1, max_length=64)] | FileListing


def text_proof(text: str):
    return sha256(text.encode("utf8")).hexdigest()
