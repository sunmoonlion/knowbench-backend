"""Owner-only projection of bounded program assistance and its adoption receipt."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.errors import IdempotencyConflict, NotFound


class ProgramProposals:
    session: AsyncSession

    async def lock_program_operation(self, owner, operation):
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,147))"),
            dict(key=f"{owner}:{operation}"),
        )

    async def program_request(
        self, owner, draft, *, operation=None, basis=None, before=None
    ):
        # Display a single candidate, with a stable cursor over older requests.
        args = dict(owner=owner, draft=str(draft))
        if operation:
            condition = "AND idempotency_key=:operation"
            args["operation"] = str(operation)
        elif basis:
            condition = "AND pack_snapshot#>>'{request,basis}'=:basis"
            args["basis"] = basis
        elif before:
            condition = """AND (created_at,id)<(
                      SELECT created_at,id FROM workbench_tasks
                      WHERE owner_actor_id=:owner AND pack_source='program-assist'
                        AND pack_snapshot->>'draft_id'=:draft AND idempotency_key=:before)"""
            args["before"] = str(before)
        else:
            condition = ""
        row = (
            (
                await self.session.execute(
                    text(
                        """
            SELECT * FROM workbench_tasks
            WHERE owner_actor_id=:owner AND pack_source='program-assist'
              AND pack_snapshot->>'draft_id'=:draft
        """
                        + condition
                        + " ORDER BY created_at DESC,id DESC LIMIT 1"
                    ),
                    args,
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row and operation:
            raise NotFound("Program request not found")
        return dict(row) if row else None

    async def program_decision(self, owner, draft, task_id):
        return (
            (
                await self.session.execute(
                    text("""
            SELECT decision_id,request_digest,applied_revision
            FROM workbench_program_proposal_decisions
            WHERE owner_actor_id=:owner AND draft_id=:draft AND task_id=:task
        """),
                    dict(owner=owner, draft=draft, task=task_id),
                )
            )
            .mappings()
            .one_or_none()
        )

    async def record_program_choice(
        self, owner, draft, task_id, decision, request_digest, revision
    ):
        saved = await self.session.scalar(
            text("""
            INSERT INTO workbench_program_proposal_decisions
            (task_id,owner_actor_id,draft_id,decision_id,request_digest,applied_revision)
            VALUES (:task,:owner,:draft,:decision,:request_digest,:revision)
            ON CONFLICT DO NOTHING RETURNING task_id
        """),
            dict(
                task=task_id,
                owner=owner,
                draft=draft,
                decision=decision,
                request_digest=request_digest,
                revision=revision,
            ),
        )
        if not saved:
            raise IdempotencyConflict("Check the original proposal decision")
