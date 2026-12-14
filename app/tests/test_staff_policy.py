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


def test_current_staff_membership(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("test")
    monkeypatch.setenv("CASDOOR_STAFF_TOKEN_FILE", str(token))
    org = "sunmoon-staff"
    settings = Record(
        casdoor_endpoint="https://directory.invalid",
        casdoor_organization=org,
        allowed_organizations=lambda _: {"sunmoonai"},
    )
    session = Record(
        staff_org=org,
        staff_name="one",
        principal=Record(surface="admin", app=APP, subject="id", roles=("admin",)),
    )
    role = next(iter(PAGES.values()))[0]
    users = [org + "/one"]

    def lookup(request):
        assert request.headers["authorization"] == "Bearer test"
        if request.url.path == "/api/get-user":
            return httpx.Response(
                200,
                json=dict(
                    owner=org, name="one", id="id", isForbidden=False, isAdmin=False
                ),
            )
        assert request.url.path == "/api/get-roles"
        return httpx.Response(
            200,
            json=[
                dict(owner=org, name=r, isEnabled=True, users=users)
                for r in (role, "admin", "foreign.admin")
            ],
        )

    def check():
        return asyncio.run(
            live_staff(session, settings, transport=httpx.MockTransport(lookup))
        )

    assert check().principal.roles == (role,)
    users.clear()
    assert check().principal.roles == ()
    assert not check().principal.scopes
    token.unlink()
    with pytest.raises(ServiceUnavailableError):
        check()
    session.staff_org = "built-in"
    with pytest.raises(ForbiddenError):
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


@pytest.mark.parametrize("op", sorted(INDEPENDENT))
def test_recusal_and_missing_evidence(op, tmp_path, monkeypatch):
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
