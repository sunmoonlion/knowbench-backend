"""从已核任务快照读取专家信息，试跑只使用本次作者目录。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.application.workbench.plan_receipts import catalog_for_task
from app.domain.workbench.execution_plan import catalog_header
from app.domain.workbench.formal_execution import is_formal
from app.domain.workbench.method_catalog import MethodCatalog
from app.domain.workbench.packs import ExpertPack, find_pack
from app.domain.workbench.source_tasks import PROGRAM_TASKS

SOURCE_BUILTIN = "builtin"
SOURCE_KNOWMART = "knowmart"
# 测试中的草稿：快照同分身，只在这次测试的委托上（SDD 0027 §3.4）
SOURCE_TEST = "knowlab-test"
SNAPSHOT_SOURCES = frozenset({SOURCE_KNOWMART, SOURCE_TEST})

_snapshots: dict[tuple[str, str], ExpertPack] = {}


@dataclass(frozen=True)
class PinnedTestCatalog:
    """Validated author test catalog, never a marketplace pin or fixed workflow."""

    pack: MethodCatalog
    digest: str

    def task_columns(self) -> dict[str, Any]:
        return {
            "pack_source": SOURCE_TEST,
            "pack_digest": self.digest,
            "pack_snapshot": self.pack.model_dump(mode="json"),
        }


def retired_fixed_task(task: dict[str, Any]) -> bool:
    """Persisted market and trial snapshots contain the inner pack, without its envelope."""
    snapshot = task.get("pack_snapshot")
    return task.get("pack_source") in SNAPSHOT_SOURCES and (
        not isinstance(snapshot, dict) or "runtime_contract" not in snapshot
    )


def retirement_code(task):
    from app.domain.workbench.expert_lookup import LegacyMatchRetired, legacy_match

    if legacy_match(task.get("profile_id"), task.get("profile_version")):
        return LegacyMatchRetired.code
    return "fixed_expert_retired" if retired_fixed_task(task) else None


def pack_for_task(task: dict[str, Any]) -> ExpertPack | None:
    """这件委托用的专家包。分身读委托上的快照（同一份快照只解析一次）。"""
    if is_formal(task):
        return None
    if retired_fixed_task(task):
        return None
    if task.get("pack_source") in SNAPSHOT_SOURCES:
        snapshot, digest = task.get("pack_snapshot"), task.get("pack_digest")
        if not isinstance(snapshot, dict) or not digest:
            return None
        key = (str(task.get("profile_id") or ""), str(digest))
        if key not in _snapshots:
            if len(_snapshots) > 512:
                _snapshots.clear()
            _snapshots[key] = catalog_header(catalog_for_task(task), profile_id=key[0])
        return _snapshots[key]
    return find_pack(str(task.get("profile_id") or ""), task.get("profile_version"))


def expert_name(row: dict[str, Any]) -> str:
    """给用户看的专家名字。row 可以是整条委托，也可以是带 pack_source、pack_name 的列表行。"""
    if row.get("pack_source") in PROGRAM_TASKS:
        return str(
            (row.get("pack_snapshot") or {}).get("source", {}).get("name")
            or row.get("pack_name")
            or "登记来源"
        )
    if is_formal(row):
        snapshot = row.get("pack_snapshot") or {}
        title = (
            snapshot.get("draft", {})
            .get("definition", {})
            .get("capability_declaration", {})
            .get("title")
        )
        from app.domain.workbench.ordinary_expert import ORDINARY_SOURCE

        fallback = (
            "正式专家" if row.get("pack_source") == ORDINARY_SOURCE else "正式方法测试"
        )
        return str(title or row.get("pack_name") or fallback)
    if row.get("pack_source") in SNAPSHOT_SOURCES:
        if row.get("pack_name"):
            return str(row["pack_name"])
        if (
            isinstance(row.get("pack_snapshot"), dict)
            and "runtime_contract" in row["pack_snapshot"]
        ):
            catalog = catalog_for_task(row)
            return catalog.name or catalog.title
        return ""
    pack = find_pack(str(row.get("profile_id") or ""), row.get("profile_version"))
    return (pack.name or pack.title) if pack else ""
