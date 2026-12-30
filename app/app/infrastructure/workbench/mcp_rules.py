"""Versioned technical evidence and effective per-operation permissions."""

from datetime import UTC, datetime

from sqlalchemy import text

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.mcp_reviews import (
    AdmittedOperation,
    Evidence,
    Filing,
    Modes,
    ReviewOption,
)
from app.domain.workbench.mcp_services import verify_operations
from app.domain.workbench.tool_operations import OperationCatalog


class EvidenceExpired(ValueError):
    """The evidence expired before any rule was inserted."""


async def lock_service(db, spec):
    # Also taken by deployment changes. Readers at dispatch lock the deployment row.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k,119))"),
        dict(k=str(spec.service_id)),
    )
    await db.execute(
        text("""SELECT revision FROM workbench_mcp_deployments
        WHERE service_id=:id AND environment=:env ORDER BY revision DESC LIMIT 1 FOR UPDATE"""),
        dict(id=spec.service_id, env=spec.environment),
    )


def validate_filing(spec, batch: Filing):
    if (
        not spec
        or batch.service_id != spec.service_id
        or batch.config_digest != spec.fingerprint
    ):
        raise ValueError("Service configuration changed")
    operations = tuple(rule.policy for rule in batch.rules)
    OperationCatalog(operations)
    verify_operations([spec], operations)
    return [rule.proof(spec) for rule in batch.rules]


async def file_rules(db, spec, batch: Filing, *, check=False):
    proofs = validate_filing(spec, batch)
    if not check:
        await lock_service(db, spec)
        if any(rule.expires_at <= datetime.now(UTC) for rule in batch.rules):
            raise EvidenceExpired("Review evidence expired")
        await db.execute(
            text("""INSERT INTO workbench_mcp_operation_rules
            (service_id,environment,revision,config_digest,native_name,rule_digest,evidence)
            VALUES(:service,:env,:rev,:basis,:name,:proof,CAST(:evidence AS jsonb))
            ON CONFLICT(rule_digest) DO NOTHING"""),
            [
                dict(
                    service=spec.service_id,
                    env=spec.environment,
                    rev=spec.revision,
                    basis=spec.fingerprint,
                    name=rule.policy.tool_name,
                    proof=proof,
                    evidence=rule.model_dump_json(),
                )
                for rule, proof in zip(batch.rules, proofs, strict=True)
            ],
        )
    current = await rules(db, [spec])
    # A repeated file must never re-activate a superseded proposal.
    return set(proofs).issubset({r.rule_digest for r in current})


async def rules(db, specs, *, enabled_only=False):
    if not specs:
        return []
    return (
        (
            await db.execute(
                text("""
        SELECT r.*,e.receipt_id,e.agent,e.direct,e.attempt
        FROM (
            SELECT DISTINCT ON (service_id,environment,revision,config_digest,native_name) id
            FROM workbench_mcp_operation_rules WHERE config_digest=ANY(CAST(:pins AS text[]))
            ORDER BY service_id,environment,revision,config_digest,native_name,id DESC
        ) latest JOIN workbench_mcp_operation_rules r USING(id) LEFT JOIN LATERAL (
            SELECT i.receipt_id,i.agent,i.direct,c.attempt
            FROM workbench_mcp_operation_decisions i
            JOIN workbench_mcp_review_receipts c ON c.id=i.receipt_id
            WHERE i.rule_id=r.id ORDER BY i.receipt_id DESC LIMIT 1
        ) e ON TRUE
        WHERE NOT :enabled_only OR e.agent OR e.direct"""),
                dict(
                    pins=[spec.fingerprint for spec in specs], enabled_only=enabled_only
                ),
            )
        )
        .mappings()
        .all()
    )


def checked(row, spec) -> Evidence:
    evidence = Evidence.model_validate(row.evidence)
    policy = evidence.policy
    if (
        row.service_id != spec.service_id
        or row.environment != spec.environment
        or row.config_digest != spec.fingerprint
        or row.revision != spec.revision
        or row.rule_digest != evidence.proof(spec)
        or row.native_name != policy.tool_name
        or policy.service_url != spec.url
    ):
        raise CapabilityError("Invalid MCP review reference")
    return evidence


async def interactive_policies(db, spec):
    """For preparing a deployment only. No authority to dispatch any action."""
    policies = tuple(checked(row, spec).policy for row in await rules(db, [spec]))
    try:
        verify_operations([spec], policies)
    except ValueError:
        return ()
    return policies


def option(row, spec, descriptor, attempt):
    evidence = checked(row, spec)
    op = evidence.policy
    if op.descriptor_digest != descriptor:
        return None
    return ReviewOption(
        rule_digest=row.rule_digest,
        version=op.version,
        operation=op.operation,
        effect=op.effect,
        location=op.location or "remote",
        resource_roles=[r.resource_role for r in op.resources],
        result_fields=list(op.read_result_fields),
        report=evidence.report,
        report_digest=evidence.report_digest,
        recovery=evidence.recovery,
        expires_at=evidence.expires_at,
        expired=evidence.expires_at <= datetime.now(UTC),
        zero_cost=op.formal_execution_cost is not None,
        supported=Modes(agent=evidence.agent, direct=evidence.direct),
        previous=row.receipt_id,
        enabled=Modes(
            agent=row.attempt == attempt and bool(row.agent),
            direct=row.attempt == attempt and bool(row.direct),
        ),
    )


async def admitted(db, directory, *, rows=None):
    """Never merge account discoveries. Only use the last receipt for this public revision."""
    if not directory:
        return ()
    if rows is None:
        rows = await rules(db, list(directory.values()), enabled_only=True)
    if not rows:
        return ()
    from app.infrastructure.workbench.mcp_discovery import public_listings

    listings = await public_listings(db, list(directory.values()))
    attempts = {
        key: row["id"] for key, row in listings.items() if row["status"] == "complete"
    }
    active = []
    now = datetime.now(UTC)
    for row in rows:
        if not (row.agent or row.direct) or row.attempt != attempts.get(row.service_id):
            continue
        spec = directory[row.service_id]
        evidence = checked(row, spec)
        if (
            evidence.expires_at <= now
            or (row.direct and not evidence.direct)
            or (row.agent and not evidence.agent)
        ):
            continue
        active.append(
            AdmittedOperation(
                **evidence.policy.model_dump(),
                decision=row.receipt_id,
                rule_digest=row.rule_digest,
                expires_at=evidence.expires_at,
                modes=Modes(agent=row.agent, direct=row.direct),
            )
        )
    return tuple(active)
