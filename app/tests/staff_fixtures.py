"""Business route tests supply membership only. Real middleware checks each action."""

import json
import time

from app.domain.security.staff_policy import APP, VERSION
from app.interfaces.http.middleware import auth


def staff_login(session, job, *, subject=None):
    role = f"{APP}.{job}"
    principal = session.principal
    if subject:
        principal = principal.model_copy(update={"subject": subject})
    return session.model_copy(
        update={"principal": principal, "selected_job": role, "staff_version": VERSION}
    )


def directory(monkeypatch, *jobs):
    async def assignments(browser, settings, **kwargs):
        return tuple(f"{APP}.{job}" for job in jobs)

    monkeypatch.setattr(auth, "live_staff", assignments)


def assign_case(monkeypatch, tmp_path, action, subject, **target):
    path = tmp_path / "review-assignment.json"
    path.write_text(
        json.dumps(
            [
                dict(
                    app=APP,
                    action=action,
                    target={k: str(v) for k, v in target.items()},
                    assignee=subject,
                    people={subject: "reviewer"},
                    excluded_people=["author"],
                    expires_at=time.time() + 120,
                )
            ]
        )
    )
    monkeypatch.setenv("STAFF_CASES_FILE", str(path))
