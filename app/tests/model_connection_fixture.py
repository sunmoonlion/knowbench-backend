"""Exercise the same credential write as the owner settings page."""

from uuid import UUID, uuid4

from cryptography.fernet import Fernet

from app.domain.workbench.model_connections import CreateConnection, Revision


async def register_model(
    repo,
    *,
    owner_actor_id,
    provider,
    model_names,
    sandbox_id,
    base_url=None,
    cipher=None,
    secret="fixture-model-key",
):
    cmd = CreateConnection.model_validate(
        dict(
            operation=uuid4(),
            connection_name="fixture",
            provider=provider,
            sandbox_id=sandbox_id,
            model_names=model_names,
            base_url=base_url,
            api_key=secret,
        )
    )
    result = await repo.change_connection(
        owner_actor_id, cmd, cipher=cipher or Fernet(Fernet.generate_key())
    )
    return dict(
        id=str(result["id"]),
        sandbox_id=sandbox_id,
        provider=provider,
        base_url=base_url,
    )


async def disable_model(repo, owner, credential):
    key = UUID(str(credential))
    impact = await repo.connection_impact(owner, key)
    return await repo.change_connection(
        owner,
        Revision(operation=uuid4(), revision=impact["revision"], basis=impact["basis"]),
        key=key,
    )


def preference_request(view, **change):
    return dict(
        revision=view["revision"], basis=view["basis"], operation=str(uuid4()), **change
    )


async def set_roles(repo, owner, *, approval_policy=None, role_bindings=None):
    current = await repo.get_prefs(owner)
    roles = dict(current["role_bindings"])
    reviewer = current["reviewer"]
    for role, value in (role_bindings or {}).items():
        if role == "reviewer":
            reviewer = value
        elif value is None:
            roles.pop(role, None)
        else:
            roles[role] = value
    await repo.record_preferences(
        owner,
        operation=uuid4(),
        expected_revision=current["revision"],
        policy=approval_policy or current["approval_policy"],
        bindings=roles,
        reviewer=reviewer,
    )


async def set_reviewer(repo, owner, pin):
    await set_roles(repo, owner, role_bindings={"reviewer": pin})
