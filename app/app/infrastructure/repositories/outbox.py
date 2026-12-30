from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.outbox import OutboxEvent


class SqlOutboxRepository:
    """Record delivery intent and consumption in the caller’s transaction."""

    async def enqueue(self, session: AsyncSession, event: OutboxEvent) -> uuid.UUID:
        # Frozen DTOs still contain mutable dicts; revalidate before persistence.
        event = OutboxEvent.model_validate(event.model_dump())
        message_id = uuid.uuid4()
        result = await session.execute(
            text(
                """
                INSERT INTO outbox_message (
                    id, topic, aggregate_key, deduplication_key, payload, headers,
                    available_at
                ) VALUES (
                    :id, :topic, :aggregate_key, :deduplication_key,
                    CAST(:payload AS jsonb), CAST(:headers AS jsonb),
                    COALESCE(CAST(:not_before AS timestamptz), '-infinity'::timestamptz)
                )
                ON CONFLICT (deduplication_key) DO UPDATE SET
                    deduplication_key = EXCLUDED.deduplication_key
                WHERE outbox_message.topic=EXCLUDED.topic
                  AND outbox_message.aggregate_key=EXCLUDED.aggregate_key
                  AND outbox_message.payload=EXCLUDED.payload
                  AND outbox_message.headers=EXCLUDED.headers
                RETURNING id
                """
            ),
            {
                "id": message_id,
                "topic": event.topic,
                "aggregate_key": event.aggregate_key,
                "deduplication_key": event.deduplication_key,
                "payload": self._json(event.payload),
                "headers": self._json(event.transport_headers()),
                "not_before": event.not_before,
            },
        )
        message_id = result.scalar_one_or_none()
        if message_id is None:
            raise ValueError("outbox deduplication key reused with different intent")
        return message_id

    @staticmethod
    async def claim_inbox_once(
        session: AsyncSession, *, consumer: str, message_id: uuid.UUID
    ) -> bool:
        if not consumer or len(consumer) > 128:
            raise ValueError("invalid inbox consumer")
        result = await session.execute(
            text(
                """
                INSERT INTO inbox_message (consumer, message_id)
                VALUES (:consumer, :message_id)
                ON CONFLICT (consumer, message_id) DO NOTHING
                RETURNING message_id
                """
            ),
            {"consumer": consumer, "message_id": message_id},
        )
        return result.scalar_one_or_none() is not None

    @staticmethod
    def _json(value: object) -> str:
        import json

        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
