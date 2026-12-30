"""Application-owned transport-neutral data contracts."""

from app.application.dto.outbox import OutboxEvent

__all__ = ["OutboxEvent"]
