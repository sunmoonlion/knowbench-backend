"""Read a real model preview before accepting a test turn."""

from uuid import uuid4

from model_connection_fixture import register_model

from app.application.workbench.turn_models import TurnChoice
from app.domain.workbench.turn_budget import TurnBudget


async def turn_preview(http, *, session=None, kind=None, project=None):
    params = {"session_id": session} if session else {"kind": kind}
    if project:
        params["project_id"] = project
    response = await http.get("/api/workbench/turn-models", params=params)
    assert response.status_code == 200, response.text
    return {
        "basis": response.json()["basis"],
        "selected": None,
        "platform_budget": {
            "scene": response.json()["budget_scene"],
            "currency": "CNY",
            "limit": "0.10",
        },
    }


async def turn_body(http, session, question, request=None):
    return dict(
        text=question,
        resources={"mode": "session"},
        request_id=request or str(uuid4()),
        model_choice=await turn_preview(http, session=session),
    )


async def default_choice(service, owner, session_id, *, kind=None, project_id=None):
    preview = await service.preview_turn_models(
        owner, session_id=session_id, kind=kind, project_id=project_id
    )
    return TurnChoice(
        basis=preview["basis"],
        selected=None,
        platform_budget=TurnBudget(
            scene=preview["budget_scene"], currency="CNY", limit="0.10"
        ),
    )


async def platform_turn(service, session_id, owner, text, request_id, **kwargs):
    choice = await default_choice(
        service,
        owner,
        session_id,
        kind=kwargs.get("first_kind"),
        project_id=kwargs.get("project_id"),
    )
    if session_id and "resources" not in kwargs:
        from app.domain.workbench.message_resources import MessageResources

        picked = await service.repo.capability_selection(owner, session_id)
        kwargs["resources"] = MessageResources(
            mode="session", revision=picked["revision"]
        )
    return await service.accept_user_turn(
        session_id, owner, text, request_id, model_choice=choice, **kwargs
    )


async def deployment_credential(repo, owner):
    current = await repo.list_credentials(owner)
    if current:
        assert len(current) == 1 and current[0]["status"] == "active"
        return str(current[0]["id"])
    row = await register_model(
        repo,
        owner_actor_id=owner,
        sandbox_id=None,
        provider="kimi",
        model_names=["kimi-k3"],
    )
    return row["id"]
