from copy import deepcopy

from test_capabilities_db import OPERATION, TOOLS, URL

from app.domain.workbench.capabilities import tool_key
from app.domain.workbench.skill_dependencies import SkillOperations
from app.domain.workbench.tool_operations import OperationCatalog

CATALOG = OperationCatalog((OPERATION,))


def account(identity, status="active"):
    return {
        "id": identity,
        "kind": "connection",
        "name": identity,
        "status": status,
        "detail": {
            "url": URL,
            "account_label": identity + "@example.test",
            "tools": deepcopy(TOOLS),
        },
    }


def test_portable_requirements_do_not_bind_accounts_or_select_tools():
    skill = {
        "detail": {
            "tool_requirements": [{"url": URL, "name": "send", "origin": "declared"}]
        }
    }
    assert (
        SkillOperations(CATALOG, []).dependencies(skill)[0]["status"]
        == "connection_required"
    )
    assets = [account("work", "disabled"), account("personal")]
    before = deepcopy(assets)
    index = SkillOperations(CATALOG, assets)
    assert index.dependencies(skill)[0]["status"] == "available"
    assert (
        index.dependencies(skill, [tool_key("work", "send")])[0]["status"]
        == "selection_required"
    )
    result = index.dependencies(skill, [tool_key("personal", "send")])[0]
    assert result["status"] == "selected" and len(result["candidates"]) == 2
    assert assets == before


def test_bound_dependency_never_switches_accounts_on_disconnect():
    skill = {
        "detail": {
            "tool_requirements": [
                dict(url=URL, name="send", connection_id="work", origin="unverified")
            ]
        }
    }
    assets = [account("work", "disconnected"), account("personal")]
    dependency = SkillOperations(CATALOG, assets).dependencies(
        skill, [tool_key("personal", "send")]
    )[0]
    assert dependency["status"] == "connection_inactive"
    assert [c["connection_id"] for c in dependency["candidates"]] == ["work"]
    assert (
        SkillOperations(CATALOG, assets[1:]).dependencies(skill)[0]["status"]
        == "connection_required"
    )


def test_only_reviewed_owned_operations_at_the_current_location_can_match():
    skill = {
        "detail": {
            "tool_requirements": [{"url": URL, "name": "send", "origin": "declared"}]
        }
    }
    altered, held, paired, external, valid = [
        account(name) for name in ("altered", "held", "paired", "external", "valid")
    ]
    altered["detail"]["tools"][0]["inputSchema"]["required"] = []
    held["mcp_sync"] = {"held": ["send"]}
    paired["detail"]["paired"] = {"location": "desktop"}
    external["detail"]["oauth"] = {"protocol": "a2a"}
    invalid = [altered, held, paired, external]
    stale = [tool_key(row["id"], "send") for row in invalid]
    unavailable = SkillOperations(CATALOG, invalid)
    [need] = unavailable.dependencies(skill, stale)
    assert need["status"] == "connection_inactive"
    assert [c["connection_id"] for c in need["candidates"]] == [
        "altered",
        "held",
        "paired",
    ]
    assert {c["status"] for c in need["candidates"]} == {"operation_unavailable"}
    assert unavailable.missing_for_step(skill, stale, frozenset({(URL, "send")}))
    index = SkillOperations(CATALOG, [*invalid, valid])
    assert [a["id"] for a, _ in index.active_tools()] == ["valid"]
    assert index.dependencies(skill, stale)[0]["status"] == "selection_required"
    assert not index.missing_for_step(
        skill, [tool_key(valid["id"], "send")], frozenset({(URL, "send")})
    )


