"""One authorized interactor turn with a closed set of possible public replies."""

from typing import Any, Literal
from uuid import UUID

from pydantic import ValidationError

from app.domain.service_answer import Accept, Strict
from app.domain.workbench.capabilities import CapabilityError, digest

SERVICE_ANSWER = "service-answer"


class ServiceAnswer(Strict):
    version: Literal["1"] = "1"
    request: Accept
    owner: UUID
    sandbox: UUID
    quote: dict[str, Any]

    def task_columns(self):
        document = self.model_dump(mode="json")
        return dict(
            pack_snapshot=document,
            pack_source=SERVICE_ANSWER,
            pack_digest=digest(document),
        )

    @classmethod
    def load(cls, task):
        try:
            snap = cls.model_validate(task["pack_snapshot"])
        except ValidationError as exc:
            raise CapabilityError("Invalid service answer") from exc
        if (
            any(task[key] != val for key, val in snap.task_columns().items())
            or str(snap.owner) != str(task["owner_actor_id"])
            or task.get("profile_id") != SERVICE_ANSWER
            or task.get("profile_version") != snap.version
            or str(snap.request.question.target.message) != task["idempotency_key"]
        ):
            raise CapabilityError("Service answer does not match this question")
        return snap

    def job(self):
        question = self.request.question
        return {
            "input": {
                "question": question.text,
                "language": question.language,
                "articles": [ref.title for ref in question.sources],
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "suggestion": {
                        "type": "string",
                        "enum": [
                            "clarify",
                            "human",
                            *[str(i + 1) for i in range(len(question.sources))],
                        ],
                    }
                },
                "required": ["suggestion"],
                "additionalProperties": False,
            },
            "purpose": SERVICE_ANSWER,
        }

    def suggestion(self, output):
        if not isinstance(output, dict) or set(output) != {"suggestion"}:
            raise CapabilityError("Invalid service answer output")
        choice = output["suggestion"]
        if choice in ("clarify", "human"):
            return choice, None
        for i, ref in enumerate(self.request.question.sources, 1):
            if str(i) == choice:
                return "article", ref.id
        raise CapabilityError("Unknown service answer reference")
