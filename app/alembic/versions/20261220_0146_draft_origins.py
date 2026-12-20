"""Treat every previous draft value as author-entered. Preserve closed receipts."""

import hashlib
import json

import sqlalchemy as sa

from alembic import op

revision = "20261220_0146"
down_revision = "20261220_0145"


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
        fields = dict(
            row.fields, filename=None, manual=sorted(set(row.fields) - {"content"})
        )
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
        ALTER TABLE workbench_program_drafts ADD CONSTRAINT draft_field_origins
        CHECK (fields IS NULL OR (fields ? 'filename' AND fields ? 'manual'
            AND jsonb_typeof(fields->'manual')='array'))
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_program_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_program_drafts WHERE fields IS NOT NULL) THEN
            RAISE EXCEPTION 'Preserve authorship of open program drafts';
        END IF;
    END $$""")
    op.execute(
        "ALTER TABLE workbench_program_drafts DROP CONSTRAINT draft_field_origins"
    )
