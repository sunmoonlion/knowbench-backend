"""One approved original in the owner's temporary program input area."""

from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime

from app.domain.workbench.browser_operations import FileListing, Proof
from app.domain.workbench.capabilities import CapabilityError, Strict

RETENTION_MINUTES = 30


class OriginalTarget(Strict):
    call_id: UUID
    session_id: UUID
    workspace: UUID
    workspace_revision: UUID
    purpose: Literal["personal_program_trial"]
    retention_minutes: int
    site: str
    path: str
    key: str
    file: FileListing


class OriginalDecision(Strict):
    action: Literal["download", "discard"]
    basis: Proof


class OriginalReceipt(Strict):
    target: OriginalTarget
    basis: Proof
    status: Literal[
        "available",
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


def check_content(file: FileListing, content: bytes):
    if (
        not isinstance(content, bytes)
        or len(content) != file.bytes
        or sha256(content).hexdigest() != file.sha256
    ):
        raise CapabilityError("Original does not match the file listing")


def seal_input(cipher, basis: str, file: FileListing, content: bytes):
    check_content(file, content)
    return cipher.encrypt(b"program-input\x00" + basis.encode("ascii") + content)
