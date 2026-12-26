"""One approved original in the owner's temporary program input area."""

import base64
from hashlib import sha256
from typing import Literal
from uuid import UUID

from cryptography.fernet import InvalidToken
from pydantic import AwareDatetime

from app.domain.workbench.browser_operations import FileListing, Proof
from app.domain.workbench.capabilities import CapabilityError, Strict
from app.domain.workbench.script_contract_generated import ReceivedInput

RETENTION_MINUTES = 30


class Destination(Strict):
    call_id: UUID
    session_id: UUID
    workspace: UUID
    workspace_revision: UUID
    purpose: Literal["personal_program_trial"]
    retention_minutes: int
    key: str
    file: FileListing


class OriginalTarget(Destination):
    site: str
    path: str


class PairedOriginalTarget(Destination):
    location: Literal["local_browser", "local_desktop"]
    source: str
    application_version: str | None
    device_id: UUID
    account: str


class OriginalRef(Strict):
    call_id: UUID
    basis: Proof


class OriginalPin(Strict):
    target: OriginalTarget | PairedOriginalTarget
    basis: Proof
    expires_at: AwareDatetime

    def reference(self):
        return OriginalRef(call_id=self.target.call_id, basis=self.basis)

    def program_file(self):
        """Metadata for the author's approval. No device, account, URL or source path."""
        return {
            "call_id": str(self.target.call_id),
            "workspace": str(self.target.workspace),
            "workspace_revision": str(self.target.workspace_revision),
            "expires_at": self.model_dump(mode="json")["expires_at"],
            **self.target.file.model_dump(mode="json"),
        }

    def expected(self):
        file = self.target.file
        return ReceivedInput(name=file.name, bytes=file.bytes, sha256=file.sha256)


class TrialOriginal(OriginalPin):
    program_received_at: AwareDatetime | None
    cleared_at: AwareDatetime | None


class AvailableOriginals(Strict):
    items: list[OriginalPin]
    after: UUID | None


class OriginalDecision(Strict):
    action: Literal["download", "discard"]
    basis: Proof


class OriginalReceipt(Strict):
    target: OriginalTarget | PairedOriginalTarget
    basis: Proof
    status: Literal[
        "available",
        "needs_directory",
        "requesting",
        "staged",
        "failed",
        "unknown",
        "expired",
        "revoked",
        "discarded",
    ]
    approved_at: AwareDatetime | None = None
    received_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None
    cleared_at: AwareDatetime | None = None
    trial_task_id: UUID | None = None
    program_received_at: AwareDatetime | None = None

    def pin(self):
        if self.status != "staged" or not self.expires_at:
            raise CapabilityError("The original is not staged")
        return OriginalPin(
            target=self.target, basis=self.basis, expires_at=self.expires_at
        )


def check_content(file: FileListing, content: bytes):
    if (
        not isinstance(content, bytes)
        or len(content) != file.bytes
        or sha256(content).hexdigest() != file.sha256
    ):
        raise CapabilityError("Original does not match the file listing")


def _prefix(basis: str):
    return b"program-input\x00" + basis.encode("ascii")


def open_input(cipher, pin: OriginalPin, sealed: bytes):
    try:
        frame = cipher.decrypt(sealed)
    except InvalidToken:
        raise CapabilityError("Invalid original envelope") from None
    prefix = _prefix(pin.basis)
    if not frame.startswith(prefix):
        raise CapabilityError("Original belongs to another download")
    raw = frame[len(prefix) :]
    file = pin.target.file
    check_content(file, raw)
    return dict(
        path=file.name,
        sha256=file.sha256,
        data_base64=base64.b64encode(raw).decode("ascii"),
    )


def seal_input(cipher, basis: str, file: FileListing, content: bytes):
    check_content(file, content)
    return cipher.encrypt(_prefix(basis) + content)