def test_skill_options_disclose_reviewed_input_names_without_payload_or_account():
    from app.domain.workbench.capability_contract import DependencyOption
    from app.domain.workbench.tool_registry import ToolRegistration

    item = account("first")
    tool = item["detail"]["tools"][0]
    schema = tool["inputSchema"]
    schema["properties"].update(
        {
            "subject": {"type": "string", "default": "NOT_SHARED"},
            "receipt_files": {"type": "array", "items": {"type": "string"}},
        }
    )
    [recipient] = OPERATION.resources
    policy = OPERATION.model_copy(
        update={
            "descriptor_digest": ToolRegistration.discover(
                "mcp", URL, tool
            ).descriptor_digest,
            "resources": (
                recipient.model_copy(update={"allowed_values": ("PRIVATE_ADDRESS",)}),
            ),
            "inline_attachments_field": "receipt_files",
        }
    )
    catalog = OperationCatalog((policy,))
    [option] = SkillOperations(
        catalog, [item, deepcopy(item), account("different")]
    ).options()
    view = DependencyOption.model_validate(option).model_dump(mode="json")
    assert view["effect"] == "send" and view["url"] == URL
    assert view["argument_fields"] == ["receipt_files", "subject", "to"]
    assert not view["open_arguments"]
    assert view["resource_fields"] == [{"role": "recipient", "path": ["to"]}]
    assert view["attachment_field"] == "receipt_files"
    for private in (
        "PRIVATE_ADDRESS",
        "NOT_SHARED",
        "first@example.test",
        "allowed_values",
        "inputSchema",
    ):
        assert private not in str(view)
    assert not SkillOperations(catalog, [account("different")]).options()

    schema.pop("additionalProperties")
    open_policy = policy.model_copy(
        update={
            "descriptor_digest": ToolRegistration.discover(
                "mcp", URL, tool
            ).descriptor_digest
        }
    )
    [changed] = SkillOperations(OperationCatalog((open_policy,)), [item]).options()
    assert changed["open_arguments"]


def test_declared_contract_must_match_even_when_a_new_operation_is_reviewed():
    asset = account("work")
    key = tool_key("work", "send")
    index = SkillOperations(CATALOG, [asset])
    [option] = index.options()
    assert option["argument_fields"] == ["to"] and option["effect"] == "send"
    declaration = dict(
        url=URL,
        name="send",
        purpose="Only deliver the final summary",
        descriptor_digest="a" * 64,
        origin="declared",
    )
    skill = {"detail": {"tool_requirements": [declaration]}}
    [need] = index.dependencies(skill, [key])
    assert need["status"] == "connection_inactive"
    assert need["candidates"][0]["status"] == "contract_changed"
    assert index.missing_for_step(skill, [key], frozenset({(URL, "send")}))
    assert not index.missing_for_step(skill, [key], frozenset())
    [outside] = index.dependencies(skill, [key], allowed=frozenset())
    assert outside["status"] == "outside_step" and not outside["candidates"]
    declaration["descriptor_digest"] = option["descriptor_digest"]
    assert index.dependencies(skill, [key])[0]["status"] == "selected"


def test_method_scope_covers_installation_dependencies_without_granting_permissions():
    import pytest
    from pydantic import ValidationError

    from app.domain.workbench.method_capabilities import (
        MethodCapabilities,
        matches_skill,
    )

    need = {"url": URL, "name": "send"}
    requirement = {"name": "notice", "version": "1", "digest": "a" * 64}
    with pytest.raises(ValidationError, match="requirement_id"):
        MethodCapabilities.model_validate({"tools": [need], "skills": [requirement]})
    binding = {**need, "requirement_id": "deliver-notice"}
    implicit = MethodCapabilities.model_validate(
        {"tools": [binding], "skills": [requirement]}
    )
    assert implicit.model_dump(mode="json")["skills"] == [requirement]
    with pytest.raises(ValidationError, match="method tool scope"):
        MethodCapabilities.model_validate(
            {"tools": [], "skills": [{**requirement, "required_tools": [need]}]}
        )
    scope = MethodCapabilities.model_validate(
        {"tools": [binding], "skills": [{**requirement, "required_tools": [need]}]}
    )
    skill = {
        "name": "notice",
        "detail": {"version": "1", "digest": "a" * 64, "tool_requirements": [need]},
    }
    assert matches_skill(scope, skill)
    skill["detail"]["tool_requirements"].append({"url": URL, "name": "delete"})
    assert not matches_skill(scope, skill)
    assert not matches_skill(implicit, skill)
    # A separately described, conditional operation is outside this step.
    skill["detail"]["tool_requirements"][1]["purpose"] = "Only when asked to delete"
    assert matches_skill(scope, skill) and matches_skill(implicit, skill)
    skill["detail"]["tool_requirements"].pop(0)
    assert not matches_skill(scope, skill)
    assert matches_skill(implicit, skill)
