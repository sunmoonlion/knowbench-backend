"""Private Link evidence, always under an owner-scoped business call lock."""

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.workbench.capabilities import CapabilityError, CapabilityOutcomeUnknown

# Do not return routing identity, the challenge, control permissions or the result.
LINK_PROGRESS = """
    (SELECT jsonb_build_object(
        'generation', l.request->'generation', 'expires', l.request->'task'->'expires',
        'revision', COALESCE(l.receipt->'revision', '0'::jsonb),
        'status', COALESCE(l.receipt->>'status','submitted'),
        'reason', COALESCE(l.receipt->>'reason','none'),
        'events', COALESCE(l.receipt->'events','[]'::jsonb),
        'control', l.control, 'control_revision', l.control_revision,
        'recorded_at', l.recorded_at
    ) FROM workbench_link_actions l WHERE l.call_id=c.id) AS local_progress
"""


class LinkActions:
    session: AsyncSession

    async def claim_link(self, owner, request):
        result = await self.session.execute(
            text("""
            INSERT INTO workbench_link_actions(call_id,request)
            SELECT id,CAST(:request AS jsonb) FROM workbench_calls
            WHERE id=:id AND owner_actor_id=:o AND status='dispatching'
                AND digest=:digest AND session_id=:sid
            ON CONFLICT DO NOTHING RETURNING call_id
        """),
            dict(
                o=owner,
                id=request.action_id,
                sid=request.task.session_id,
                request=request.model_dump_json(),
                digest=request.task.request_digest,
            ),
        )
        if result.scalar_one_or_none() is None:
            raise CapabilityOutcomeUnknown("Check the original Link action")

    async def link_action(self, owner, call_id):
        result = await self.session.execute(
            text("""
            SELECT l.* FROM workbench_link_actions l JOIN workbench_calls c ON l.call_id=c.id
            WHERE c.id=:id AND c.owner_actor_id=:o FOR UPDATE OF l
        """),
            dict(id=call_id, o=owner),
        )
        row = result.mappings().one_or_none()
        if not row:
            raise CapabilityError("No Link action for this call")
        return dict(row)

    async def control_link(self, call_id, revision, control):
        result = await self.session.execute(
            text("""
            UPDATE workbench_link_actions SET control=:control,
            control_revision=control_revision+1,recorded_at=clock_timestamp()
            WHERE call_id=:id AND control_revision=:revision AND control!='stop'
            RETURNING call_id
        """),
            dict(id=call_id, control=control, revision=revision),
        )
        if result.scalar_one_or_none() is None:
            raise CapabilityError("Refresh the original Link action")

    async def permit_link_step(self, call_id, step, revision):
        result = await self.session.execute(
            text("""
            UPDATE workbench_link_actions SET permitted=array_append(permitted, CAST(:step AS text))
            WHERE call_id=:id AND control='run' AND receipt->>'status'='waiting'
                AND (receipt->>'revision')::int=:revision AND receipt->>'pending'=:step
                AND NOT (:step=ANY(permitted))
            RETURNING call_id
        """),
            dict(id=call_id, step=step, revision=revision),
        )
        if result.scalar_one_or_none() is None:
            raise CapabilityError("Link step already permitted or withdrawn")

    async def save_link_receipt(self, call_id, receipt):
        await self.session.execute(
            text("""
            UPDATE workbench_link_actions SET receipt=CAST(:receipt AS jsonb),
                recorded_at=clock_timestamp() WHERE call_id=:id
        """),
            dict(id=call_id, receipt=json.dumps(receipt)),
        )
