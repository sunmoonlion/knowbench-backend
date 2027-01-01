from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_legacy_split_backend_shortcuts_are_absent() -> None:
    auth_service = (ROOT / "app/application/services/auth_service.py").read_text()
    api = (ROOT / "app/bootstrap/api.py").read_text()
    routes = (ROOT / "app/interfaces/http/routes.py").read_text()

    assert "AdminAuthService" not in auth_service
    assert "WebAuthService" not in auth_service
    assert "ADMIN_BACKEND_INTERNAL_URL" not in api
    assert "WEB_BACKEND_INTERNAL_URL" not in api
    assert 'allow_origins=["*"]' not in api
    assert "admin_auth_router" in routes and "web_auth_router" in routes


def test_interface_partition_and_dependency_direction_are_explicit() -> None:
    assert (ROOT / "app/interfaces/http/admin/auth.py").is_file()
    assert (ROOT / "app/interfaces/http/web/auth.py").is_file()
    assert (ROOT / "app/interfaces/http/web/interactions.py").is_file()
    assert (ROOT / "app/bootstrap/api.py").is_file()
    assert (ROOT / "app/bootstrap/worker.py").is_file()
    assert (ROOT / "app/bootstrap/scheduler.py").is_file()
    assert (ROOT / "app/bootstrap/migration.py").is_file()
    assert (ROOT / "app/infrastructure/repositories/outbox.py").is_file()
    assert (ROOT / "app/infrastructure/security/service_identity.py").is_file()

    application_sources = "\n".join(
        path.read_text() for path in (ROOT / "app/application").rglob("*.py")
    )
    assert "app.interfaces" not in application_sources


