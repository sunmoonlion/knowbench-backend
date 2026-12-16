"""工具级审批的策略（approval.md「工具级：策略」）：三档、分类、步骤只能更严、授权匹配。纯函数。"""

import pytest

from app.domain.workbench.tool_policy import (
    CATEGORY_COMMAND,
    CATEGORY_FILE_IN,
    CATEGORY_FILE_OUT,
    CATEGORY_OTHER,
    ToolPolicy,
    ToolPolicyOverride,
    classify,
    decide,
    dependents,
    merge_policy,
    requires_file_review,
)


def test_defaults_follow_the_table():
    p = ToolPolicy()
    assert decide(p, CATEGORY_FILE_IN, ()) == "allow"
    assert decide(p, CATEGORY_FILE_OUT, ()) == "deny"
    assert decide(p, CATEGORY_COMMAND, ("git", "status")) == "ask"
    assert decide(p, "network", ()) == "deny"
    # 没写到的种类：问人，不可配置
    assert decide(p, CATEGORY_OTHER, ()) == "ask"


def test_command_allow_prefix_matches_argument_by_argument():
    p = ToolPolicy(command_allow=(("git", "status"), ("python", "-m", "pytest")))
    assert decide(p, CATEGORY_COMMAND, ("git", "status", "--short")) == "allow"
    assert decide(p, CATEGORY_COMMAND, ("git", "push")) == "ask"
    # 前缀必须逐个参数相等，不是子串
    assert decide(p, CATEGORY_COMMAND, ("git", "status-x")) == "ask"


def test_after_a_decline_permitted_operations_ask_and_prohibitions_hold():
    p = ToolPolicy()
    assert decide(p, CATEGORY_FILE_IN, (), after_decline=True) == "ask"
    assert decide(p, CATEGORY_FILE_OUT, (), after_decline=True) == "deny"


def test_classify_reads_the_request():
    assert classify(
        "item/commandExecution/requestApproval", {"command": "touch /x/y"}
    ) == (CATEGORY_COMMAND, ("touch", "/x/y"))
    assert classify(
        "item/commandExecution/requestApproval", {"command": ["git", "status"]}
    ) == (CATEGORY_COMMAND, ("git", "status"))
    assert classify("item/fileChange/requestApproval", {}) == (CATEGORY_FILE_IN, ())
    assert classify(
        "item/fileChange/requestApproval", {"grantRoot": "/home/u/other"}
    ) == (CATEGORY_FILE_OUT, ())
    assert classify("item/something/requestApproval", {}) == (CATEGORY_OTHER, ())


def test_steps_can_only_tighten():
    base = ToolPolicy()
    tighter = merge_policy(base, ToolPolicyOverride(file_change_in_project="ask"))
    assert tighter.file_change_in_project == "ask"
    added = merge_policy(base, ToolPolicyOverride(command_allow=(("ls",),)))
    assert added.command_allow == (("ls",),)
    with pytest.raises(ValueError):
        merge_policy(base, ToolPolicyOverride(command="allow"))
    with pytest.raises(ValueError):
        merge_policy(base, ToolPolicyOverride(file_change_outside="ask"))
    with pytest.raises(ValueError):
        merge_policy(
            ToolPolicy(questions="deny"), ToolPolicyOverride(questions="allow")
        )


def test_task_permission_requires_verifiable_arguments_and_paths():
    from app.domain.workbench.native_approval import COMMAND, FILE, repeatable_operation

    def command(tail):
        return repeatable_operation(
            {"method": COMMAND, "cwd": "/p", "command": "wc -l " + tail}, "/p"
        )

    assert command("/p/a") and command("/p/a") != command("/p/b")
    for tail in ["/p/../else", "/other", "/p/a /p/b", "$file", "/p/a; echo"]:
        assert command(tail) is None

    def files(*paths):
        return repeatable_operation(
            {
                "method": FILE,
                "changes": [{"path": name, "type": "update"} for name in paths],
            },
            "/p",
        )

    assert files("/p/a") and files("/p/a") != files("/p/b")
    assert files("/p/a", "/other") is None
    assert (
        repeatable_operation(
            {"category": CATEGORY_FILE_IN, "command_prefix": None}, "/p"
        )
        is None
    )


