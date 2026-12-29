"""Submit only proofs returned by the conversation for the requested operations."""


def selected_proofs(view, *keys):
    proofs = {
        tool["key"]: tool["selection_proof"]
        for account in view["operation_accounts"]
        for tool in account["tools"]
        if tool["selection_proof"]
    }
    return {key: proofs[key] for key in keys}


async def prepare_package_script(svc, owner, sid, asset):
    from app.domain.workbench.message_resources import MessageResources

    selected = await svc.repo.capability_selection(owner, sid)
    resources = MessageResources(
        mode="only",
        revision=selected["revision"],
        refs=("skill:" + asset["id"], "script:" + asset["id"]),
    )
    from tool_invocation_support import read_skill

    prepared = await svc.turns.prepare(owner, sid, binding=resources.bind(selected))
    token = prepared["config"]["mcp_servers.sunmoon_capabilities"]["http_headers"][
        "Authorization"
    ].removeprefix("Bearer ")
    await read_skill(svc, sid, token, {"skill_id": asset["id"], "path": "SKILL.md"})
    return prepared