def test_one_linear_canonical_migration_chain() -> None:
    revisions = sorted(
        path
        for path in (ROOT / "alembic/versions").glob("*.py")
        if path.name != "__init__.py"
    )
    assert [path.name for path in revisions] == [
        "20260708_0001_agent_phase0.py",
        "20260712_0002_auth_identity.py",
        "20260729_0003_agent_pilot.py",
        "20260809_0004_outbox_primitives.py",
        "20260811_0005_uuid_defaults.py",
        "20260910_0006_agent_reliability.py",
        "20260911_0007_durable_delivery.py",
        "20260924_0008_workbench.py",
        "20260924_0009_workbench_prefs.py",
        "20260925_0010_workbench_relay_identity.py",
        "20260925_0011_workbench_sandbox_leases.py",
        "20260929_0012_workbench_projects.py",
        "20261007_0013_workbench_library.py",
        "20261009_0014_agent_onboarding.py",
        "20261012_0015_tool_approvals.py",
        "20261012_0016_memories.py",
        "20261012_0017_session_archive.py",
        "20261012_0018_settings_three_kinds.py",
        "20261016_0019_knowbot_pins.py",
        "20261017_0020_knowbot_test_runs.py",
        "20261019_0021_test_case_outputs.py",
        "20261023_0022_environment_device.py",
        "20261023_0023_test_run_blocked.py",
        "20261023_0024_task_data.py",
        "20261023_0025_session_data.py",
        "20261025_0026_auth_user_by_subject.py",
        "20261027_0027_data_v4.py",
        "20261028_0028_data_plan_step.py",
        "20261028_0029_test_data_plan.py",
        "20261028_0030_drop_data_v1.py",
        "20261028_0031_incubations.py",
        "20261029_0032_session_origin.py",
        "20261030_0033_task_outputs.py",
        "20261030_0034_output_checks.py",
        "20261102_0035_method_plans.py",
        "20261103_0036_hidden_experts.py",
        "20261104_0038_lookup_lanes.py",
        "20261106_0039_test_project_surface.py",
        "20261113_0040_capabilities.py",
        "20261114_0041_calls.py",
        "20261114_0042_authorizations.py",
        "20261114_0043_formal_methods.py",
        "20261115_0044_direct_method_grants.py",
        "20261115_0045_formal_execution_evidence.py",
        "20261119_0046_skill_files.py",
        "20261120_0047_connection_oauth.py",
        "20261120_0048_call_read_scope.py",
        "20261120_0049_script_metering.py",
        "20261120_0050_incubation_tool_bindings.py",
        "20261121_0051_instruction_cleanup.py",
        "20261121_0052_registry_sources.py",
        "20261121_0053_registry_source_tasks.py",
        "20261121_0054_service_functions.py",
        "20261121_0055_trial_partial_delivery.py",
        "20261122_0056_ordinary_expert_tasks.py",
        "20261122_0057_review_preference.py",
        "20261122_0058_review_decisions.py",
        "20261122_0059_expert_duties.py",
        "20261122_0060_source_withdrawal.py",
        "20261123_0061_task_runtime_wheel.py",
        "20261124_0062_capability_search.py",
        "20261126_0063_safe_capability_vector.py",
        "20261127_0064_drop_retired_review_history.py",
        "20261128_0065_sandbox_registration_origin.py",
        "20261128_0066_trial_artifact_fingerprint.py",
        "20261128_0067_turn_request_lookups.py",
        "20261128_0068_test_folder_scheme.py",
        "20261128_0069_install_release_snapshot.py",
        "20261128_0070_sandbox_revision_and_permission_lookup.py",
        "20261128_0071_script_receipt_retries.py",
        "20261128_0072_task_dossier_layout.py",
        "20261128_0073_directory_pages.py",
        "20261213_0074_agent_command_target.py",
        "20261213_0075_role_model_bindings.py",
        "20261215_0076_identity_binding.py",
        "20261215_0077_runtime_issues.py",
        "20261215_0078_project_creation.py",
        "20261215_0079_activity.py",
        "20261215_0080_commission_history.py",
        "20261215_0081_external_checks.py",
        "20261215_0082_turn_requests.py",
        "20261215_0083_claims_and_stops.py",
        "20261216_0084_issue_evidence.py",
        "20261216_0085_runner_observations.py",
        "20261216_0086_personal_agents.py",
        "20261216_0087_collaboration_rules.py",
        "20261216_0088_special_agents.py",
        "20261216_0089_turn_claims.py",
        "20261216_0090_turn_history.py",
        "20261216_0091_workbench_native_thread.py",
        "20261216_0092_native_grants.py",
        "20261216_0093_pending_dispatch.py",
        "20261216_0094_commission_pause.py",
        "20261216_0095_retire_session_settings.py",
        "20261216_0096_turn_receipt_binding.py",
        "20261216_0097_task_resource_decisions.py",
        "20261216_0098_trial_receipts.py",
        "20261216_0099_read_withdrawals.py",
        "20261216_0100_usage_preferences.py",
        "20261216_0101_resource_returns.py",
        "20261216_0102_retire_market_pins.py",
        "20261217_0103_service_handoff.py",
        "20261217_0104_service_stop.py",
        "20261218_0105_model_connections.py",
        "20261218_0106_role_preferences.py",
        "20261218_0107_preparation_models.py",
        "20261218_0108_service_answers.py",
        "20261218_0109_instruction_rates.py",
        "20261218_0110_commission_budget.py",
        "20261218_0111_usage_outbox.py",
        "20261218_0112_script_holds.py",
        "20261218_0113_duty_budget.py",
        "20261218_0114_program_registration_time.py",
        "20261218_0115_resource_handoffs.py",
        "20261218_0116_skill_discovery.py",
        "20261218_0117_operation_defaults.py",
        "20261218_0118_mcp_intake.py",
        "20261218_0119_mcp_refresh.py",
        "20261218_0120_connection_changes.py",
        "20261218_0121_connection_credentials.py",
        "20261218_0122_connection_setups.py",
        "20261218_0123_oauth_operations.py",
        "20261218_0124_operation_needs.py",
        "20261218_0125_need_handoffs.py",
        "20261218_0126_mcp_contracts.py",
        "20261218_0127_browser_steps.py",
        "20261218_0128_skill_imports.py",
        "20261218_0129_skill_versions.py",
        "20261218_0130_skill_checks.py",
        "20261219_0131_link_actions.py",
        "20261219_0132_operation_labels.py",
        "20261219_0133_bounded_mcp_turns.py",
        "20261220_0134_program_contracts.py",
        "20261220_0135_program_environment_requests.py",
        "20261220_0136_program_environment_review.py",
        "20261220_0137_environment_releases.py",
        "20261220_0138_environment_checks.py",
        "20261220_0139_environment_selections.py",
        "20261220_0140_program_controls.py",
        "20261220_0141_program_interventions.py",
        "20261220_0142_environment_restrictions.py",
        "20261220_0143_program_deletion.py",
        "20261220_0144_withdrawn_program_requests.py",
        "20261220_0145_program_drafts.py",
        "20261220_0146_draft_origins.py",
        "20261220_0147_program_assistance.py",
        "20261220_0148_program_entrypoints.py",
        "20261220_0149_program_trials.py",
        "20261220_0150_draft_trials.py",
        "20261220_0151_workshop_candidates.py",
        "20261221_0152_explanation_permissions.py",
        "20261221_0153_skill_dependency_origin.py",
        "20261221_0154_skill_suggestions.py",
        "20261221_0155_skill_program_requirements.py",
        "20261221_0156_program_inbox.py",
        "20261221_0157_trial_originals.py",
        "20261221_0158_trial_usage.py",
        "20261221_0159_model_budget_turn.py",
        "20261221_0160_program_comparisons.py",
        "20261221_0161_program_recommendations.py",
        "20261221_0162_program_checks.py",
        "20261221_0163_program_defaults.py",
        "20261221_0164_conversation_programs.py",
        "20261221_0165_platform_programs.py",
        "20261221_0166_program_entries.py",
        "20261222_0167_pairing_issue.py",
        "20261230_0168_skill_program_uses.py",
        "20261230_0169_mcp_operation_reviews.py",
        "20261230_0170_billed_usage.py",
        "20261230_0171_resource_search.py",
        "20261230_0172_retire_tool_grants.py",
        "20261230_0173_upstream_capacity.py",
        "20261230_0174_engine_observations.py",
        "20261230_0175_turn_engine.py",
        "20261231_0176_duty_windows.py",
        "20261231_0177_delivery_files.py",
        "20261231_0178_reading_drafts.py",
        "20270101_0179_library_organization.py",
        "20270101_0180_resource_specialties.py",
        "20270101_0181_public_specialties.py",
    ]
    contents = [path.read_text() for path in revisions]
    for path, content in zip(revisions, contents, strict=True):
        assert f'revision = "{path.name[:13]}"' in content.splitlines()
    assert sum("down_revision = None" in content for content in contents) == 1
    for previous, content in zip(revisions[:-1], contents[1:], strict=True):
        assert f'down_revision = "{previous.name[:13]}"' in content.splitlines()


