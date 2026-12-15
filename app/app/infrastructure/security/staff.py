"""Recheck this operator against their own current Casdoor account."""

from __future__ import annotations

import json
import logging
import os
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.application.errors.exceptions import ForbiddenError, ServiceUnavailableError
from app.domain.security.staff_policy import ACTIONS, APP, PAGES, ROLES, VERSION

log = logging.getLogger(__name__)


def active_roles(user, *, organization, subject, name):
    """Only direct, enabled assignments from the verified organization."""
    if (
        not isinstance(user, dict)
        or not subject
        or not name
        or user.get("owner") != organization
        or user.get("name") != name
        or user.get("id") != subject
        or user.get("isForbidden") is not False
        or user.get("isDeleted", False) is not False
        or user.get("isAdmin") is not False
        or not isinstance(user.get("roles"), list)
    ):
        raise ForbiddenError("Staff identity unavailable")
    # Casdoor 4.12 resolves memberships at get-user time, masks users and
    # includes parent roles. Only a leaf without group bindings can prove
    # direct membership. Missing association fields are not evidence.
    active = {
        row["name"]
        for row in user["roles"]
        if isinstance(row, dict)
        and row.get("owner") == organization
        and row.get("isEnabled") is True
        and isinstance(row.get("name"), str)
        and row["name"] in ROLES
        and row.get("roles") == []
        and row.get("groups") == []
        and not row.get("sourceGroups")
    }
    return tuple(sorted(active))


async def live_staff(session, settings, *, authority, session_id, transport=None):
    principal = session.principal
    org = settings.casdoor_organization
    if (
        principal.surface != "admin"
        or principal.app != APP
        or not session.staff_name
        or session.staff_org != org
        or org in settings.allowed_organizations("web")
        or org != "sunmoon-staff"
        or "/" in session.staff_name
    ):
        raise ForbiddenError("Wrong staff organization or application")
    base = settings.casdoor_endpoint
    if not settings.is_production:
        # Isolated tests can terminate TLS in front of the local directory.
        base = os.getenv("CASDOOR_STAFF_DIRECTORY_URL", base)
    base = base.rstrip("/")
    url = urlsplit(base)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.query
        or url.fragment
    ):
        raise ServiceUnavailableError("Staff directory requires HTTPS")
    token = await authority.staff_token(session_id)
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + token},
            verify=ssl.create_default_context(),
            timeout=5,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            response = await client.get(
                f"{base}/api/get-user", params={"id": f"{org}/{session.staff_name}"}
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or body.get("status") != "ok":
                raise ValueError("Directory rejected lookup")
            user = body["data"]
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
        raise ServiceUnavailableError("Unable to verify current staff access") from None
    roles = active_roles(
        user, organization=org, subject=principal.subject, name=session.staff_name
    )
    return roles


def selected_staff(session, roles):
    """Only the current login's explicit selection can authorize business work."""
    principal = session.principal
    chosen = session.selected_job
    roles = (chosen,) if chosen in roles and session.staff_version == VERSION else ()
    scopes = frozenset(
        f"{APP}:{op}"
        for op, allowed in ACTIONS.items()
        if set(roles).intersection(allowed)
    )
    return session.model_copy(
        update={
            "principal": principal.model_copy(update={"roles": roles, "scopes": scopes})
        }
    )


# The authoritative business system supplies current conflict/assignment facts.
# No browser-provided identity, role, clearance or object name is accepted.
INDEPENDENT = {
    "knowmart": {
        "decide_publisher",
        "decide_license",
        "decide_listing",
        "decide_expert",
        "review_formal",
        "decide_formal_listing",
        "decide_report",
    },
    "knowlab": {"review_delivery", "decide_manual_release"},
    "knowfeed": {"review_channel", "review_document", "review_document_version"},
}.get(APP, set())


def check_case(principal, op, params):
    if op not in INDEPENDENT:
        return
    target = {key: str(value) for key, value in params.items()}
    try:
        records = json.loads(Path(os.environ["STAFF_CASES_FILE"]).read_text())
        if not target or not isinstance(records, list):
            raise ValueError
        matches = [
            row
            for row in records
            if row["app"] == APP and row["action"] == op and row["target"] == target
        ]
        if len(matches) != 1:
            raise ValueError
        record = matches[0]
        person = record["people"][principal.subject]
        excluded = record["excluded_people"]
        if (
            not isinstance(person, str)
            or not person.strip()
            or not isinstance(excluded, list)
            or not excluded
            or not all(isinstance(item, str) and item.strip() for item in excluded)
            or person in excluded
            or record["assignee"] != principal.subject
            or not isinstance(record["expires_at"], int | float)
            or not time.time() < record["expires_at"] < float("inf")
        ):
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError):
        raise ForbiddenError(
            "未能核实本事项的分派和独立审核资格，请核实或改派。",
            code="independent_review_required",
        ) from None


def authorize_action(request, principal):
    """The resolved handler, never the URL supplied by a client, names the action."""
    endpoint = request.scope.get("endpoint")
    op = getattr(endpoint, "__name__", "")
    allowed = ACTIONS.get(op, ())
    if op == "board_column":
        allowed = PAGES.get(request.path_params.get("column"), ())
    matched = [role for role in principal.roles if role in allowed]
    if (
        principal.surface != "admin"
        or principal.app != APP
        or len(principal.roles) != 1
        or not matched
    ):
        raise ForbiddenError("This assignment cannot perform the requested operation")
    check_case(principal, op, request.path_params)
    request.state.human_role = matched[0]
    request.state.ai_role = "not_required"
    request.state.staff_policy_version = VERSION
    log.info(
        "staff.authorized app=%s actor=%s role=%s action=%s policy=%s",
        APP,
        principal.actor_id,
        matched[0],
        op,
        VERSION,
    )
