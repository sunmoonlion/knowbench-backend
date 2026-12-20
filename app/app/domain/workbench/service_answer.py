"""One authorized interactor turn with a closed set of possible public replies."""

from uuid import UUID

from app.domain.service_answer import Accept
from app.domain.workbench.bounded_turn import SERVICE_ANSWER, BoundedTurn
from app.domain.workbench.capabilities import CapabilityError


class ServiceAnswer(BoundedTurn):
    origin = SERVICE_ANSWER
    request: Accept

    @property
    def request_id(self) -> UUID:
        return self.request.question.target.message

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
