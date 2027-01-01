"""Read a material at its original work and carry only owner decisions to KnowBase."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request

from app.application.errors.exceptions import AppException
from app.application.workbench.capabilities import Capabilities
from app.application.workbench.material_uses import (
    MaterialSource,
    material_use,
    withdraw_item,
    withdraw_method,
)
from app.bootstrap.workbench import knowbase_v2
from app.domain.security import Principal
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.material_uses import (
    MaterialUse,
    MaterialWithdrawal,
    MethodReceipt,
    RunUse,
)
from app.infrastructure.external.knowbase_client import KnowbaseRefused
from app.interfaces.endpoints.capability_dependencies import (
    method_read_service,
    service,
)
from app.interfaces.endpoints.workbench_routes import _actor, _http
from app.interfaces.http.middleware.auth import (
    get_web_current_user,
    get_web_knowbase_token_provider,
)

router = APIRouter(prefix="/workbench")
_ITEM = "/material-uses/{grant_id}/{material_id}/{version_no}"
Owner = Annotated[Principal, Depends(get_web_current_user)]
Issuer = Annotated[
    Callable[[], Awaitable[str]], Depends(get_web_knowbase_token_provider)
]
Source = Annotated[MaterialSource, Depends(knowbase_v2)]
Version = Annotated[int, Path(ge=1, le=2147483647)]
Web = Annotated[Capabilities, Depends(service)]


@contextmanager
def _request(request: Request) -> Iterator[None]:
    query = request.query_params.multi_items()
    if query and (
        request.method != "GET" or len(query) != 1 or query[0][0] != "method_call_id"
    ):
        raise AppException(
            status_code=422,
            code="material_target_invalid",
            msg="Unexpected material selection",
        )
    try:
        yield
    except KnowbaseRefused as exc:
        raise AppException(
            status_code=exc.status, code=exc.code, msg="Check the original material use"
        ) from exc
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get(_ITEM)
async def use_receipt(
    request: Request,
    grant_id: UUID,
    material_id: UUID,
    version_no: Version,
    user: Owner,
    token: Issuer,
    client: Source,
    svc: Web,
    method_call_id: UUID | None = None,
) -> MaterialUse:
    with _request(request):
        return await material_use(
            svc.repo,
            _actor(user),
            client,
            await token(),
            grant_id,
            material_id,
            version_no,
            method_call_id,
        )


@router.post(_ITEM + "/withdraw")
async def withdraw_signed_item(
    request: Request,
    grant_id: UUID,
    material_id: UUID,
    version_no: Version,
    body: MaterialWithdrawal,
    user: Owner,
    token: Issuer,
    client: Source,
    svc: Web,
) -> RunUse:
    with _request(request):
        return await withdraw_item(
            svc.repo,
            _actor(user),
            client,
            await token(),
            grant_id,
            material_id,
            version_no,
            body,
        )


@router.post("/knowbase-method-reads/{grant_id}/{method_call_id}/withdraw")
async def revoke_knowbase_read(
    request: Request,
    grant_id: UUID,
    method_call_id: UUID,
    body: MaterialWithdrawal,
    user: Owner,
    token: Issuer,
    client: Source,
    svc: Capabilities = Depends(method_read_service),
) -> MethodReceipt:
    with _request(request):
        return await withdraw_method(
            svc.repo,
            _actor(user),
            client,
            await token(),
            grant_id,
            method_call_id,
            body,
        )
