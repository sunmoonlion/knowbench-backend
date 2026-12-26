"""Compare two private center trial receipts. No execution or permission changes."""

from __future__ import annotations

from app.application.ports.workbench import WorkbenchStore
from app.application.workbench.program_trials import history
from app.domain.workbench.capabilities import digest
from app.domain.workbench.errors import NotFound
from app.domain.workbench.method_capabilities import (
    SampleComparison,
    SampleEvidence,
    SampleQuery,
)
from app.domain.workbench.program_controls import ProgramTarget
from app.domain.workbench.script_contract_generated import inputs_fingerprint
from app.domain.workbench.source_tasks import TrialReceipt


def _summary(row: TrialReceipt | None) -> SampleEvidence | None:
    if row is None:
        return None
    return SampleEvidence(
        entry_key=row.entry_key,
        trial_id=row.trial_id,
        created_at=row.created_at,
        state=row.state,
        comparison=row.comparison,
        has_older=row.has_older,
    )


def compare(
    query: SampleQuery, a: TrialReceipt | None, b: TrialReceipt | None
) -> SampleComparison:
    inputs = environment = expectations = outputs = None
    if (
        a
        and b
        and a.state == b.state == "succeeded"
        and a.received_inputs
        and b.received_inputs
        and a.verified_environment
        and b.verified_environment
        and a.actual is not None
        and b.actual is not None
    ):
        # The receiver independently attests arguments.json and each original.
        inputs = inputs_fingerprint(a.received_inputs) == inputs_fingerprint(
            b.received_inputs
        )
        environment = a.verified_environment == b.verified_environment
        if inputs:
            outputs = digest(a.actual) == digest(b.actual)
            if a.expected is not None and b.expected is not None:
                expectations = digest(a.expected) == digest(b.expected)
    return SampleComparison(
        query=query,
        baseline=_summary(a),
        candidate=_summary(b),
        same_inputs=inputs,
        same_environment=environment,
        same_expectations=expectations,
        same_outputs=outputs,
    )


async def review(
    repo: WorkbenchStore, owner: str, query: SampleQuery
) -> SampleComparison:
    baseline = ProgramTarget(
        source_id=query.source_id,
        version=query.baseline_version,
        digest=query.baseline_digest,
    )
    candidate = ProgramTarget(
        source_id=query.source_id, version=query.version, digest=query.digest
    )
    async with repo.transaction():
        # Authorize both versions before revealing even the existence of trials.
        for pin in sorted((baseline, candidate), key=lambda item: item.version):
            row = await repo.source_metadata(
                owner, pin.source_id, pin.version, pin.digest
            )
            if row.kind != "script" or not row.program_contract:
                raise NotFound("Program version not found")
        a = await history(repo, owner, baseline, before=query.older_baseline)
        b = await history(repo, owner, candidate, before=query.older_candidate)
        if (a and a.source != baseline) or (b and b.source != candidate):
            raise NotFound("Program trial not found")
        return compare(query, a, b)
