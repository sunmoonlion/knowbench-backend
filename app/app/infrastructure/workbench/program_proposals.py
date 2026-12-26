"""Owner-only projection of bounded program assistance and its adoption receipt."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.program_assistance import ProposalDecision, SavedExplanation
from app.domain.workbench.errors import IdempotencyConflict, NotFound, StaleStateVersion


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
        row = (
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
        return ProposalDecision.model_validate(dict(row)) if row is not None else None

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

    async def explanation_permission(
        self, owner, *, operation=None, draft=None, revision=None
    ):
        if operation:
            condition = "operation_id=:operation"
            args = dict(operation=operation)
        else:
            condition = "draft_id=:draft AND revision=:revision"
            args = dict(draft=draft, revision=revision)
        row = (
            (
                await self.session.execute(
                    text(
                        """
                SELECT *, expires_at <= clock_timestamp() AS expired
                FROM workbench_explanation_permissions
                WHERE owner_actor_id=:owner AND """
                        + condition
                        + " ORDER BY granted_at DESC LIMIT 1"
                    ),
                    dict(owner=owner, **args),
                )
            )
            .mappings()
            .one_or_none()
        )
        return SavedExplanation.model_validate(dict(row)) if row is not None else None

    async def explanation_started(self, owner, draft, revision):
        return await self.session.scalar(
            text("""
            SELECT EXISTS (SELECT FROM workbench_tasks
                WHERE owner_actor_id=:owner AND pack_source='program-assist'
                  AND pack_snapshot->>'draft_id'=:draft
                  AND pack_snapshot#>>'{request,revision}'=:revision
                  AND pack_snapshot#>>'{request,action}'='explain')
        """),
            dict(owner=owner, draft=str(draft), revision=str(revision)),
        )

    async def permit_explanation(self, owner, draft, approval, offer):
        await self.session.execute(
            text("""
            INSERT INTO workbench_explanation_permissions
                (owner_actor_id,draft_id,operation_id,revision,stamp,first_line,last_line,offer,expires_at)
            VALUES (:owner,:draft,:operation,:revision,:stamp,:first,:last,
                    CAST(:offer AS jsonb),statement_timestamp()+interval '24 hours')
        """),
            dict(
                owner=owner,
                draft=draft,
                operation=approval.operation_id,
                revision=approval.revision,
                stamp=approval.stamp,
                first=approval.first_line,
                last=approval.last_line,
                offer=json.dumps(offer.model_dump(exclude={"material"})),
            ),
        )

    async def use_explanation(self, owner, draft, operation, task):
        used = await self.session.scalar(
            text("""
            UPDATE workbench_explanation_permissions SET task_id=:task
            WHERE owner_actor_id=:owner AND draft_id=:draft AND operation_id=:operation
              AND withdrawn_at IS NULL AND expires_at>clock_timestamp() AND task_id IS NULL
            RETURNING operation_id
        """),
            dict(owner=owner, draft=draft, operation=operation, task=task),
        )
        if not used:
            raise StaleStateVersion("Explanation permission is no longer available")

    async def withdraw_explanation(self, owner, draft, operation):
        await self.session.execute(
            text("""
            UPDATE workbench_explanation_permissions SET withdrawn_at=clock_timestamp()
            WHERE owner_actor_id=:owner AND draft_id=:draft AND operation_id=:operation
              AND withdrawn_at IS NULL
        """),
            dict(owner=owner, draft=draft, operation=operation),
        )
