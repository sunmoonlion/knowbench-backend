"""Use the reviewed connection path in cross-feature regressions."""

from uuid import uuid4

from app.application.workbench.connection_changes import change, preview
from app.domain.workbench.connection_changes import ConnectionChange


async def confirm(svc, owner, asset_id, action, revision):
    result, _ = await preview(svc, owner, asset_id, action)
    assert result.revision == revision
    return await change(
        svc,
        owner,
        asset_id,
        ConnectionChange(
            action=action, revision=revision, basis=result.basis, operation_id=uuid4()
        ),
    )
