from __future__ import annotations

import json
from functools import wraps
from typing import Any


def atomic(method):
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async with self.transaction():
            return await method(self, *args, **kwargs)

    return wrapped


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)
