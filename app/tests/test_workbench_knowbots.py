"""分身清单变成专家包（SDD 0027 P4）：只认运行方是这里的、工具与审批不比平台松、不用数据线工具。"""

from __future__ import annotations

import hashlib
import json

import pytest
from knowbot_fixtures import KNOWBOT, manifest

from app.application.workbench.catalog import (
    SOURCE_KNOWMART,
    expert_name,
    pack_for_task,
)
from app.domain.workbench import knowbots
from app.domain.workbench.errors import KnowbotInvalid


def test_author_trial_rejects_fixed_manifest():
    from internal_task_fixture import trial_snapshot

    with pytest.raises(KnowbotInvalid, match="retired"):
        trial_snapshot(manifest())


def test_direct_market_profiles_are_recognized_including_malformed_values():
    for value in (f"knowbot:{KNOWBOT}@3", "knowbot:", "knowbot:unknown"):
        assert knowbots.is_knowbot(value)
    assert not knowbots.is_knowbot("FIN_REVIEW")


def test_the_digest_is_knowmarts_canonical_json_sha256() -> None:
    doc = manifest()
    body = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    want = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    assert knowbots.manifest_digest(doc) == want


def test_tasks_read_their_own_snapshot() -> None:
    from internal_task_fixture import trial_snapshot
    from test_referenced_method_catalog import manifest as dynamic_manifest

    from app.domain.workbench.test_runs import trial_profile_id

    snapshot = trial_snapshot(dynamic_manifest())
    task = {
        **snapshot.task_columns(),
        "profile_id": trial_profile_id("sample"),
        "profile_version": snapshot.pack.version,
    }
    assert pack_for_task(task | {"pack_snapshot": manifest()["pack"]}) is None
    first = pack_for_task(task)
    assert first is not None
    pack = first
    assert pack.version == snapshot.pack.version
    assert pack_for_task(dict(task)) is first  # 同一份快照只解析一次
    assert pack_for_task(task | {"pack_snapshot": None}) is None
    builtin = pack_for_task({"profile_id": "FIN_REVIEW", "profile_version": None})
    assert builtin is not None and builtin.profile_id == "FIN_REVIEW"
    assert expert_name(task) == (pack.name or pack.title)
    assert (
        expert_name({"pack_source": SOURCE_KNOWMART, "pack_name": "列表行"}) == "列表行"
    )
