from uuid import uuid4

from app.application.workbench.operation_defaults import inspect, save
from app.domain.workbench.operation_defaults import DefaultChange


async def choose_defaults(svc, owner, asset, *, work=None, chat=()):
    current, _, _ = await inspect(svc, owner, asset["id"])
    return await save(
        svc,
        owner,
        asset["id"],
        DefaultChange(
            revision=current.revision,
            asset_revision=current.asset_revision,
            basis=current.basis,
            operation_id=uuid4(),
            chat=list(chat),
            work=list(work)
            if work is not None
            else [op.key for op in current.options if op.available],
        ),
    )
