import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app.application.errors.exceptions import ForbiddenError, ServiceUnavailableError
from app.domain.security.staff_policy import ACTIONS, APP, PAGES, ROLES
from app.infrastructure.security.staff import INDEPENDENT, authorize_action, live_staff


class Record(SimpleNamespace):
    def model_copy(self, *, update):
        return Record(**{**vars(self), **update})


def test_current_staff_membership():
    org = "sunmoon-staff"
    settings = Record(
        casdoor_endpoint="https://directory.invalid",
        is_production=True,
        casdoor_organization=org,
        allowed_organizations=lambda _: {"sunmoonai"},
    )
    session = Record(
        staff_org=org,
        staff_name="one",
        principal=Record(surface="admin", app=APP, subject="id", roles=("admin",)),
    )
    role = next(iter(PAGES.values()))[0]
    rows = [
        dict(owner=org, name=r, isEnabled=True, groups=[], roles=[])
        for r in (role, "admin", "foreign.admin")
    ]
    user = dict(
        owner=org, name="one", id="id", isForbidden=False, isAdmin=False, roles=rows
    )

    async def read_token(session_id):
        assert session_id == "sid"
        return "test"

    def lookup(request):
        assert request.headers["authorization"] == "Bearer test"
        assert request.url.path == "/api/get-user"
        assert request.url.params["id"] == org + "/one"
        return httpx.Response(200, json={"status": "ok", "data": user})

    def check():
        return asyncio.run(
            live_staff(
                session,
                settings,
                authority=Record(staff_token=read_token),
                session_id="sid",
                transport=httpx.MockTransport(lookup),
            )
        )

    assert check() == (role,)
    for change in [
        {"isEnabled": False},
        {"roles": ["nested"]},
        {"groups": ["team"]},
        {"sourceGroups": ["team"]},
        {"owner": "another"},
        {"groups": None},
    ]:
        user["roles"] = [dict(rows[0], **change)]
        assert check() == ()
    user["roles"] = []
    assert check() == ()
    for key in ("isAdmin", "isForbidden", "isDeleted"):
        user[key] = True
        with pytest.raises(ForbiddenError):
            check()
        user[key] = False
    user["id"] = "new-id"
    with pytest.raises(ForbiddenError):
        check()
    user["id"] = "id"
    session.staff_org = "built-in"
    with pytest.raises(ForbiddenError):
        check()
    session.staff_org = org
    settings.casdoor_endpoint = "http://not-secure.invalid"
    with pytest.raises(ServiceUnavailableError):
        check()


def test_staff_action_matrix(tmp_path, monkeypatch):
    cases = tmp_path / "cases"
    monkeypatch.setenv("STAFF_CASES_FILE", str(cases))
    target = {"id": "one"}
    cases.write_text(
        json.dumps(
            [
                dict(
                    app=APP,
                    action=op,
                    target=target,
                    assignee="staff",
                    people={"staff": "p1"},
                    excluded_people=["p2"],
                    expires_at=time.time() + 60,
                )
                for op in INDEPENDENT
            ]
        )
    )
    for op, allowed in {**ACTIONS, "unknown": []}.items():
        if op == "board_column":
            continue
        req = Record(
            path_params=target, scope={"endpoint": Record(__name__=op)}, state=Record()
        )
        for job in [*ROLES, "admin", "operator", "foreign.manager"]:
            principal = Record(
                app=APP, surface="admin", roles=(job,), actor_id="id", subject="staff"
            )
            if job in allowed:
                authorize_action(req, principal)
                assert req.state.human_role == job
            else:
                with pytest.raises(ForbiddenError):
                    authorize_action(req, principal)


@pytest.mark.parametrize("op", sorted(INDEPENDENT) or [None])
def test_recusal_and_missing_evidence(op, tmp_path, monkeypatch):
    if op is None:
        assert APP not in ("knowmart", "knowlab")
        assert not INDEPENDENT
        return
    cases = tmp_path / "cases"
    monkeypatch.setenv("STAFF_CASES_FILE", str(cases))
    target = {"id": "one"}
    person = Record(
        app=APP, surface="admin", roles=ACTIONS[op], subject="staff", actor_id="id"
    )
    req = Record(
        path_params=target, scope={"endpoint": Record(__name__=op)}, state=Record()
    )
    for excluded, expires, assignee in [
        (["owner"], 60, "staff"),
        (["another"], -1, "staff"),
        (["another"], 60, "other"),
    ]:
        cases.write_text(
            json.dumps(
                [
                    dict(
                        app=APP,
                        action=op,
                        target=target,
                        assignee=assignee,
                        people={"staff": "owner"},
                        excluded_people=excluded,
                        expires_at=time.time() + expires,
                    )
                ]
            )
        )
        with pytest.raises(ForbiddenError):
            authorize_action(req, person)
    cases.unlink()
    with pytest.raises(ForbiddenError):
        authorize_action(req, person)


def test_admin_router_uses_declared_actions_and_live_check():
    """The real router must not silently acquire unguarded business endpoints."""
    from app.interfaces.http.middleware import auth
    from app.main import app

    def dependencies(node):
        yield node.call
        for child in node.dependencies:
            yield from dependencies(child)

    guard = getattr(auth, f"require_{APP}_admin")
    endpoints = {}
    errors = []
    for route in app.routes:
        if not getattr(route, "path", "").startswith("/api/admin/"):
            continue
        checks = set(dependencies(route.dependant))
        op = route.endpoint.__name__
        if guard not in checks or auth.get_admin_browser_session not in checks:
            errors.append((route.path, "missing live job check"))
        if op not in ACTIONS and not (APP == "knowlab" and op == "board_column"):
            errors.append((route.path, op))
        if endpoints.setdefault(op, route.endpoint) is not route.endpoint:
            errors.append((route.path, "different handlers share " + op))
    assert "enqueue_ping" in endpoints
    assert not errors, errors
