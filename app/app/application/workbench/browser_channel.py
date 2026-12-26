"""Protect worker stdout even when the container runtime retains its logs."""

from __future__ import annotations

import base64
import binascii
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PROTOCOL = "sunmoon.browser/1"


class BrowserStream(Protocol):
    async def send(self, frame: dict) -> None: ...
    async def receive(self) -> str: ...


class BrowserChannel:
    def __init__(self, stream: BrowserStream) -> None:
        self.stream = stream
        self._key = AESGCM.generate_key(bit_length=256)
        self._reader = AESGCM(self._key)
        self._sequence = 0
        self.opened = False

    async def open(self) -> None:
        if self.opened:
            raise OSError("Browser stream already opened")
        self.opened = True
        await self.stream.send(
            {"protocol": PROTOCOL, "key": base64.b64encode(self._key).decode("ascii")}
        )

    async def receive(self) -> bytes:
        if not self.opened:
            raise OSError("Browser stream not initialized")
        self._sequence += 1
        frame = await self.stream.receive()
        if len(frame) > 16384:
            raise OSError("Browser response exceeds limit")
        try:
            return self._reader.decrypt(
                self._sequence.to_bytes(12, "big"),
                base64.b64decode(frame.strip(), validate=True),
                PROTOCOL.encode(),
            )
        except (binascii.Error, InvalidTag, ValueError):
            raise OSError("Unverified browser response") from None