def test_uuid_mixin_has_client_and_database_defaults() -> None:
    from app.infrastructure.models.auth import AuthUser

    identifier = AuthUser.__table__.c.id
    assert identifier.default is not None
    assert identifier.server_default is not None


def test_runtime_image_context_excludes_credentials_and_tests() -> None:
    dockerignore = (ROOT.parent / ".dockerignore").read_text().splitlines()
    assert "app/.env" in dockerignore
    assert "app/.env.*" in dockerignore
    assert "app/tests" in dockerignore


def test_package_version_matches_the_formal_release() -> None:
    """源码版本必须等于正式发布版本 2.0.0。

    2026-08-13 的 Architecture v2 正式发布采用 exact-digest-alias 晋升：
    不重建镜像，给已通过 R7 门禁的 digest 打 `2.0.0` 别名
    （历史 R7 发布清单按 k8s:sunmoonai/docs/legacy-backlog/verification-index.md 查询）。
    本测试钉住源码侧的版本字符串，使 `/api/version` 与该别名一致。

    本测试的前身 `test_candidate_does_not_claim_the_formal_release` 禁止源码写
    `2.0.0`，那是 2026-08-01 重构期的护栏；发布已于 8-13 完成，护栏反向。
    """
    project = (ROOT / "pyproject.toml").read_text()
    assert 'version = "2.0.0"' in project
    assert "dev0" not in project

    # uv.lock 与 pyproject 必须同步，否则 Dockerfile 的 `uv sync --frozen` 会失败
    match = re.search(r'^name = "(.+?)"', project, re.M)
    assert match is not None
    name = match.group(1)
    lock = (ROOT / "uv.lock").read_text()
    assert re.search(rf'name = "{re.escape(name)}"\nversion = "2\.0\.0"\n', lock)

    # 版本只能来自包元数据，不得在代码里硬写
    api = (ROOT / "app/bootstrap/api.py").read_text()
    assert 'version="2.0.0"' not in api
    assert f'version("{name}")' in api
