"""退役固定清单的负向测试样本。"""

from __future__ import annotations

from typing import Any

from app.domain.workbench.packs import SMOKE

KNOWBOT = "0b8a6c3e-1f2d-4c5b-9a7e-6d5c4b3a2f10"


def manifest(version: str = "1", **pack_overrides: Any) -> dict[str, Any]:
    pack = SMOKE.model_dump(mode="json")
    for key in (
        "profile_id",
        "internal",
        "name",
        "tagline",
    ):
        pack.pop(key, None)
    pack.update({"pack_id": "my-method", "version": version, "title": "我的方法"})
    pack.update(pack_overrides)
    return {
        "schema": "knowbot-manifest/v2",
        "name": "我的方法",
        "tagline": "按我的口径看一家公司",
        "version": version,
        "runtime": "knowbench",
        "pack": pack,
        "bindings": [],
        "rule_sources": [{"rule": "口径", "source": "user_text", "ref": "第 4 问"}],
    }
