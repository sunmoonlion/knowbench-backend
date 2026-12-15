"""Host links, historical revisions and incomplete evidence."""

from copy import deepcopy
from decimal import Decimal

import pytest

from app.application.workbench.commission_view import summary
from app.domain.workbench.commissions import commissions


def match(tid, **values):
    return dict(
        owner_actor_id="mine",
        project_id="project",
        session_id="first",
        tenant="tenant",
        id=tid,
        work_id=tid,
        profile_id="FIND_EXPERT",
        profile_version="5",
        pack_source="builtin",
        original_input={"input": {"text": "Same question", **values}},
        links=[],
        activity_at=12,
        created_at=10,
        consumed=Decimal("0.05"),
        budget={"used": "0.05", "limit": "5"},
        state="SUCCEEDED",
        delivered_at=None,
        pending_ids=[],
        partial=0,
    )


def test_legacy_cross_conversation_revision_needs_both_host_receipt_and_original():
    a = match("a")
    b = match("b", revises="a")
    b["session_id"] = "second"
    c = match("c")
    a["links"] = [{"child": "b", "role": "revision"}]
    before = deepcopy([a, b, c])
    separate, revised = commissions([b, c, a])
    assert separate.id == "c"
    assert revised.id == "a" and revised.verified
    assert [t["id"] for t in revised.tasks] == ["a", "b"]
    assert revised.match == b
    assert summary(revised)["costs"] == [{"currency": "CNY", "spent": "0.10"}]
    assert summary(revised)["phase"] == "review"
    assert [a, b, c] == before
    a["links"] = []
    orphan, first = commissions([a, b])
    assert not orphan.verified and first.verified
    assert not summary(orphan)["cost_verified"]


@pytest.mark.parametrize(
    "conflict",
    [
        "project_id",
        "owner_actor_id",
        "tenant",
        "session_id",
        "work_id",
        "origin",
        "duplicate",
    ],
)
def test_contradictory_planning_receipt_is_not_a_charge_on_another_commission(conflict):
    root = match("root")
    child = match("child", origin_task="root")
    child.update(profile_version="7", work_id="root")
    root["links"] = [{"child": "child", "role": "planning"}]
    assert len(commissions([root, child])) == 1
    if conflict == "origin":
        child["original_input"]["input"]["origin_task"] = "other"
    elif conflict == "duplicate":
        root["links"] *= 2
    else:
        child[conflict] = "different"
    items = commissions([root, child])
    assert len(items) == 2 and all(not c.verified for c in items)
    assert all(summary(c)["costs"][0]["spent"] == "0.05" for c in items)


def test_replan_order_comes_from_host_receipts_and_currency_is_not_converted():
    root = match("root")
    plans = [match(key, origin_task="root") for key in ("second", "first")]
    for plan in plans:
        plan.update(profile_version="7", work_id="root")
    root["links"] = [{"child": key, "role": "planning"} for key in ("first", "second")]
    plans[0]["budget"]["currency"] = "USD"
    (item,) = commissions([*plans, root])
    assert item.current["id"] == "second"
    assert summary(item)["costs"] == [
        {"currency": "CNY", "spent": "0.10"},
        {"currency": "USD", "spent": "0.05"},
    ]
    plans[0]["budget"]["used"] = "0.08"
    assert not summary(item)["cost_verified"]
