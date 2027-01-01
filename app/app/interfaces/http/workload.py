"""Bound HTTP work before dispatch, including the lifetime of streaming bodies."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.types import ASGIApp, Receive, Scope, Send

from app.application.errors.exceptions import AppException
from app.infrastructure.storage.capacity import Pool, borrow_from


@dataclass(frozen=True)
class Allowance:
    pool: Pool
    total: int
    per_actor: int


INTERACTIVE = Allowance(Pool.INTERACTIVE, 48, 20)
CONTROL = Allowance(Pool.CONTROL, 16, 6)
STATUS = Allowance(Pool.CONTROL, 12, 6)
REPORT = Allowance(Pool.REPORT, 8, 4)
CATALOG = Allowance(Pool.REPORT, 6, 2)
STREAM = Allowance(Pool.STREAM, 32, 6)
GATEWAY = Allowance(Pool.EXECUTION, 24, 6)
DISPATCH = Allowance(Pool.EXECUTION, 12, 4)
DISCOVERY = Allowance(Pool.REPORT, 4, 2)


def workload(route: APIRoute) -> Allowance:
    """Classify the matched endpoint, never client headers or arbitrary path text."""
    name = route.name
    if name in {"stream_events", "stream_run", "runtime_stream"}:
        return STREAM
    if route.path.startswith("/api/mcp/"):
        return GATEWAY
    if name.startswith(("cancel_", "stop_", "revoke_", "withdraw_")) or name in {
        "cancel",
        "interrupt",
        "control_task",
        "control_local_action",
        "change_skill",
        "change_connection",
        "change_program",
        "disable_connection",
        "pause_expert_duty",
        "decide_operation_modes",
        "runtime_program_decision",
        "decide_resource_request",
        "decide_trial_permission",
        "narrow_artifact_read",
    }:
        return CONTROL
    if name.endswith("_receipt") or name in {
        "ready",
        "status",
        "receipt",
        "incubation_status",
        "lookup_turn",
        "lookup_pairing_request",
        "get_task",
        "get_run",
        "list_calls",
        "show_read_approval",
        "find_read_withdrawal",
        "read_resource_decision",
        "read_connection_change",
        "connection_result",
        "find_skill_decision",
        "issue_progress",
        "execution_detail",
        "locate_usage",
    }:
        return STATUS
    if name in {
        "personal_resources",
        "specialty_options",
        "usage_history",
        "public_operations",
        "read_discovery",
        "browse_directory",
        "list_planning_methods",
        "available_formal_methods",
    }:
        return CATALOG
    if name in {
        "create_connection",
        "renew_connection",
        "refresh_connection",
        "change_discovery",
        "intake_deploy",
        "preview_skill_import",
        "confirm_skill_import",
    }:
        return DISCOVERY
    if name in {
        "decide_call",
        "decide_formal_execution",
        "start_trial",
        "original_decision",
        "finish_connection_oauth",
        "confirm_ordinary_execution",
        "submit_formal_execution",
    } or name.startswith("remote_"):
        return DISPATCH
    if route.path.startswith(("/api/admin/", "/api/internal/")):
        return REPORT
    return INTERACTIVE


def _full() -> AppException:
    return AppException(
        status_code=429,
        code="busy_before_acceptance",
        msg="This request was not accepted. Keep the draft and check earlier submissions by their original IDs.",
    )


def admit_verified_actor(scope: Scope, actor: str) -> None:
    if admit := scope.get("knowbench.admit_actor"):
        admit(actor)


class Capacity:
    """Accessed only on the serving event loop. No waiter queue or background replay."""

    def __init__(self, allowance: Allowance) -> None:
        self.allowance = allowance
        self.inflight = 0
        self.by_actor: Counter[str] = Counter()

    def wrap(self, app: ASGIApp) -> ASGIApp:
        async def limited(scope: Scope, receive: Receive, send: Send) -> None:
            if self.inflight >= self.allowance.total:
                raise _full()
            owner: str | None = None

            def verified(actor: str) -> None:
                nonlocal owner
                if owner == actor:
                    return
                if (
                    owner is not None
                    or self.by_actor[actor] >= self.allowance.per_actor
                ):
                    raise _full()
                owner = actor
                self.by_actor[actor] += 1

            self.inflight += 1
            scope["knowbench.admit_actor"] = verified
            try:
                with borrow_from(self.allowance.pool):
                    await app(scope, receive, send)
            finally:
                scope.pop("knowbench.admit_actor", None)
                self.inflight -= 1
                if owner is not None:
                    self.by_actor[owner] -= 1
                    if self.by_actor[owner] == 0:
                        del self.by_actor[owner]

        return limited


def limit_routes(app: FastAPI) -> None:
    """Install once on final routes. FastAPI dependencies authenticate each actor."""
    groups: dict[Allowance, Capacity] = {}
    for route in app.routes:
        if isinstance(route, APIRoute):
            group = workload(route)
            if group not in groups:
                groups[group] = Capacity(group)
            route.app = groups[group].wrap(route.app)
