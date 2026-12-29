"""Keep native funding evidence immutable and project only finished metering records."""

import hashlib
import json
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from alembic import op

revision = "20261230_0170"
down_revision = "20261230_0169"


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _record(call, quote, native):
    if str(call) != native["run_id"] or not quote:
        raise ValueError("Unrelated script measurement")
    UUID(native["job_uid"])
    UUID(native["pod_uid"])
    base = {"run_id", "job_uid", "pod_uid"}
    if set(native) == base | {"reason"} and native["reason"] in {
        "unscheduled",
        "ErrImagePull",
        "ImagePullBackOff",
        "CreateContainerConfigError",
    }:
        state = "not_started"
    elif (
        set(native) == base | {"container_id", "started_at", "finished_at"}
        and native["container_id"]
    ):
        start, end = (
            datetime.fromisoformat(native[k]) for k in ("started_at", "finished_at")
        )
        if not start.tzinfo or not end.tzinfo or start > end:
            raise ValueError("Invalid metered interval")
        state = "ended"
    else:
        raise ValueError("Inspect the original script charge before upgrading")
    return dict(
        run_id=str(call),
        quote_digest=_digest(quote),
        state=state,
        unit="container_second",
        started_at=native.get("started_at"),
        finished_at=native.get("finished_at"),
        evidence=native,
        evidence_digest=_digest(native),
    )


def _lock():
    op.execute("""LOCK TABLE workbench_calls, workbench_budget_ledger,
       workbench_environment_checks IN SHARE ROW EXCLUSIVE MODE""")


def upgrade():
    _lock()
    db = op.get_bind()
    if db.scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM workbench_environment_checks WHERE completed_at IS NULL)
        OR EXISTS (SELECT FROM workbench_calls c
          WHERE c.detail->>'execution_kind' IN ('skill_script','registry_script','formal_script')
          AND (c.status IN ('pending_dispatch','dispatching')
            OR c.detail->>'script_cleanup_pending'='true'
            OR (c.status='unknown' AND c.detail->>'execution_kind'<>'skill_script'
                AND NOT EXISTS (SELECT FROM workbench_budget_ledger l
                   WHERE l.script_call_id=c.id AND l.entry='consume'))))
        OR EXISTS (SELECT FROM workbench_budget_ledger h
           WHERE h.script_call_id IS NOT NULL AND h.entry='reserve' AND NOT EXISTS
              (SELECT FROM workbench_budget_ledger d WHERE d.script_call_id=h.script_call_id
               AND d.entry='consume'))
    """)
    ):
        raise RuntimeError(
            "Reconcile original script reservations, jobs and cleanup before cutover"
        )
    rows = db.execution_options(stream_results=True).execute(
        sa.text("""
        SELECT b.id,b.script_call_id,h.script_evidence AS quote,b.script_evidence->'meter' AS native
        FROM workbench_budget_ledger b LEFT JOIN workbench_budget_ledger h
          ON h.script_call_id=b.script_call_id AND h.entry='reserve'
        WHERE b.script_call_id IS NOT NULL AND b.entry IN ('consume','release')
          AND b.script_evidence ? 'meter'
    """)
    )
    db.execution_options(stream_results=False)
    for chunk in rows.mappings().partitions(256):
        db.execute(
            sa.text("""
            UPDATE workbench_budget_ledger SET script_evidence=jsonb_set(
                script_evidence,'{meter}',CAST(:record AS jsonb)) WHERE id=:id
        """),
            [
                dict(
                    id=r["id"],
                    record=json.dumps(
                        _record(r["script_call_id"], r["quote"], r["native"])
                    ),
                )
                for r in chunk
            ],
        )


def downgrade():
    _lock()
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (SELECT FROM workbench_calls WHERE detail ? 'script_executor_digest'
                         OR detail->'script_quote' ? 'executor_digest')
    """)
    ):
        raise RuntimeError("Keep execution receipts bound to their original revision")
    op.execute("""
        UPDATE workbench_budget_ledger SET script_evidence=jsonb_set(
            script_evidence,'{meter}',script_evidence#>'{meter,evidence}')
        WHERE script_call_id IS NOT NULL AND entry IN ('consume','release')
        AND script_evidence#>'{meter,evidence}' IS NOT NULL
    """)
