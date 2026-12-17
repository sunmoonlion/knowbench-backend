"""工作台按本人确认向市场发布需求或向工坊提交孵化申请。

需求使用 knowmart:demand，孵化申请使用 knowlab:incubation-request。
正式方法与资格核验由 knowmart_client 负责。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from app.application.errors.exceptions import BadGatewayError, ServiceUnavailableError
from app.domain.workbench.errors import WorkbenchError
from app.infrastructure.external.service_client import ServiceClient, service_relation


class AiSummonUnavailable(WorkbenchError):
    """那一头没配、连不上或答得不对。"""

    code = "ai_summon_unavailable"
    http_status = 503


class _Relation:
    def __init__(
        self,
        target: str,
        relation: str,
        environ: Mapping[str, str] | None = None,
        **client_options: Any,
    ) -> None:
        self._target, self._relation = target, relation
        self._environ = environ
        self._options = client_options
        self._client: ServiceClient | None = None

    def configured(self) -> bool:
        return service_relation(self._target, self._relation, self._environ) is not None

    def _connect(self) -> ServiceClient:
        if self._client is None:
            found = service_relation(self._target, self._relation, self._environ)
            if found is None:
                raise AiSummonUnavailable(
                    f"{self._target}:{self._relation} is not configured"
                )
            self._client = ServiceClient(found, **self._options)
        return self._client

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            _, body = await self._connect().request(method, path, **kwargs)
        except (BadGatewayError, ServiceUnavailableError) as exc:
            raise AiSummonUnavailable(
                f"{self._target} refused: {getattr(exc, 'code', 'error')}"
            ) from None
        return body


class KnowmartDemands(_Relation):
    def __init__(self, environ: Mapping[str, str] | None = None, **options: Any):
        super().__init__("knowmart", "demand", environ, **options)

    async def publish(
        self, owner_subject: str, demand: dict[str, Any]
    ) -> dict[str, Any]:
        body = await self._call(
            "POST", f"/owners/{quote(owner_subject, safe='')}/demands", json=demand
        )
        found = body.get("demand") if isinstance(body, dict) else None
        if not isinstance(found, dict):
            raise AiSummonUnavailable("knowmart answered outside the contract")
        return found


class KnowlabIncubationRequests(_Relation):
    def __init__(self, environ: Mapping[str, str] | None = None, **options: Any):
        super().__init__("knowlab", "incubation-request", environ, **options)

    async def submit(self, request: dict[str, Any]) -> dict[str, Any]:
        body = await self._call("POST", "/incubation-requests", json=request)
        if not isinstance(body, dict) or not isinstance(body.get("request_id"), str):
            raise AiSummonUnavailable("knowlab answered outside the contract")
        return body
