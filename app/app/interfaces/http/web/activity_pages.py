"""Scoped continuation for the project and conversation lists."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException

from app.application.ports.workbench import ActivityPage


class ActivityPages:
    def __init__(
        self,
        actor: str,
        resource: str,
        limit: int | None,
        cursor: str | None,
        **filters: str | bool | None,
    ):
        self.actor = actor
        self.filters = filters
        self.cursor = cursor
        self.page = None
        if limit is None:
            if cursor is not None:
                raise HTTPException(status_code=422, detail="cursor requires limit")
            return
        # A cursor describes a position only. Recheck ownership on every read.
        self.scope = hashlib.sha256(
            json.dumps([actor, resource, filters], sort_keys=True).encode()
        ).hexdigest()
        before = None
        if cursor is not None:
            try:
                scope, timestamp, identifier = cursor.split(".")
                if scope != self.scope:
                    raise ValueError
                at = datetime.strptime(timestamp, "%Y%m%dT%H%M%S%fZ").replace(
                    tzinfo=UTC
                )
                before = at, str(UUID(identifier))
            except ValueError:
                raise HTTPException(
                    status_code=422, detail="invalid list cursor"
                ) from None
        self.page = ActivityPage(limit, before)

    def result(self, key: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        if self.page is None:
            return {key: rows}
        items = rows[: self.page.limit]
        following = None
        if len(rows) > len(items):
            last = items[-1]
            at = last["last_active_at"].astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            following = f"{self.scope}.{at}.{last['id']}"
        return {
            key: items,
            "actor_id": self.actor,
            "filters": self.filters,
            "cursor": self.cursor,
            "next_cursor": following,
        }
