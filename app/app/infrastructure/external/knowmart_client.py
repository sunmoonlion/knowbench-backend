"""按本人身份核实正式方法、目录及孵化工具的可用范围。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.application.errors.exceptions import BadGatewayError, ServiceUnavailableError
from app.domain.workbench.errors import KnowbotUnavailable
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.method_search import DirectoryLabels
from app.infrastructure.external.service_client import ServiceClient, service_relation


class KnowmartSummonClient:
    def __init__(self, environ: Mapping[str, str] | None = None, **client_options: Any):
        self._environ = environ
        self._options = client_options
        self._client: ServiceClient | None = None

    def _connect(self) -> ServiceClient:
        if self._client is None:
            relation = service_relation("knowmart", "summon", self._environ)
            if relation is None:
                raise KnowbotUnavailable("KnowMart is not configured")
            self._client = ServiceClient(relation, **self._options)
        return self._client

    async def eligible_formal_refs(
        self, subject: str, references: list[dict]
    ) -> set[MethodRef]:
        return await self._use_refs(subject, references, include_acquired=False)

    async def directory_labels(
        self, subject: str, references: list[MethodRef], *, planning_scope: bool = False
    ) -> DirectoryLabels:
        if planning_scope and references:
            raise ValueError("Planning scope cannot be limited to a page")
        try:
            _, body = await self._connect().request(
                "POST",
                "/formal-methods/directory-labels",
                json={
                    "owner_subject": subject,
                    "purpose": "planning_scope" if planning_scope else "labels",
                    "references": [r.model_dump(mode="json") for r in references],
                },
            )
            labels = DirectoryLabels.model_validate(body)
            items = [item.reference for item in labels.items]
            if (
                labels.subject != subject
                or (labels.planning_revision is not None) != planning_scope
                or set(labels.categories) != {"tool", "expert"}
                or any(ref not in references for ref in items)
                or len({(ref.method_id, ref.version, ref.digest) for ref in items})
                != len(items)
            ):
                raise ValueError("Unexpected category receipt")
            return labels
        except (BadGatewayError, ServiceUnavailableError, ValueError) as exc:
            raise KnowbotUnavailable("Method categories are unavailable") from exc

    async def category_matches(self, subject, terms):
        # A broad facet offers little discrimination. Skip its bonus entirely
        # instead of favoring whichever 100 versions happen to sort first.
        refs, more = await self.planning_window(subject, 0, 100, topic_terms=terms)
        return [] if more else [r.model_dump(mode="json") for r in refs]

    async def planning_window(self, subject, offset, limit, *, topic_terms=None):
        try:
            _, body = await self._connect().request(
                "POST",
                "/formal-methods/planning-window",
                json={
                    "owner_subject": subject,
                    "offset": offset,
                    "limit": limit,
                    **({"topic_terms": topic_terms} if topic_terms else {}),
                },
            )
            if (
                not isinstance(body, dict)
                or body.get("owner_subject") != subject
                or type(body.get("more")) is not bool
            ):
                raise ValueError("invalid subject or continuation")
            raw = body.get("references")
            if (
                not isinstance(raw, list)
                or len(raw) > limit
                or (body["more"] and len(raw) != limit)
            ):
                raise ValueError("invalid window size")
            refs = [MethodRef.model_validate(ref) for ref in raw]
            if len(set(refs)) != len(refs):
                raise ValueError("duplicate version in planning window")
            return refs, body["more"]
        except (BadGatewayError, ServiceUnavailableError, ValueError) as exc:
            raise KnowbotUnavailable(
                "KnowMart planning qualification is unavailable"
            ) from exc

    async def planning_formal_refs(self, subject, references):
        return await self._use_refs(subject, references, include_acquired=True)

    async def _use_refs(self, subject, references, *, include_acquired):
        allowed = set()
        for offset in range(0, len(references), 100):
            batch = references[offset : offset + 100]
            try:
                _, body = await self._connect().request(
                    "POST",
                    "/formal-methods/eligible",
                    json={
                        "owner_subject": subject,
                        "references": batch,
                        **({"include_acquired": True} if include_acquired else {}),
                    },
                )
            except (BadGatewayError, ServiceUnavailableError) as exc:
                raise KnowbotUnavailable(
                    "Formal method listing is unavailable"
                ) from exc
            if (
                not isinstance(body, dict)
                or body.get("owner_subject") != subject
                or not isinstance(body.get("allowed"), list)
            ):
                raise KnowbotUnavailable("KnowMart returned an invalid use decision")
            try:
                permitted = set(
                    MethodRef.model_validate(ref) for ref in body["allowed"]
                )
            except ValueError as exc:
                raise KnowbotUnavailable(
                    "Invalid reference in KnowMart use decision"
                ) from exc
            if not permitted.issubset(MethodRef.model_validate(ref) for ref in batch):
                raise KnowbotUnavailable("KnowMart returned a different method version")
            allowed.update(permitted)
        return allowed

    async def incubation_tools(
        self, subject, *, reference=None, after=None, limit=30, topic_terms=None
    ):
        from pydantic import ValidationError

        from app.domain.workbench.incubation_tools import IncubationGrants

        query = {
            "subject": subject,
            **({"topic_terms": topic_terms} if topic_terms else {}),
            "after": after,
            "limit": limit,
            "reference": reference.model_dump(mode="json") if reference else None,
        }
        try:
            _, raw = await self._connect().request(
                "POST", "/formal-methods/incubation-tools", json=query
            )
            page = IncubationGrants.model_validate(raw)
        except (BadGatewayError, ServiceUnavailableError, ValidationError) as exc:
            raise KnowbotUnavailable("Incubation permissions are unavailable") from exc
        if (
            page.subject != subject
            or len(page.items) > limit
            or any(
                g.owner_subject == subject or (reference and g.reference != reference)
                for g in page.items
            )
            or (reference and (page.next or len(page.items) > 1))
        ):
            raise KnowbotUnavailable(
                "KnowMart returned a different incubation permission"
            )
        return page
