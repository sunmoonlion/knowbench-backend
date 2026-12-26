"""Durable per-source claims. The ordinary read projection never selects file bytes."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.program_inbox import OriginalReceipt

_RECEIPT = "target,basis,status,approved_at,received_at,expires_at,cleared_at,trial_task_id,program_received_at"


class ProgramInbox:
    session: AsyncSession

    async def original_receipt(self, owner, action, *, lock=False):
        row = (
            (
                await self.session.execute(
                    text(
                        f"SELECT {_RECEIPT} FROM workbench_program_inbox WHERE owner_actor_id=:o AND call_id=:id"
                        + (" FOR UPDATE" if lock else "")
                    ),
                    dict(o=owner, id=action),
                )
            )
            .mappings()
            .first()
        )
        return OriginalReceipt.model_validate(dict(row)) if row else None

    async def claim_original(self, owner, offer: OriginalReceipt):
        row = await self.session.execute(
            text("""
            INSERT INTO workbench_program_inbox(call_id,owner_actor_id,basis,target,status,expires_at)
            SELECT id,owner_actor_id,:basis,CAST(:target AS jsonb),'requesting',
                   clock_timestamp()+make_interval(mins=>:minutes)
            FROM workbench_calls WHERE id=:id AND owner_actor_id=:o AND session_id=:sid
              AND origin='managed' AND status='succeeded'
            ON CONFLICT(call_id) DO NOTHING RETURNING call_id
        """),
            dict(
                o=owner,
                id=offer.target.call_id,
                sid=offer.target.session_id,
                basis=offer.basis,
                target=offer.target.model_dump_json(),
                minutes=offer.target.retention_minutes,
            ),
        )
        return row.scalar_one_or_none() is not None

    async def update_original(
        self, owner, receipt: OriginalReceipt, status, *, sealed=None
    ):
        row = (
            (
                await self.session.execute(
                    text(f"""
            UPDATE workbench_program_inbox SET status=:status,checked_at=clock_timestamp(),
                received_at=CASE WHEN :status='staged' AND status='requesting' THEN clock_timestamp() ELSE received_at END,
                cleared_at=CASE WHEN :status IN ('expired','revoked','discarded') THEN clock_timestamp() END,
                sealed=:sealed
            WHERE call_id=:id AND owner_actor_id=:o AND status=:prior AND basis=:basis
              AND status IN ('staged','requesting')
              AND (:status <> 'staged' OR (status='requesting' AND expires_at>clock_timestamp()))
            RETURNING {_RECEIPT}
        """),
                    dict(
                        o=owner,
                        id=receipt.target.call_id,
                        status=status,
                        prior=receipt.status,
                        basis=receipt.basis,
                        sealed=sealed,
                    ),
                )
            )
            .mappings()
            .first()
        )
        return OriginalReceipt.model_validate(dict(row)) if row else None

    async def available_originals(self, owner, after, limit):
        rows = (
            await self.session.execute(
                text(f"""
            SELECT {_RECEIPT} FROM workbench_program_inbox
            WHERE owner_actor_id=:o AND status='staged' AND trial_task_id IS NULL
            AND expires_at>clock_timestamp() AND (CAST(:after AS uuid) IS NULL OR call_id>:after)
            ORDER BY call_id LIMIT :lim
        """),
                dict(o=owner, after=after, lim=limit),
            )
        ).mappings()
        return [OriginalReceipt.model_validate(dict(row)) for row in rows]

    async def assign_original(self, owner, task_id, pin):
        return (
            await self.session.execute(
                text("""
            UPDATE workbench_program_inbox i SET trial_task_id=t.id FROM workbench_tasks t
            WHERE t.id=:task AND t.owner_actor_id=:o AND t.pack_source IN ('program-trial','formal-test')
              AND i.owner_actor_id=:o AND i.call_id=:call AND i.basis=:basis
              AND i.trial_task_id IS NULL AND i.status='staged' AND i.expires_at>clock_timestamp()
            RETURNING i.call_id
        """),
                dict(o=owner, task=task_id, call=pin.target.call_id, basis=pin.basis),
            )
        ).scalar_one_or_none()

    async def sealed_input(self, owner, task_id, pin):
        return (
            await self.session.execute(
                text("""
            SELECT sealed FROM workbench_program_inbox
             WHERE owner_actor_id=:o AND call_id=:call AND basis=:basis AND trial_task_id=:task
               AND status='staged' AND expires_at>clock_timestamp()
        """),
                dict(o=owner, task=task_id, call=pin.target.call_id, basis=pin.basis),
            )
        ).scalar_one_or_none()

    async def trial_originals(self, owner, task_id):
        rows = (
            await self.session.execute(
                text(f"""
            SELECT {_RECEIPT} FROM workbench_program_inbox
             WHERE owner_actor_id=:o AND trial_task_id=:task ORDER BY call_id
        """),
                dict(o=owner, task=task_id),
            )
        ).mappings()
        return [OriginalReceipt.model_validate(dict(row)) for row in rows]

    async def release_trial_originals(self, owner, task_id, verified):
        # Stamp the whole batch once. A later confirmation preserves the original cleanup.
        await self.session.execute(
            text("""
            UPDATE workbench_program_inbox SET
               status=CASE WHEN status='staged' THEN 'discarded' ELSE status END,
               cleared_at=coalesce(cleared_at,statement_timestamp()),sealed=NULL,
               program_received_at=CASE WHEN call_id=ANY(CAST(:received AS uuid[]))
                                        THEN coalesce(program_received_at,statement_timestamp())
                                        ELSE program_received_at END
             WHERE owner_actor_id=:o AND trial_task_id=:task
               AND (status='staged' OR (cleared_at IS NOT NULL AND program_received_at IS NULL
                    AND call_id=ANY(CAST(:received AS uuid[]))))
        """),
            dict(o=owner, task=task_id, received=verified),
        )

    async def originals_to_check(self):
        rows = await self.session.execute(
            text("""
            WITH pending AS (
              SELECT call_id FROM workbench_program_inbox
               WHERE status IN ('requesting','staged') AND checked_at<=now()-interval '5 seconds'
               ORDER BY checked_at,call_id LIMIT 32 FOR UPDATE SKIP LOCKED
            )
            UPDATE workbench_program_inbox i SET checked_at=clock_timestamp()
            FROM pending p WHERE i.call_id=p.call_id RETURNING i.owner_actor_id,i.call_id
        """)
        )
        return [(row.owner_actor_id, row.call_id) for row in rows]
