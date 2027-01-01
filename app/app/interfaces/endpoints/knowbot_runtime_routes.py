"""作为运行方的内部接口：跑分身测试（SDD 0027 §3.4，契约 knowbot-test-run/v1）与跑孵化的
一轮（专家孵化方案第八节，契约 knowbot-incubation/v1）。

只接受 knowlab 的服务身份：测试是关系 testrun（`knowbench:testrun`），孵化是关系 incubate
（`knowbench:incubate`），两种身份各管各的接口，身份先于数据库会话核。入口统一在
`/api/internal/v1/knowbot-runtime`（traefik service-access 的内部入口）。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.classification_replica import Replica
from app.application.errors.exceptions import AppException
from app.application.workbench.formal_methods import FormalMethods
from app.application.workbench.formal_test_runs import FormalExecutions
from app.application.workbench.incubations import IncubationService
from app.application.workbench.test_execution import execution_view
from app.application.workbench.test_runs import KnowbotTestService
from app.bootstrap.workbench import (
    capability_service,
    incubation_service,
    knowmart_summoner,
    reviewer_choices,
    test_run_service,
)
from app.domain.workbench.ai_roles import DEFAULT_MODEL
from app.domain.workbench.errors import WorkbenchError
from app.domain.workbench.formal_method_admission_generated import (
    FormalMethodValidationRequest,
    FrozenFormalMethod,
)
from app.domain.workbench.formal_method_execution_generated import (
    FormalExecutionDecision,
    FormalMethodExecutionRequest,
    PrepareBranchReview,
    ReceiveBranch,
    TrialModelReview,
)
from app.domain.workbench.formal_method_generated import MethodRef, Strict
from app.domain.workbench.incubations import INCUBATION_ID, IncubationRequest
from app.domain.workbench.method_capabilities import SampleQuery
from app.domain.workbench.method_search import DirectoryBrowse, IncubationQuery
from app.domain.workbench.resource_catalog import ResourceCriteria
from app.domain.workbench.review_routes import (
    ReviewRoutePreview,
    ReviewRouteQuery,
    RouteKey,
    preview_routes,
)
from app.domain.workbench.test_runs import (
    CASE_ID,
    RUN_ID,
    Answers,
    RunRequest,
    TrialPermissionDecision,
)
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.external.model_rates import model_prices
from app.infrastructure.security.relation_auth import (
    ServiceCaller,
    require_incubate_service,
    require_method_delivery_service,
    require_testrun_service,
)
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.workbench.repository import WorkbenchRepository
from app.interfaces.endpoints.commands_wakeup import publish_commands_wakeup
from app.interfaces.http.internal.host_guard import internal_host_only
from core.config import get_settings

NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter(
    prefix="/internal/v1/knowbot-runtime",
    tags=["Knowbot runtime"],
    dependencies=[Depends(internal_host_only)],  # 公网地址来的当没有（审读第 1 条）
)
Caller = Annotated[ServiceCaller, Depends(require_testrun_service)]
RunId = Annotated[str, Path(pattern=RUN_ID)]
CaseId = Annotated[str, Path(pattern=CASE_ID)]


def service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> KnowbotTestService:
    return test_run_service(session)


Service = Annotated[KnowbotTestService, Depends(service)]
IncubationCaller = Annotated[ServiceCaller, Depends(require_incubate_service)]
IncubationId = Annotated[str, Path(pattern=INCUBATION_ID)]


def incubations(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> IncubationService:
    return incubation_service(session)


Incubations = Annotated[IncubationService, Depends(incubations)]


def formal_methods(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FormalMethods:
    repo = WorkbenchRepository(session)
    return FormalMethods(
        repo,
        market=knowmart_summoner(),
        operations=repo.default_catalog,
        script_tariff=get_settings().workbench_script_tariff,
        source_licenses=get_settings().workbench_source_licenses,
        business_reviews=get_settings().workbench_business_coverage_reviews,
        review_policy=reviewer_choices(),
    )


FormalService = Annotated[FormalMethods, Depends(formal_methods)]


def formal_caller(caller: Caller) -> ServiceCaller:
    if caller.caller != "knowlab":
        raise AppException(
            code="formal_method_caller_denied",
            status_code=403,
            msg="Formal method author authority is required",
        )
    return caller


FormalCaller = Annotated[ServiceCaller, Depends(formal_caller)]


def formal_executions(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FormalExecutions:
    repo = WorkbenchRepository(session)
    capabilities = capability_service(repo)
    return FormalExecutions(
        repo, capabilities, instruction_service=capabilities.instruction_service
    )


FormalExecutionService = Annotated[FormalExecutions, Depends(formal_executions)]


class DeliverySelection(Strict):
    owner_subject: str = Field(min_length=1, max_length=512)
    reference: MethodRef
    skill: MethodRef | None = None


class SharedToolBinding(Strict):
    subject: str = Field(min_length=1, max_length=512)
    reference: MethodRef
    asset_id: UUID
    revision: int = Field(ge=1, strict=True)


@router.post("/formal-review-route-preview", response_model=ReviewRoutePreview)
async def formal_review_route_preview(_: FormalCaller, body: ReviewRouteQuery):
    settings = get_settings()
    default = RouteKey(
        provider=settings.workbench_sandbox_model_provider or DEFAULT_MODEL.provider,
        model=settings.workbench_sandbox_model or DEFAULT_MODEL.model,
    )
    result = preview_routes(
        body,
        settings.workbench_review_routes,
        default,
        await model_prices(),
    )
    return _out(result.model_dump(mode="json"))


@router.put("/incubation-tool-binding")
async def select_incubation_tool_binding(
    _: FormalCaller, body: SharedToolBinding, svc: FormalService
):
    try:
        return _out(
            await svc.choose_incubation_asset(
                body.subject, body.reference, body.asset_id, body.revision
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/users/{subject}/method-skill-center/browse/{scene}")
async def browse_incubation_methods(
    _: FormalCaller,
    subject: str,
    scene: Literal["owned", "shared"],
    body: DirectoryBrowse,
    svc: FormalService,
):
    from app.application.workbench.directory_browse import browse

    try:
        return _out(jsonable_encoder(await browse(svc.registry, subject, scene, body)))
    except WorkbenchError as exc:
        raise _http(exc) from exc


class SharedToolsQuery(IncubationQuery):
    subject: str = Field(min_length=1, max_length=512)
    reference: MethodRef | None = None
    after: UUID | None = None
    limit: int = Field(default=30, strict=True, ge=1, le=100)


@router.post("/incubation-tool-versions")
async def incubation_tool_versions(
    _: FormalCaller, body: SharedToolsQuery, svc: FormalService
):
    try:
        return _out(
            await svc.shared_tools(
                body.subject,
                reference=body.reference,
                after=str(body.after) if body.after else None,
                limit=body.limit,
                declaration=body.declaration,
                goal=body.goal,
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-self-review")
async def formal_self_review(
    _: FormalCaller,
    subject: Annotated[str, Query(min_length=1, max_length=512)],
    reference: MethodRef,
    svc: FormalService,
):
    try:
        return _out(await svc.self_review_outputs(subject, reference))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/users/{subject}/formal-method-delivery-check")
async def author_delivery_check(
    _: FormalCaller, subject: str, reference: MethodRef, svc: FormalService
):
    try:
        return _out(await svc.delivery(subject, reference, market=False))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-delivery")
async def market_delivery(
    _: Annotated[ServiceCaller, Depends(require_method_delivery_service)],
    body: DeliverySelection,
    svc: FormalService,
    include_kind: bool = False,
):
    try:
        return _out(
            await svc.delivery(
                body.owner_subject,
                body.reference,
                market=True,
                skill=body.skill,
                include_kind=include_kind,
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-executions/model-review")
async def formal_trial_models(
    caller: FormalCaller, body: TrialModelReview, svc: FormalExecutionService
):
    """KnowLab prices the current author draft without starting or registering a run."""
    try:
        return _out(
            (await svc.preview_models(body, caller=caller.caller)).model_dump(
                mode="json"
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-executions")
async def submit_formal_execution(
    caller: FormalCaller,
    body: FormalMethodExecutionRequest,
    svc: FormalExecutionService,
):
    try:
        return _out(await svc.accept(body, caller=caller.caller), status_code=202)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/formal-method-executions/{run_id}")
async def formal_execution(
    caller: FormalCaller, run_id: UUID, owner_subject: str, svc: FormalExecutionService
):
    try:
        return _out(await svc.status(owner_subject, str(run_id), caller=caller.caller))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-executions/{run_id}/cancel")
async def cancel_formal_execution(
    caller: FormalCaller, run_id: UUID, owner_subject: str, svc: FormalExecutionService
):
    try:
        return _out(await svc.cancel(owner_subject, str(run_id), caller=caller.caller))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-executions/{run_id}/step-deliveries")
async def receive_trial_branch(
    caller: FormalCaller,
    run_id: UUID,
    owner_subject: str,
    body: ReceiveBranch,
    svc: FormalExecutionService,
):
    try:
        return _out(
            await svc.receive_branch(
                owner_subject, str(run_id), body, caller=caller.caller
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-executions/{run_id}/branch-review")
async def prepare_trial_review(
    caller: FormalCaller,
    run_id: UUID,
    owner_subject: str,
    body: PrepareBranchReview,
    svc: FormalExecutionService,
):
    try:
        return _out(
            await svc.receive_branch(
                owner_subject, str(run_id), body, caller=caller.caller
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-executions/{run_id}/actions/{call_id}")
async def decide_formal_execution(
    caller: FormalCaller,
    run_id: UUID,
    call_id: UUID,
    body: FormalExecutionDecision,
    svc: FormalExecutionService,
):
    try:
        return _out(
            await svc.decide(
                body.owner_subject,
                str(run_id),
                str(call_id),
                body,
                caller=caller.caller,
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/users/{subject}/method-skill-center/incubation-methods")
async def method_skill_center_incubation_methods(
    _: FormalCaller,
    subject: str,
    svc: FormalService,
    body: IncubationQuery,
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    all_versions: bool = False,
):
    try:
        return _out(
            {
                "items": jsonable_encoder(
                    await svc.registry.author_versions(
                        subject,
                        limit,
                        offset,
                        all_versions=all_versions,
                        declaration=body.declaration,
                        references=body.references,
                        goal=body.goal,
                    )
                )
            }
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/planning-capabilities")
async def planning_capabilities(
    _: FormalCaller, session: Annotated[AsyncSession, Depends(get_db_session)]
):
    from app.bootstrap.workbench import find_expert_service
    from app.domain.workbench.planning_capabilities import capabilities

    return _out(capabilities(find_expert_service(session)))


@router.post("/users/{subject}/formal-method-sources")
async def formal_sources(
    request: Request,
    _: FormalCaller,
    subject: str,
    svc: FormalService,
    body: ResourceCriteria,
    client: Replica | None = Depends(classification_client),
) -> JSONResponse:
    """KnowLab compares eligible references and rechecks the chosen definition on save."""
    if request.query_params:
        raise HTTPException(400, "unexpected_query_parameters")
    try:
        return _out(await svc.sources(subject, body.classification, client))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/users/{subject}/formal-method-sources/operations/{reference}")
async def formal_operation_interface(
    _: FormalCaller,
    subject: str,
    reference: Annotated[str, Path(pattern=r"^sha256:[a-f0-9]{64}$")],
    svc: FormalService,
):
    """KnowLab previews and rechecks one licensed operation before saving a draft."""
    try:
        operation = await svc.registry.operation_interface(subject, reference)
        return _out(operation.model_dump(mode="json"))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/users/{subject}/formal-method-sources/program-samples")
async def formal_program_samples(
    _: FormalCaller,
    subject: str,
    query: Annotated[SampleQuery, Query()],
    svc: FormalService,
):
    """Tool step ③ compares the bound and proposed versions without trial bodies."""
    try:
        comparison = await svc.registry.program_samples(subject, query)
        return _out(comparison.model_dump(mode="json"))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/users/{subject}/formal-method-sources/programs/{source_id}/{version}")
async def formal_program_interface(
    _: FormalCaller,
    subject: str,
    source_id: UUID,
    version: Annotated[int, Path(ge=1, le=2147483647)],
    digest: Annotated[str, Query(pattern=r"^sha256:[a-f0-9]{64}$")],
    svc: FormalService,
    entry: Annotated[str, Query(min_length=1, max_length=200)],
):
    """KnowLab tool editor rechecks the selected version and entry on select and save."""
    try:
        program = await svc.registry.program_interface(
            subject, source_id, version, digest, entry
        )
        return _out(program.model_dump(mode="json"))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-validations")
async def submit_formal_validation(
    caller: FormalCaller, body: FormalMethodValidationRequest, svc: FormalService
):
    try:
        return _out(await svc.validate(body, caller=caller.caller), status_code=202)
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/formal-method-validations")
async def program_checks(
    _: FormalCaller,
    svc: FormalService,
    owner_subject: str,
    request_id: UUID,
    method_id: UUID,
    workdraft_id: UUID,
    after: UUID | None = None,
):
    """KnowLab step ④ lists this tool draft's original program checks."""
    from app.application.workbench.program_checks import program_checks as history

    try:
        return _out(
            await history(
                svc, owner_subject, request_id, method_id, workdraft_id, after
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/formal-method-validations/{run_id}")
async def formal_validation(
    caller: FormalCaller, run_id: UUID, owner_subject: str, svc: FormalService
):
    try:
        return _out(
            await svc.validation(owner_subject, str(run_id), caller=caller.caller)
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/formal-method-registrations")
async def register_formal_method(
    caller: FormalCaller, body: FrozenFormalMethod, svc: FormalService
):
    try:
        return _out(await svc.register(body, caller=caller.caller))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/formal-method-registrations/{method_id}/versions/{version}")
async def formal_registration(
    caller: FormalCaller,
    method_id: UUID,
    version: Annotated[int, Path(ge=1)],
    owner_subject: str,
    svc: FormalService,
):
    try:
        return _out(
            await svc.registration(
                owner_subject, str(method_id), version, caller=caller.caller
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


def _http(exc: WorkbenchError) -> AppException:
    return AppException(code=exc.code, status_code=exc.http_status, msg=exc.message)


def _out(body: Mapping[str, object], status_code: int = 200) -> JSONResponse:
    return JSONResponse(content=body, status_code=status_code, headers=NO_STORE)


@router.post("/test-runs")
async def submit(caller: Caller, body: dict[str, Any], svc: Service) -> JSONResponse:
    """受理一次测试：同一个 run_id 内容相同回原状态，不同则 409。"""
    try:
        request = RunRequest.model_validate(body)
    except ValidationError as exc:
        raise AppException(
            code="test_run_invalid", status_code=422, msg="unsupported test-run request"
        ) from exc
    try:
        result = await svc.accept(request, caller=caller.caller)
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return _out(result, status_code=202)


@router.get("/test-runs/{run_id}")
async def status(_: Caller, svc: Service, run_id: RunId) -> JSONResponse:
    try:
        return _out(await svc.status(run_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/test-runs/{run_id}/cases/{case_id}/outputs")
async def outputs(
    _: Caller, svc: Service, run_id: RunId, case_id: CaseId
) -> JSONResponse:
    """一条用例跑完时取好的成稿与各步交回物（SDD 0037）；还没有就 404。"""
    try:
        return _out(await svc.outputs(run_id, case_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/test-runs/{run_id}/execution")
async def execution(
    _: Caller,
    svc: Service,
    run_id: RunId,
    owner_subject: Annotated[str, Query(min_length=1, max_length=512)],
    case_id: Annotated[str | None, Query(pattern=CASE_ID)] = None,
) -> JSONResponse:
    """knowlab authorizes the viewer; runtime also checks owner/run/case binding."""
    try:
        return _out(
            jsonable_encoder(
                await execution_view(
                    svc.repo, run_id, owner_subject=owner_subject, case_id=case_id
                )
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.get("/test-runs/{run_id}/permissions/{interaction_id}")
async def trial_permission(
    caller: Caller,
    run_id: RunId,
    interaction_id: UUID,
    owner_subject: str,
    svc: Service,
):
    """KnowLab retrieves the author's original permission or its saved receipt."""
    try:
        return _out(
            await svc.permission(
                run_id, str(interaction_id), owner_subject, caller=caller.caller
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/test-runs/{run_id}/permissions/{interaction_id}")
async def decide_trial_permission(
    caller: Caller,
    run_id: RunId,
    interaction_id: UUID,
    body: TrialPermissionDecision,
    svc: Service,
):
    """Only the author's trial screen may answer the exact native request."""
    try:
        return _out(
            await svc.permission(
                run_id,
                str(interaction_id),
                body.owner_subject,
                caller=caller.caller,
                decision=body,
            )
        )
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/test-runs/{run_id}/answers")
async def answer(
    _: Caller, body: dict[str, Any], svc: Service, run_id: RunId
) -> JSONResponse:
    """回答待回答的问题：同一个问题重复回答，内容相同回原状态，不同则 409。"""
    try:
        answers = Answers.model_validate(body)
    except ValidationError as exc:
        raise AppException(
            code="test_answers_invalid", status_code=422, msg="not knowbot-test-run/v1"
        ) from exc
    try:
        return _out(await svc.answer(run_id, answers))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/test-runs/{run_id}/cancel")
async def cancel(_: Caller, svc: Service, run_id: RunId) -> JSONResponse:
    """停下这次测试（10-30 加：作者撤回交付、平台审成不过时停平台重跑）：在跑的用例委托
    停下、授权交还、记成取消；已经结束的回原状态。回 RunResultV1。"""
    try:
        result = await svc.cancel(run_id)
    except WorkbenchError as exc:
        raise _http(exc) from exc
    # 叫醒 runner 去中断作者电脑上在跑的那一轮（同网页上停委托）
    await publish_commands_wakeup()
    return _out(result)


@router.get("/users/{subject}/computers")
async def computers(
    _: Caller,
    svc: Service,
    subject: Annotated[str, Path(pattern=r"^[A-Za-z0-9._:@-]{1,512}$")],
) -> JSONResponse:
    """用户接入过的电脑（SDD 0046 第三节「怎么选电脑」）：knowlab 列给他选，在哪台跑自己的测试。"""
    return _out({"computers": await svc.computers(subject)})


@router.get("/users/{subject}/readiness")
async def readiness(
    _: Caller,
    svc: Service,
    subject: Annotated[str, Path(pattern=r"^[A-Za-z0-9._:@-]{1,512}$")],
) -> JSONResponse:
    """用户填了能用的模型 key 没有（SDD 0046 第三节「没填不能发起」）：knowlab 发起测试、
    孵化前先问，没填就在页面上拦，不等跑起来才停在「没有沙箱」。"""
    return _out(await svc.readiness(subject))


@router.post("/incubations")
async def submit_incubation(
    caller: IncubationCaller, body: dict[str, Any], svc: Incubations
) -> JSONResponse:
    """受理孵化的一轮：同一个 incubation_id 内容相同回原状态，不同则 409。"""
    try:
        request = IncubationRequest.model_validate(body)
    except ValidationError as exc:
        raise AppException(
            code="incubation_invalid",
            status_code=422,
            msg="not knowbot-incubation/v1",
        ) from exc
    try:
        result = await svc.accept(request, caller=caller.caller)
    except WorkbenchError as exc:
        raise _http(exc) from exc
    return _out(result, status_code=202)


@router.get("/incubations/{incubation_id}")
async def incubation_status(
    _: IncubationCaller, svc: Incubations, incubation_id: IncubationId
) -> JSONResponse:
    try:
        return _out(await svc.status(incubation_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc


@router.post("/incubations/{incubation_id}/cancel")
async def cancel_incubation(
    _: IncubationCaller, svc: Incubations, incubation_id: IncubationId
) -> JSONResponse:
    """取消：在跑的委托停下；已经结束的回原状态。"""
    try:
        return _out(await svc.cancel(incubation_id))
    except WorkbenchError as exc:
        raise _http(exc) from exc
