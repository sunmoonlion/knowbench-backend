"""Set up internal runner tasks without exposing a browser delegation service."""

from datetime import UTC, datetime
from uuid import uuid4

from app.application.workbench.catalog import PinnedTestCatalog
from app.application.workbench.ledger import Ledger
from app.application.workbench.session_service import SessionService
from app.domain.edition_request import Reviewed
from app.domain.workbench import knowbots
from app.domain.workbench.data_plan import plan
from app.domain.workbench.models import HandoverRequest
from app.domain.workbench.test_runs import trial_profile_id


class StoredDataCatalog:
    """Synthetic stored user-task row for scope and data-page tests only."""

    def __init__(self, doc, expert_id):
        snapshot = trial_snapshot(doc, expert_id)
        self.pack = snapshot.pack
        self.columns = snapshot.task_columns() | {"pack_source": "knowmart"}

    def task_columns(self):
        return self.columns


def trial_snapshot(doc, expert_id="00000000-0000-0000-0000-000000000000"):
    catalog = knowbots.catalog_from_manifest(
        doc,
        knowbot_id=expert_id,
        version=str(doc["version"]),
    )
    return PinnedTestCatalog(catalog, knowbots.manifest_digest(doc))


async def seed_task(
    repo,
    *,
    owner_actor_id,
    project_id,
    question,
    idempotency_key,
    profile_id="FIN_REVIEW",
    budget_limit=None,
    session_id=None,
    snapshot=None,
    resolution=None,
    pins=None,
    drive=True,
):
    async with repo.transaction():
        if session_id is None:
            started = await SessionService(repo).start(
                owner_actor_id=owner_actor_id,
                kind="expert",
                project_id=project_id,
                title=question[:40],
            )
            session_id = started["session_id"]
        request = HandoverRequest(
            session_id=str(session_id),
            profile_id=profile_id,
            original_input={"text": question},
            budget_limit=budget_limit,
            idempotency_key=idempotency_key,
        )
        made = await Ledger(repo).handover(
            request,
            owner_actor_id=owner_actor_id,
            snapshot=snapshot,
            resolution=resolution,
            pins=pins,
        )
        if drive and made["created"] and not made.get("queued_behind"):
            talk = await repo.get_session(session_id)
            await repo.enqueue_command(
                session_id=session_id,
                sandbox_id=str(talk["sandbox_id"]),
                kind="task.drive",
                payload={"task_id": made["task_id"]},
            )
        return {**made, "session_id": str(session_id), "project_id": str(project_id)}


async def seed_data_trial(
    repo, *, owner, project, question, key, doc, kb, expert_id, user_task=False
):
    """Start tests of the planning phase with synthetic resolution and grant evidence."""
    ref = f"knowbench:run:{uuid4()}"
    params = {"task_date": datetime.now(UTC).date().isoformat()}
    consumer = f"expert:{expert_id}@1"
    resolved = await kb.resolve(
        "user-token", consumer=consumer, needs=[], params=params, task_ref=ref
    )
    resolution = dict(
        resolution_id=resolved["resolution_id"],
        revision=resolved["revision"],
        consumer=consumer,
        params=params,
        grant_ref=ref,
        picks={},
        dropped=[],
        status="planning",
        detail={},
    )
    bound = plan({"items": []}, [], knowbots.frozen_bindings(doc, knowbot_id=expert_id))
    pins = []
    if bound.pins:
        grant = await kb.run_grant(
            "user-token",
            reviewed=Reviewed.model_validate(
                {
                    "resolution_id": resolved["resolution_id"],
                    "revision": resolved["revision"],
                }
            ),
            ref=ref,
            items=bound.grant_items,
            ttl_seconds=3600,
        )
        pins = [
            dict(pin, grant_kind="delegation", grant_id=grant["grant_id"])
            for pin in bound.pins
        ]
    return await seed_task(
        repo,
        owner_actor_id=owner,
        project_id=project,
        question=question,
        idempotency_key=key,
        profile_id=trial_profile_id(key),
        snapshot=StoredDataCatalog(doc, expert_id)
        if user_task
        else trial_snapshot(doc),
        resolution=resolution,
        pins=pins,
    )


async def task_in_session(
    db, owner, sid, key, question="毛利率", profile="DATA_QUERY", limit="2"
):
    from app.infrastructure.workbench.repository import WorkbenchRepository

    async with db() as session:
        return await seed_task(
            WorkbenchRepository(session),
            owner_actor_id=owner,
            project_id=None,
            session_id=sid,
            profile_id=profile,
            question=question,
            idempotency_key=key,
            budget_limit=limit,
        )