def test_dependents_follow_input_refs():
    class S:
        def __init__(self, step_id, out, refs=()):
            self.step_id, self.output_artifact, self.input_refs, self.title = (
                step_id,
                out,
                refs,
                step_id,
            )

    wf = [S("a", "A"), S("b", "B", ("A",)), S("c", "C", ("A", "B")), S("d", "D")]
    assert [d["step_id"] for d in dependents(wf, "a")] == ["b", "c"]
    assert dependents(wf, "d") == []


def test_failed_patch_requires_review_even_with_no_grant_root():
    method = "item/fileChange/requestApproval"
    params = {"grantRoot": None, "reason": "command failed; retry without sandbox?"}
    assert requires_file_review(method, params)
    assert requires_file_review(
        method, {**params, "reason": " RETRY   without Sandbox? "}
    )
    assert not requires_file_review(method, {"reason": "new patch"})
    assert not requires_file_review(method, {})
    assert not requires_file_review("item/commandExecution/requestApproval", params)


def test_proposal_belongs_to_one_open_item_and_current_content():
    from app.domain.workbench.native_approval import FILE, choices, proposals

    request = {"itemId": "a", "threadId": "thread", "turnId": "turn"}

    def change(diff, **fields):
        return {
            "kind": {"type": "update"},
            "path": "/work/report",
            "diff": diff,
            **fields,
        }

    def start(*changes):
        return {
            "type": "item/started",
            "payload": {
                "turnId": "turn",
                "threadId": "thread",
                "item": {
                    "type": "fileChange",
                    "id": "a",
                    "status": "inProgress",
                    "changes": list(changes),
                },
            },
        }

    first = start(change("initial"))
    patch = {
        "type": "item/fileChange/patchUpdated",
        "payload": {**request, "changes": [change("latest")]},
    }
    latest = proposals([first, patch], request, "/work")
    assert latest and [row["diff"] for row in latest] == ["latest"]
    assert proposals([first], request, "/work") != latest
    for rows in (
        [first, first],
        [patch],
        [first, {**first, "type": "item/completed"}],
        [first, {**patch, "payload": {**patch["payload"], "turnId": "previous"}}],
        [first, {**patch, "payload": {**patch["payload"], "itemId": "b"}}],
        [start(change(""))],
        [start(change("x"), change("y", path="/elsewhere"))],
        [start(change("x", kind={"type": "update", "move_path": "/elsewhere"}))],
        [start(change("x", kind={"type": "update", "move_path": ""}))],
    ):
        assert proposals(rows, request, "/work") is None
    for extra in (
        {"environmentId": "other"},
        {"additionalPermissions": {"network": {}}},
        {"grantRoot": "/other"},
    ):
        assert [
            o["id"]
            for o in choices(
                FILE,
                request | extra,
                root="/work",
                environment="selected",
                changes=latest,
            )
        ] == ["decline", "cancel"]


def test_native_decisions_cannot_be_widened_or_borrowed():
    from app.domain.workbench.native_approval import COMMAND, choices

    request = {
        "itemId": "a",
        "threadId": "thread",
        "turnId": "turn",
        "command": "wc -l /work/details",
        "cwd": "/work",
        "environmentId": "selected",
    }

    def offered(**values):
        return [
            o["id"]
            for o in choices(
                COMMAND, request | values, root="/work", environment="selected"
            )
        ]

    assert not offered()
    assert not offered(availableDecisions=[])
    options = [
        "accept",
        "acceptForSession",
        {"acceptWithExecpolicyAmendment": {}},
        "cancel",
    ]
    assert offered(availableDecisions=options) == ["accept", "cancel"]
    for extra in (
        {"cwd": "/other"},
        {"command": ""},
        {"environmentId": "other"},
        {"kind": "unknown"},
        {"additionalPermissions": {"network": {}}},
    ):
        assert offered(availableDecisions=options, **extra) == ["cancel"]
