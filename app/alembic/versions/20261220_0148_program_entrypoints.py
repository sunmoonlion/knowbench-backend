"""Pin the existing file launch on open drafts. Keep closed decisions intact."""

import hashlib
import json

import sqlalchemy as sa

from alembic import op

revision = "20261220_0148"
down_revision = "20261220_0147"


def _stamp(row, fields):
    origin = (
        dict(
            source_id=str(row.origin_id),
            version=row.origin_version,
            digest=row.origin_digest,
        )
        if row.origin_id
        else None
    )
    payload = [
        str(row.owner_actor_id),
        str(row.draft_id),
        dict(origin=origin, revision=row.revision - 1, fields=fields),
    ]
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def upgrade():
    op.execute("LOCK TABLE workbench_program_drafts IN ACCESS EXCLUSIVE MODE")
    db = op.get_bind()
    # Do not bless an altered draft, even during a format change.
    rows = db.execute(
        sa.text("""
        SELECT * FROM workbench_program_drafts WHERE fields IS NOT NULL
    """)
    )
    for row in rows:
        if _stamp(row, row.fields) != row.stamp:
            raise ValueError("Review altered program draft before migration")
        fields = dict(row.fields, launch={"kind": "script_file"})
        db.execute(
            sa.text("""
            UPDATE workbench_program_drafts SET fields=CAST(:fields AS jsonb), stamp=:stamp
            WHERE owner_actor_id=:owner AND draft_id=:draft
        """),
            dict(
                owner=row.owner_actor_id,
                draft=row.draft_id,
                fields=json.dumps(fields),
                stamp=_stamp(row, fields),
            ),
        )
    op.execute("""
        ALTER TABLE workbench_program_drafts ADD CONSTRAINT draft_launch
        CHECK (fields IS NULL OR (fields ? 'launch'
            AND jsonb_typeof(fields->'launch')='object'
            AND fields->'launch' ? 'kind'
            AND fields->'launch'->>'kind' IN ('script_file','cli','function')))
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_drafts WHERE fields IS NOT NULL)
        OR EXISTS (SELECT FROM workbench_registry_sources
                   WHERE program_contract->'entrypoint'->>'kind' IN ('cli','function')) THEN
            RAISE EXCEPTION 'Preserve program entrypoints and draft decisions';
        END IF;
    END $$""")
    op.execute("ALTER TABLE workbench_program_drafts DROP CONSTRAINT draft_launch")
