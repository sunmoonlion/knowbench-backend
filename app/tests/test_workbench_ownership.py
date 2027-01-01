"""Review the owner of every workbench SQL writer alongside the use case.

Names omit workbench_. @ marks a runtime issue table with no such prefix.
Migrations and fixtures do not run as application entry points.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "app"
STORE = Path("infrastructure/workbench")
OWNERS = {
    "workspace": {
        "commission_budget": "budget_members",
        "expert_continuity": "expert_duties",
        "operation_needs": "operation_needs",
        "personal_preferences": "memories preference_receipts user_prefs",
        "project_sessions": "projects sessions",
        "resource_history": "usage_preferences",
        "runtime_issues": "@runtime_issue @runtime_issue_event @runtime_issue_notice",
        "issue_evidence": "@runtime_issue @runtime_issue_feedback @runtime_issue_source",
        "service_handoffs": "@runtime_issue @runtime_issue_feedback @runtime_issue_source @runtime_service",
        "turn_selection": "capability_selections",
    },
    "agents": {
        "collaboration_rules": "collaboration_rules",
        "model_connections": "connection_changes credentials",
        "personal_agents": "personal_agents personal_notices personal_revisions",
        "special_agents": "special_agents special_assignments special_notices special_revisions",
    },
    "center": {
        "capability_repository": "capability_assets skill_discovery skill_files",
        "connection_changes": "mcp_connection_changes",
        "connection_credentials": "mcp_credentials",
        "connection_keys": "mcp_credentials mcp_oauth",
        "connection_setup": "capability_assets mcp_setups",
        "conversation_programs": "program_defaults",
        "environment_checks": "environment_checks program_environment_requests",
        "environment_restrictions": "environment_restrictions program_changes program_notices registry_sources",
        "environment_review": "environment_decisions environment_preparations environment_releases program_environment_requests",
        "issue_interventions": "program_interventions",
        "mcp_decisions": "mcp_operation_decisions mcp_review_receipts",
        "mcp_deployments": "mcp_deployment_events mcp_deployments mcp_discoveries",
        "mcp_discovery": "mcp_contracts mcp_definitions mcp_pages",
        "mcp_intake": "mcp_events mcp_notices mcp_requests",
        "mcp_refresh": "mcp_discoveries mcp_refresh_requests mcp_refreshes",
        "mcp_rules": "mcp_operation_rules",
        "oauth_operations": "mcp_oauth",
        "operation_defaults": "operation_defaults",
        "operation_labels": "mcp_labels",
        "program_controls": "program_changes program_environment_requests program_notices registry_sources",
        "program_drafts": "program_drafts",
        "program_inbox": "program_inbox",
        "program_proposals": "explanation_permissions program_proposal_decisions",
        "program_recommendations": "program_recommendations",
        "program_repository": "program_environment_request_operations program_environment_requests registry_sources",
        "program_selections": "program_environment_selections program_search registry_sources",
        "resource_specialties": "resource_specialties",
        "service_functions": "registry_service_functions",
        "skill_checks": "skill_installations",
        "skill_imports": "skill_imports",
        "skill_versions": "capability_assets skill_decisions skill_installations skill_versions",
    },
    "methods": {
        "formal_method_repository": "directory_pages formal_methods formal_validations incubation_tool_bindings",
    },
    "runtime": {
        "action_receipts": "browser_steps calls external_checks",
        "agent_onboarding": "agent_audit_events agent_install_credentials agent_pairings",
        "authorization_repository": "interactions method_authorizations task_resource_decisions",
        "call_repository": "calls interactions",
        "upstream_leases": "upstream_leases",
        "device_sessions": "environments relay_identities sandbox_leases sandboxes",
        "dispatch_claims": "commands turn_claims",
        "engine_approvals": "approval_log native_grants",
        "execution_recovery": "attempts interactions",
        "interaction_records": "artifacts interactions tasks",
        "link_actions": "link_actions",
        "method_trials": "incubations instruction_rates test_answers test_cases test_runs",
        "runner_leases": "runner_observations sandbox_leases",
        "script_holds": "script_funding",
        "session_events": "session_events",
        "task_attempts": "attempts interactions tasks",
        "trial_retention": "approval_log calls commands external_checks method_authorizations native_grants projects sessions task_resource_decisions tasks test_cases",
        "turn_control": "commands reading_drafts tasks turn_requests turn_stops",
        "usage_ledger": "budget_ledger",
    },
    "exchange": {
        "resource_handoffs": "resource_handoffs",
        "resource_returns": "resource_returns",
        "supply_handovers": "delivery_files task_data task_resolution",
        "usage_outbox": "usage_outbox",
    },
}

# The sole cross-owner write is expiry of an already sealed trial. Never
# authorize this module to insert projects, update choices, or reopen sessions.
RELEASE = {("update", "projects"), ("update", "sessions"), ("delete", "sessions")}
TARGET = re.compile(
    r"\b(insert\s+into|delete\s+from|update|merge\s+into|truncate(?:\s+table)?)\s+"
    r'(?:only\s+)?(?:"?\w+"?\s*\.\s*)?"?(workbench_\w+|runtime_issue\w*|runtime_service)\b',
    re.I,
)
DYNAMIC = re.compile(
    r"\b(?:insert\s+into|delete\s+from|update|merge\s+into|truncate(?:\s+table)?)\s*$",
    re.I,
)


def writes(source: str):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for action, name in TARGET.findall(
                re.sub(r"/\*.*?\*/", " ", node.value, flags=re.S)
            ):
                key = name.lower()
                yield (
                    action.split()[0].lower(),
                    key[10:] if key.startswith("workbench_") else "@" + key,
                )
        if isinstance(node, ast.JoinedStr):
            for before, expr in zip(node.values, node.values[1:], strict=False):
                if (
                    isinstance(before, ast.Constant)
                    and isinstance(expr, ast.FormattedValue)
                    and DYNAMIC.search(str(before.value))
                ):
                    raise AssertionError("Keep the write target explicit")
        if isinstance(node, ast.Call):
            target = node.func
            fn = (
                target.attr
                if isinstance(target, ast.Attribute)
                else getattr(target, "id", "")
            )
            if fn in {"update", "insert", "delete"} and node.args:
                label = ast.unparse(node.args[0]).lower()
                if label.startswith(("workbench", "runtimeissue", "runtimeservice")):
                    raise AssertionError("Review ORM writing workbench facts")


def check(path: Path, source: str):
    allowed = {}
    for owner, modules in OWNERS.items():
        for writer, facts in modules.items():
            if path == STORE / (writer + ".py"):
                allowed = {name: owner for name in facts.split()}
    for action, table in writes(source):
        assert table in allowed, (path, action, table)
        if path.stem == "trial_retention" and table in {"projects", "sessions"}:
            assert (action, table) in RELEASE
        yield table


def test_all_writers_have_one_declared_responsibility():
    modules = set()
    tables = {}
    for owner, writers in OWNERS.items():
        for name, facts in writers.items():
            assert name not in modules
            modules.add(name)
            for table in facts.split():
                if name == "trial_retention" and table in {"projects", "sessions"}:
                    continue
                assert tables.setdefault(table, owner) == owner
    for path in ROOT.rglob("*.py"):
        source = path.read_text()
        if "workbench" not in source.lower() and "runtime" not in source.lower():
            continue
        rel = path.relative_to(ROOT)
        found = set(check(rel, source))
        if rel.parent == STORE and path.stem in modules:
            modules.remove(path.stem)
            expected = next(m[path.stem] for m in OWNERS.values() if path.stem in m)
            assert found == set(expected.split()), rel
    assert not modules


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        ("cli/workbench_register.py", "UPDATE workbench_sandboxes SET token_ref = 'x'"),
        ("interfaces/endpoints/shortcut.py", 'DELETE FROM public."workbench_projects"'),
        (
            "infrastructure/workbench/capability_repository.py",
            "UPDATE /* owner */ workbench_calls SET status='ok'",
        ),
        (
            "infrastructure/workbench/turn_selection.py",
            "INSERT INTO workbench_capability_assets",
        ),
        (
            "infrastructure/workbench/trial_retention.py",
            "INSERT INTO workbench_projects",
        ),
        (
            "infrastructure/workbench/repository.py",
            "truncate table workbench_tool_grants",
        ),
    ],
)
def test_old_entry_or_other_responsibility_cannot_write(entry, code):
    with pytest.raises(AssertionError):
        list(check(Path(entry), f"sql={code!r}"))


@pytest.mark.parametrize(
    "code",
    [
        "session.execute(update(WorkbenchSession))",
        'sql=f"DELETE FROM {table} WHERE id = :id"',
    ],
)
def test_indirect_targets_need_review(code):
    with pytest.raises(AssertionError):
        list(writes(code))
