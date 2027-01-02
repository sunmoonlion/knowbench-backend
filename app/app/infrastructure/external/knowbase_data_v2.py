"""knowbase 资料库第四版（契约 user-data/v2，SDD 0043、0048）：请专家的解析、确认、
运行授权，会话登记，等数据时的服务路，以及已登记资料函数的调用。

两种身份、拒绝与不可达见公共底子 `knowbase_client.py`：本人令牌（换来的用户令牌，`azp`
是本应用），服务身份走关系 `user-data-read`；本人确认收入或查原回执走关系
`user-data-output`（SDD 0043 第 2.6 节）。
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from app.application.classification_replica import Pending, check_research
from app.application.errors.exceptions import ServiceUnavailableError
from app.application.ports.expert_materials import FilingRefused
from app.application.workbench.reading_drafts import ReadingReference
from app.domain.classification import IndustryPin
from app.domain.edition_request import Reviewed, grant_receipt
from app.domain.workbench.material_uses import MaterialWithdrawal
from app.domain.workbench.ordinary_expert import MaterialPin
from app.infrastructure.external.classification_sync import classification_client
from app.infrastructure.external.knowbase_client import (
    KnowbaseClient,
    KnowbaseRefused,
    _segment,
)

BASE_V2 = "/api/internal/v2/user-data"
READ = "user-data-read"
OUTPUT = "user-data-output"
log = logging.getLogger(__name__)


class PreparationMaterial(MaterialPin):
    name: str


_preparation_materials = TypeAdapter(list[PreparationMaterial])


async def check_needs(needs: list[dict]) -> None:
    pins = (IndustryPin.model_validate(n) for n in needs)
    try:
        await check_research(classification_client(), pins)
    except Pending as exc:
        raise KnowbaseRefused(503, "classification_pending") from exc
    except ValueError as exc:
        raise KnowbaseRefused(409, "classification_changed") from exc


class KnowbaseDataV2(KnowbaseClient):
    BASE = BASE_V2

    # —— 本人 ——

    async def reading_reference(
        self, user_token: str, reference: UUID
    ) -> ReadingReference:
        try:
            _, body, _ = await self._send(
                "GET", "/reading-references/" + str(reference), user_token
            )
            source = ReadingReference.model_validate(body)
            if source.reference != reference:
                raise ValueError("Wrong reading reference")
            return source
        except ValueError as exc:
            raise ServiceUnavailableError(
                "Could not verify the original reading"
            ) from exc

    async def preparation_shelf(self, user_token: str) -> list[dict[str, Any]]:
        try:
            _, entries, _ = await self._send(
                "GET", "/preparation/materials", user_token
            )
            return [
                e.model_dump(mode="json")
                for e in _preparation_materials.validate_python(entries)
            ]
        except ValueError as exc:
            raise ServiceUnavailableError(
                "Could not verify material versions", code="knowbase_unavailable"
            ) from exc

    async def check_planning_column(self, user_token, body):
        path = f"/materials/{_segment(body['material_id'])}/versions/{body['version_no']}/column-check"
        _, result, _ = await self._send(
            "POST",
            path,
            user_token,
            json={"sheet": body["sheet"], "column": body["column"]},
        )
        return result

    async def is_converted_output(self, user_token, selected, released):
        if selected["version_no"] != 1 or selected["sha256"] != released["sha256"]:
            return False
        _, entry, _ = await self._send(
            "GET", f"/materials/{_segment(selected['material_id'])}", user_token
        )
        info = entry["material"]
        provenance = info.get("provenance") or {}
        return (
            info["material_id"] == selected["material_id"]
            and not info["deleted"]
            and info["mine"]
            and info["content_origin"] == "output"
            and provenance.get("converted_from") == released["material_id"]
            and provenance.get("converted_version") == released["version_no"]
        )

    async def preparation_material(self, user_token, material_id, requested_versions):
        from app.infrastructure.external.knowbase_client import KnowbaseRefused

        path = f"/materials/{_segment(material_id)}"
        try:
            _, entry, _ = await self._send("GET", path, user_token)
            info = entry["material"]
            if info["material_id"] != material_id or info["deleted"]:
                return None, set()
            current = entry["version"]
            versions = [current]
            if requested_versions != {current["version_no"]}:
                _, versions, _ = await self._send("GET", path + "/versions", user_token)
        except KnowbaseRefused as exc:
            if exc.status == 404 and exc.code == "item_not_found":
                return None, set()
            raise
        return info["name"], {(v["version_no"], v["sha256"]) for v in versions}

    async def resolution(
        self,
        user_token: str,
        resolution_id: str,
        revision: int | None = None,
        *,
        upload_for: str | None = None,
    ) -> dict[str, Any]:
        params = {"revision": str(revision)} if revision is not None else {}
        if upload_for is not None:
            params["upload_for"] = upload_for
        _, body, _ = await self._send(
            "GET",
            f"/resolutions/{_segment(resolution_id)}",
            user_token,
            params=params or None,
        )
        return body

    async def revise_needs(
        self, user_token: str, resolution_id: str, needs: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """用户确认前改了清单（换主体、改期间、去掉、加一样）：整份换掉，出新修订。"""
        await check_needs(needs)
        _, body, _ = await self._send(
            "PUT",
            f"/resolutions/{_segment(resolution_id)}/needs",
            user_token,
            json={"needs": needs},
        )
        return body

    async def confirm(
        self,
        user_token: str,
        *,
        items: list[dict[str, Any]],
        task_ref: str,
        resolution_id: str,
        revision: int,
        supply: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _, body, _ = await self._send(
            "POST",
            "/confirmations",
            user_token,
            json={
                "kind": "description",
                "items": items,
                "supply": supply or {},
                "task_ref": task_ref,
                "resolution_id": resolution_id,
                "revision": revision,
            },
        )
        return body

    async def save_preference(
        self,
        user_token: str,
        *,
        consumer: str,
        key: dict[str, Any],
        material_ids: list[str],
    ) -> dict[str, Any] | None:
        """用户在确认面板上把 knowbase 挑的那份换成另一份：记成偏好（用户 × 使用者 ×
        描述 → 资料，SDD 0043 第 3.5 节）。凭本人令牌；只是下次解析的排序输入。"""
        _, body, _ = await self._send(
            "PUT",
            "/preferences",
            user_token,
            json={"consumer": consumer, "key": key, "material_ids": material_ids},
        )
        return body

    async def run_grant(
        self,
        user_token: str,
        *,
        reviewed: Reviewed,
        ref: str,
        items: list[dict[str, Any]],
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "process": "delegation",
            "ref": ref,
            "items": items,
            "reviewed": reviewed.model_dump(mode="json"),
        }
        if ttl_seconds is not None:
            payload["ttl_seconds"] = ttl_seconds
        _, body, _ = await self._send("POST", "/run-grants", user_token, json=payload)
        return _reviewed_grant(body, reviewed, ref, None)

    async def register_session(self, user_token: str) -> dict[str, Any]:
        _, body, _ = await self._send("POST", "/sessions", user_token)
        return body

    # —— 服务：执行的应用 ——

    async def service_resolution(
        self, subject: str, resolution_id: str, revision: int | None = None
    ) -> dict[str, Any]:
        params = {"subject": subject}
        if revision:
            params["revision"] = str(revision)
        _, body, _ = await self._send(
            "GET",
            f"/service/resolutions/{_segment(resolution_id)}",
            await self._service_token(READ),
            params=params,
        )
        return body

    async def refresh_mine(self, user_token: str, resolution_id: str) -> dict[str, Any]:
        """本人在场的重解析（「传好了，重新查」）：已定的不动，没定的重找；形状同服务那条。"""
        _, body, _ = await self._send(
            "POST", f"/resolutions/{_segment(resolution_id)}/refresh", user_token
        )
        return body

    async def refresh(self, subject: str, resolution_id: str) -> dict[str, Any]:
        """数据到了：重解析清单（已定的不动，没变就回当前修订）。"""
        _, body, _ = await self._send(
            "POST",
            f"/service/resolutions/{_segment(resolution_id)}/refresh",
            await self._service_token(READ),
            params={"subject": subject},
        )
        return body

    async def add_needs(
        self, subject: str, resolution_id: str, needs: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """运行中的专家要新数据（request_data）：只出清单新修订，确认仍要本人。"""
        await check_needs(needs)
        _, body, _ = await self._send(
            "POST",
            f"/service/resolutions/{_segment(resolution_id)}/revisions",
            await self._service_token(READ),
            params={"subject": subject},
            json={"needs": needs},
        )
        return body

    async def grant_by_confirmation(
        self,
        *,
        subject: str,
        confirmation_id: str,
        resolution_id: str,
        revision: int,
        ref: str,
        items: list[dict[str, Any]],
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """等数据的委托数据齐了：凭本人那次确认续签（所有者 10-27 定）。"""
        payload: dict[str, Any] = {
            "subject": subject,
            "confirmation_id": confirmation_id,
            "resolution_id": resolution_id,
            "revision": revision,
            "ref": ref,
            "items": items,
        }
        if ttl_seconds is not None:
            payload["ttl_seconds"] = ttl_seconds
        _, body, _ = await self._send(
            "POST",
            "/service/run-grants/by-confirmation",
            await self._service_token(READ),
            json=payload,
        )
        return _reviewed_grant(
            body,
            Reviewed(resolution_id=UUID(resolution_id), revision=revision),
            ref,
            subject,
        )

    async def _release(self, path: str) -> None:
        status, _, _ = await self._send("POST", path, await self._service_token(READ))
        if status != 204:
            raise ServiceUnavailableError(
                "No release receipt from KnowBase", code="knowbase_release_unconfirmed"
            )

    async def release_run_grant(self, grant_id: str) -> None:
        await self._release(f"/run-grants/{_segment(grant_id)}/release")

    async def release_run(self, ref: str) -> None:
        await self._release(f"/runs/{_segment(ref)}/release")

    # —— 服务：替用户写产出区（SDD 0043 第 2.6 节）——

    async def check_delivery(
        self, source: dict[str, str | int | bool]
    ) -> dict[str, Any] | None:
        return await self._filing("POST", "check", json=source)

    async def personal_receipt(
        self, subject: str, operation: str
    ) -> dict[str, Any] | None:
        return await self._filing("GET", operation, params={"beneficiary": subject})

    async def save_delivery(
        self, operation: str, source: dict[str, str | int | bool], content: bytes
    ) -> dict[str, Any] | None:
        return await self._filing(
            "PUT",
            operation,
            params={
                k: str(v).lower() if isinstance(v, bool) else str(v)
                for k, v in source.items()
            },
            content=content,
        )

    async def _filing(
        self,
        method: str,
        key: str,
        *,
        json: dict[str, str | int | bool] | None = None,
        params: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> dict[str, Any] | None:
        try:
            status, result, _ = await self._send(
                method,
                f"/personal-filings/{_segment(key)}",
                await self._service_token(OUTPUT),
                expect_json=True,
                params=params,
                content=content,
                json=json,
            )
        except KnowbaseRefused as exc:
            if exc.status in (400, 403, 409, 413, 415, 422) and exc.code in {
                "retention_denied",
                "filing_conflict",
                "quota_exceeded",
                "type_not_allowed",
                "content_mismatch",
                "not_utf8",
                "too_large",
                "empty",
                "name_invalid",
            }:
                raise FilingRefused(exc.code) from exc
            raise ServiceUnavailableError(
                "Cannot confirm filing", code="knowbase_unavailable"
            ) from exc
        except ValueError as exc:
            raise ServiceUnavailableError(
                "Unreadable receipt", code="knowbase_unavailable"
            ) from exc
        if status != 200 or (result is not None and not isinstance(result, dict)):
            raise ServiceUnavailableError(
                "Invalid filing result", code="knowbase_unavailable"
            )
        return result

    async def find_output(
        self,
        *,
        beneficiary: str,
        task_ref: str,
        run_ref: str,
        name: str,
        require_available: bool = False,
    ) -> dict[str, Any]:
        """Read a historical output receipt. This never creates a personal holding."""
        _, body, _ = await self._send(
            "GET",
            "/outputs/available" if require_available else "/outputs/lookup",
            await self._service_token(OUTPUT),
            params={
                "beneficiary": beneficiary,
                "task_ref": task_ref,
                "run_ref": run_ref,
                "name": name,
            },
        )
        return body

    # —— 正式资料授权及已登记函数调用——

    @property
    def function_configured(self) -> bool:
        return bool(self._environ.get("KNOWBASE_INTERNAL_URL", "").strip())

    async def use_item(
        self,
        token: str,
        grant_id: UUID,
        material_id: UUID,
        version_no: int,
        decision: MaterialWithdrawal | None = None,
    ) -> object:
        path = (
            f"/run-grants/{grant_id}/materials/{material_id}/versions/{version_no}/use"
        )
        if decision is None:
            _, body, _ = await self._send("GET", path, token)
        else:
            _, body, _ = await self._send(
                "POST", path + "/withdraw", token, json=decision.model_dump(mode="json")
            )
        return body

    async def method_receipt(self, token: str, method_call_id: str) -> object | None:
        _, body, _ = await self._send(
            "GET", "/method-read-consents/" + _segment(method_call_id), token
        )
        if not isinstance(body, dict) or "receipt" not in body:
            from app.domain.workbench.capabilities import CapabilityOutcomeUnknown

            raise CapabilityOutcomeUnknown("KnowBase could not verify the method read")
        return body["receipt"]

    async def approve_method_read(self, token, read, sha256, expires_at):
        _, receipt, _ = await self._send(
            "POST",
            "/method-read-consents",
            token,
            json={"read": read, "sha256": sha256, "expires_at": expires_at.isoformat()},
        )
        return receipt

    async def revoke_method_read(
        self,
        token: str,
        grant_id: str,
        method_call_id: str,
        withdrawal: dict[str, str | int],
    ) -> object:
        _, receipt, _ = await self._send(
            "POST",
            f"/run-grants/{_segment(grant_id)}/method-read-consents/{_segment(method_call_id)}/withdraw",
            token,
            json=withdrawal,
        )
        return receipt

    async def invoke_data_query(self, name, token, body):
        from app.domain.workbench.capabilities import (
            CapabilityError,
            CapabilityOutcomeUnknown,
        )
        from app.domain.workbench.data_function import query_path

        url = self._base().removesuffix(BASE_V2) + query_path(name)
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport, follow_redirects=False
            ) as client:
                response = await client.post(
                    url, json=body, headers={"Authorization": "Bearer " + token}
                )
        except httpx.HTTPError as exc:
            raise CapabilityOutcomeUnknown("No definitive function receipt") from exc
        if response.status_code >= 500:
            raise CapabilityOutcomeUnknown(
                "KnowBase did not confirm the function result"
            )
        if (
            name == "read_input"
            and 400 <= response.status_code < 500
            and response.headers.get("X-KnowBase-Refusal") == "resource"
        ):
            from app.domain.workbench.errors import ComputeRefused

            raise ComputeRefused(
                "The requested material or rendition is unavailable in this scope"
            )
        if response.status_code != 200:
            raise CapabilityError(
                f"KnowBase refused the data query (HTTP {response.status_code})"
            )
        return response.json()


def _reviewed_grant(
    body: dict[str, Any], reviewed: Reviewed, ref: str, owner: str | None
) -> dict[str, Any]:
    if not grant_receipt(body, reviewed, ref, "delegation", owner):
        raise ServiceUnavailableError(
            "Check the original list grant", code="grant_unconfirmed"
        )
    return body
