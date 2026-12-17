"""The service application review rechecks the saved item under the owner's identity."""

from hashlib import sha256
from uuid import UUID

from fastapi import APIRouter, Depends

from app.application.dto.center_followup import Followup
from app.application.dto.topic_contract import Kind
from app.application.dto.visit_snapshot import Visitor
from app.application.errors.exceptions import NotFoundError
from app.infrastructure.repositories.visit_position import linked_position
from app.interfaces.http.internal.center_owner import OwnerBinding
from app.interfaces.http.internal.host_guard import internal_host_only

router = APIRouter(
    prefix="/internal/v1/center/followup", dependencies=[Depends(internal_host_only)]
)


@router.get("/{kind}/{key}")
async def check_link(kind: Kind, key: UUID, user: OwnerBinding) -> Followup:
    if not user:
        raise NotFoundError()
    current = await linked_position(
        Visitor(user.id, user.issuer, user.subject), kind, key
    )
    if not current.item or current.item.kind != kind or current.item.key != key:
        raise NotFoundError()
    return Followup(
        kind=kind, key=key, revision=sha256(current.revision.encode()).hexdigest()
    )
