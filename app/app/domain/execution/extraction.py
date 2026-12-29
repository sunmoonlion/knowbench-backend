"""Bind candidate evidence to the actual operation, item, row and field."""

from app.domain.method_contract.model import Method
from app.domain.method_contract.values import verify_value

from .records import Candidate, Citation, Receipt


class InvalidExtraction(ValueError):
    """Evidence or content disagrees with the pinned definition."""


def verify_candidate(method: Method, fact: Receipt, value: Candidate) -> None:
    ports = {p.key: p for p in method.outputs}
    if ports.keys() != {v.key for v in (*value.values, *value.missing)}:
        raise InvalidExtraction("incomplete_candidate")
    references = set(fact.inventory)
    for v in value.values:
        verify_value(ports[v.key], v, origin=True)
        if (
            v.coverage
            and Citation(key=v.key, evidence=v.coverage, coverage=True)
            not in references
        ):
            raise InvalidExtraction("unverified_coverage")
        for row in v.rows:
            if any(
                Citation(key=v.key, row=row.identity, evidence=ref) not in references
                for ref in row.evidence
            ):
                raise InvalidExtraction("unverified_row")
            for cell in row.cells:
                if any(
                    Citation(
                        key=v.key,
                        row=row.identity,
                        column=cell.column,
                        evidence=ref,
                    )
                    not in references
                    for ref in cell.evidence
                ):
                    raise InvalidExtraction("unverified_cell")
