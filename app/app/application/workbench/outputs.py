"""Historical output identifiers and exact workspace provenance."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from app.application.errors.exceptions import ServiceUnavailableError
from app.application.ports.expert_materials import FilingRefused, PersonalLibrary
from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.deliverable_check import DeliverableBytes
from app.domain.workbench.data_plan import short_of_required
from app.domain.workbench.errors import (
    NotFound,
    StaleStateVersion,
    WorkbenchError,
)
from app.domain.workbench.states import TaskState

KNOWBOT = "knowbot:"
MAX_NAME = 200


def task_ref(task_id: str) -> str:
    return f"knowbench:task:{task_id}"


def expert_of(row: dict[str, Any]) -> tuple[str | None, str | None]:
    """请来的专家（knowmart 的分身）：profile_id 是 `knowbot:<专家>@<版本>`。内置的不记。"""
    profile = str(row.get("profile_id") or "")
    if row.get("pack_source") != "knowmart" or not profile.startswith(KNOWBOT):
        return None, None
    expert = profile[len(KNOWBOT) :].split("@", 1)[0] or None
    return expert, (str(row["profile_version"]) if row.get("profile_version") else None)


def output_name(path: str) -> str:
    """写进 knowbase 的名字带上项目里的相对路径：同一次交付不同目录里同名的成稿各是各的
    （原产出回执须按当时的名字查回）。名字里不许有斜杠，段与段之间用全角「／」；超过
    knowbase 的上限就截掉后面、加一段路径的短哈希，扩展名留着（knowbase 按它认类型）。"""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    full = "／".join(
        part.replace("%", "%25").replace("／", "%EF%BC%8F") for part in parts
    )
    if len(full) <= MAX_NAME:
        return full
    stem, dot, ext = full.rpartition(".")
    if not dot or "／" in ext:
        stem, ext = full, ""
    tail = f"~{hashlib.sha256(path.encode()).hexdigest()[:8]}" + (
        f".{ext}" if ext else ""
    )
    return stem[: MAX_NAME - len(tail)] + tail


class FilingDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: UUID
    preview: str = Field(pattern=r"^[0-9a-f]{64}$")


class SavedFile(BaseModel):
    material_id: UUID
    version_no: PositiveInt = Field(strict=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class PersonalReceipt(SavedFile):
    operation: UUID
    origin: str
    request_digest: str


def file_view(row: dict[str, Any], enabled: bool) -> dict[str, Any]:
    current = row["status"]
    if current in {"workspace", "declined"}:
        if not enabled:
            current = "closed"
        elif not row["run_ref"] or not row["accepted_sha256"]:
            current = "unverified"
    return dict(
        id=str(row["id"]),
        path=row["path"],
        status=current,
        operation=row["operation"],
        run=row["run_ref"],
        revision=row["delivery_revision"],
        version=row["file_version"],
        sha256=row["accepted_sha256"],
        material_id=row["material_id"],
        version_no=row["version_no"],
        reason=row["last_error"] if current in {"failed", "declined"} else None,
    )


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _fingerprint(source: dict[str, str | int | bool]) -> str:
    return hashlib.sha256(
        json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _identity(source: dict[str, str | int | bool]) -> str:
    return "workspace:" + ":".join(
        str(source[key])
        for key in ("task", "run", "delivery", "revision", "file", "version")
    )


class DeliveryFiles:
    """No polling. Claim one confirmed file, then release all DB locks before I/O."""

    def __init__(
        self,
        repo: WorkbenchStore,
        library: PersonalLibrary,
        *,
        enabled: bool,
        reader: DeliverableBytes | None = None,
    ) -> None:
        self.repo, self.library, self.enabled, self.reader = (
            repo,
            library,
            enabled,
            reader,
        )

    async def _load(
        self, owner: str, task_id: str, item: str, *, lock: bool = False
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        task = await self.repo.get_task(task_id, owner_actor_id=owner, for_update=lock)
        if task["state"] != TaskState.SUCCEEDED or task.get("pack_source") in {
            "knowlab-test",
            "formal-test",
        }:
            raise NotFound("No such delivery")
        rows = await self.repo.list_task_outputs(task_id)
        row = next((r for r in rows if str(r["id"]) == item), None)
        if not row:
            raise NotFound("No such file")
        return task, row

    async def _source(
        self, task: dict[str, Any], row: dict[str, Any], subject: str
    ) -> dict[str, str | int | bool]:
        resolution = await self.repo.get_task_resolution(str(row["task_id"])) or {}
        detail = resolution.get("detail") or {}
        expert, version = expert_of(task)
        source: dict[str, str | int | bool] = dict(
            beneficiary=subject,
            task=str(row["task_id"]),
            run=str(row["run_ref"]),
            delivery=str(row["handback_id"]),
            revision=row["delivery_revision"],
            file=str(row["artifact_id"]),
            version=row["file_version"],
            name=output_name(row["path"]),
            sha256=row["accepted_sha256"],
            task_started_at=_stamp(task["created_at"]),
            task_finished_at=_stamp(row["delivered_at"]),
            incomplete=short_of_required(detail.get("gaps") or []),
            can_retain=detail.get("can_retain", True) is True
            and (task.get("pack_snapshot") or {}).get("can_retain", True) is True,
        )
        if expert and version:
            source.update(expert_id=expert, expert_version=version)
        if resolution.get("grant_ref"):
            source["grant_ref"] = str(resolution["grant_ref"])
        return source

    async def check(
        self,
        owner: str,
        task_id: str,
        item: str,
        decision: FilingDecision | None = None,
    ) -> dict[str, Any]:
        async with self.repo.transaction(independent=True):
            task, row = await self._load(owner, task_id, item)
            view = file_view(row, self.enabled)
            if view["status"] not in {"workspace", "declined", "saving", "unconfirmed"}:
                return view
            subject = await self.repo.subject_of_actor(owner)
            if not subject:
                raise NotFound("Account not found")
            if row["status"] == "unconfirmed":
                source = None
            else:
                source = await self._source(task, row, subject)
        if source is None:
            return await self._history(owner, row, subject)
        if row["status"] == "saving":
            return await self._lookup(owner, row, source)
        if not source["can_retain"]:
            return dict(view, status="restricted")
        try:
            prior = await self.library.check_delivery(source)
        except FilingRefused as exc:
            return dict(
                view,
                status="conflict" if exc.code == "filing_conflict" else "restricted",
                reason=exc.code,
            )
        if prior is not None:
            return await self._record(owner, row, prior, source)
        signature = _fingerprint({**source, "previous": str(row["operation"] or "")})
        if decision is None:
            return dict(view, preview=signature, incomplete=source["incomplete"])
        if str(row["operation"]) == str(decision.operation):
            return view
        if decision.preview != signature:
            raise StaleStateVersion("Review the current file before confirming")
        existing = await self.library.personal_receipt(subject, str(decision.operation))
        if existing is not None:
            if str(existing.get("operation")) != str(decision.operation):
                return dict(view, status="conflict")
            return await self._record(owner, row, existing, source)
        return await self._send(owner, row, source, decision)

    async def _send(
        self,
        owner: str,
        row: dict[str, Any],
        source: dict[str, str | int | bool],
        decision: FilingDecision,
    ) -> dict[str, Any]:
        task_id, item = str(row["task_id"]), str(row["id"])
        async with self.repo.transaction(independent=True):
            task, live = await self._load(owner, task_id, item, lock=True)
            if (
                live["operation"] != row["operation"]
                or live["status"] != row["status"]
                or str(live["operation"]) == str(decision.operation)
            ):
                return file_view(live, self.enabled)
            if await self._source(task, live, str(source["beneficiary"])) != source:
                raise StaleStateVersion("Delivery changed")
            session = await self.repo.get_session(
                str(task["session_id"]), owner_actor_id=owner, visible_only=True
            )
            await self.repo.update_delivery(
                item,
                status="saving",
                operation=str(decision.operation),
                confirmation_digest=_fingerprint(source),
            )
        row = dict(
            row,
            status="saving",
            operation=decision.operation,
            confirmation_digest=_fingerprint(source),
        )
        try:
            raw = (
                await self.reader.read_bytes(
                    owner=owner, directory=session.get("project_root"), path=row["path"]
                )
                if self.reader
                else None
            )
        except WorkbenchError as exc:
            return await self._decline(owner, row, exc.code)
        if raw is None:
            return await self._decline(owner, row, "offline")
        if hashlib.sha256(raw.content).hexdigest() != source["sha256"]:
            return await self._decline(owner, row, "changed")
        async with self.repo.transaction(independent=True):
            task, live = await self._load(owner, task_id, item, lock=True)
            if live["status"] != "saving" or live["operation"] != decision.operation:
                return file_view(live, self.enabled)
            changed = (
                await self._source(task, live, str(source["beneficiary"])) != source
            )
        if changed:
            return await self._decline(owner, row, "changed")
        try:
            receipt = await self.library.save_delivery(
                str(decision.operation), source, raw.content
            )
        except FilingRefused as exc:
            return await self._decline(owner, row, exc.code)
        except ServiceUnavailableError:
            return file_view(row, self.enabled)
        return await self._record(owner, row, receipt, source)

    async def _decline(
        self, owner: str, row: dict[str, Any], reason: str
    ) -> dict[str, Any]:
        async with self.repo.transaction(independent=True):
            _, live = await self._load(
                owner, str(row["task_id"]), str(row["id"]), lock=True
            )
            if live["operation"] == row["operation"] and live["status"] == "saving":
                await self.repo.update_delivery(
                    str(row["id"]),
                    status="declined",
                    operation=str(row["operation"]),
                    reason=reason,
                )
                live.update(status="declined", last_error=reason)
            return file_view(live, self.enabled)

    async def _lookup(
        self, owner: str, row: dict[str, Any], source: dict[str, str | int | bool]
    ) -> dict[str, Any]:
        receipt = await self.library.personal_receipt(
            str(source["beneficiary"]), str(row["operation"])
        )
        return await self._record(owner, row, receipt, source)

    async def _history(
        self, owner: str, row: dict[str, Any], subject: str
    ) -> dict[str, Any]:
        if not row["accepted_sha256"] or not row["run_ref"]:
            return file_view(row, self.enabled)
        receipt = await self.library.find_output(
            beneficiary=subject,
            task_ref=task_ref(str(row["task_id"])),
            run_ref=row["run_ref"],
            name=output_name(row["path"]),
        )
        return await self._record(owner, row, receipt, None)

    async def _record(
        self,
        owner: str,
        row: dict[str, Any],
        raw: dict[str, Any] | None,
        source: dict[str, str | int | bool] | None,
    ) -> dict[str, Any]:
        operation = None
        status = "written"
        try:
            if source is None:
                record = SavedFile.model_validate(raw)
            else:
                receipt = PersonalReceipt.model_validate(raw)
                # Recovery checks the original decision even if eligibility changed later.
                expected = (
                    row["confirmation_digest"]
                    if row["status"] == "saving"
                    else _fingerprint(source)
                )
                if (
                    receipt.origin != _identity(source)
                    or receipt.request_digest != expected
                    or (
                        row["status"] == "saving"
                        and str(receipt.operation) != str(row["operation"])
                    )
                ):
                    return dict(file_view(row, self.enabled), status="conflict")
                status, operation, record = "saved", str(receipt.operation), receipt
        except ValidationError:
            return dict(
                file_view(row, self.enabled),
                status="conflict" if raw is not None else "saving",
            )
        if record.sha256 != row["accepted_sha256"]:
            return dict(file_view(row, self.enabled), status="conflict")
        async with self.repo.transaction(independent=True):
            _, live = await self._load(
                owner, str(row["task_id"]), str(row["id"]), lock=True
            )
            if (
                live["operation"] == row["operation"]
                and live["status"] == row["status"]
            ):
                await self.repo.update_delivery(
                    str(row["id"]),
                    status=status,
                    operation=operation,
                    material_id=str(record.material_id),
                    version_no=record.version_no,
                    sha256=record.sha256,
                )
                live.update(
                    status=status,
                    operation=operation,
                    material_id=str(record.material_id),
                    version_no=record.version_no,
                )
            return file_view(live, self.enabled)
