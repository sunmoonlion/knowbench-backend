"""Scope changes anywhere in a planning directory invalidate every facet count."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.workbench.directory_browse import browse
from app.application.workbench.registry_catalog import SceneRegistry
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.method_search import DirectoryBrowse, DirectoryLabels


async def test_changed_scope_neither_returns_nor_caches_a_mixed_ranking():
    refs = [
        MethodRef(method_id=uuid4(), version=1, digest="sha256:" + "1" * 64)
        for _ in range(2)
    ]
    view = DirectoryLabels.model_validate(
        {
            "subject": "author",
            "planning_revision": "0" * 64,
            "categories": {
                "tool": [],
                "expert": [
                    {
                        "group": "uncategorized",
                        "code": "uncategorized",
                        "group_name": "未分类",
                        "name": "未分类",
                    }
                ],
            },
            "items": [],
        }
    )
    in_transaction = False

    @asynccontextmanager
    async def transaction(**_):
        nonlocal in_transaction
        assert not in_transaction
        in_transaction = True
        try:
            yield
        finally:
            in_transaction = False

    calls = 0

    async def labels(subject, queries, *, planning_scope=False):
        nonlocal calls
        assert subject == "author" and not in_transaction
        if not planning_scope:
            assert queries == refs
            return view.model_copy(update={"planning_revision": None})
        calls += 1
        return (
            view
            if calls == 1
            else view.model_copy(update={"planning_revision": "1" * 64})
        )

    async def candidates(owner, limit, offset, **options):
        assert in_transaction
        return [
            {
                "method_id": ref.method_id,
                "latest_version": ref.version,
                "digest": ref.digest,
                "method_kind": "expert",
            }
            for ref in refs[offset : offset + limit]
        ]

    methods = SimpleNamespace(
        market=SimpleNamespace(
            directory_labels=labels,
            planning_window=AsyncMock(return_value=(refs, False)),
        )
    )
    repo = SimpleNamespace(
        transaction=transaction,
        actor_for_subject=AsyncMock(return_value="owner"),
        registry_method_candidates=candidates,
        save_directory_pages=AsyncMock(),
    )
    with pytest.raises(CapabilityError, match="changed while reading"):
        await browse(
            SceneRegistry(methods, repo),
            "author",
            "planning",
            DirectoryBrowse(kind="expert", limit=1),
        )
    assert calls == 2
    repo.save_directory_pages.assert_not_awaited()
