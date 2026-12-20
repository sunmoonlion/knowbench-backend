"""Pre-retirement evidence. The current application cannot create these records."""

import hashlib
import json

from sqlalchemy import text

from app.application.workbench.ledger import Ledger
from app.domain.workbench.models import HandoverRequest


async def accepted_source(repo, snap, key):
    """Install a pre-retirement snapshot only in the disposable test database."""
    columns = snap.task_columns()
    req = HandoverRequest(
        idempotency_key=key,
        session_id=str(snap.session_id),
        profile_id=columns["pack_source"],
        original_input={
            "source": snap.source.model_dump(mode="json"),
            "approval_digest": columns["pack_digest"],
        },
        budget_limit=snap.budget_limit,
        budget_currency=snap.quote["currency"],
    )
    async with repo.transaction():
        task = await Ledger(repo).handover(
            req.model_copy(update={"profile_id": "DATA_QUERY"}),
            owner_actor_id=str(snap.owner),
            profile_version=snap.version,
        )
        await repo.session.execute(
            text("""
                UPDATE workbench_tasks SET profile_id=:pack_source,
                    request_digest=:request_digest, pack_source=:pack_source,
                    pack_snapshot=CAST(:pack_snapshot AS jsonb), pack_digest=:pack_digest
                WHERE id=:task AND pack_snapshot IS NULL
            """),
            {
                **columns,
                "pack_snapshot": json.dumps(columns["pack_snapshot"]),
                "request_digest": req.digest(),
                "task": task["task_id"],
            },
        )
        return task["task_id"]


async def instruction_row(repo, owner, source_id, version, name, content):
    return (
        (
            await repo.session.execute(
                text("""
        INSERT INTO workbench_registry_sources(owner_actor_id,source_id,version,kind,name,content,digest,registered_at)
        VALUES(:owner,:source,:version,'instruction',:name,:content,:digest,NULL)
        RETURNING source_id,version,kind,name,digest"""),
                {
                    "owner": owner,
                    "source": source_id,
                    "version": version,
                    "name": name,
                    "content": content,
                    "digest": "sha256:" + hashlib.sha256(content.encode()).hexdigest(),
                },
            )
        )
        .mappings()
        .one()
    )
