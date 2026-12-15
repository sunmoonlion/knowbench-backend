"""Keep the exact native thread used at dispatch, never backfill old claims."""

from alembic import op

revision = "20261216_0090"
down_revision = "20261216_0089"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE workbench_turn_claims
            ADD COLUMN native_binding jsonb,
            ADD COLUMN lookup_attempts smallint NOT NULL DEFAULT 0 CHECK (lookup_attempts BETWEEN 0 AND 3),
            ADD COLUMN lookup_after timestamptz,
            ADD COLUMN lookup_generation uuid,
            ADD COLUMN recovered_at timestamptz,
            ADD CONSTRAINT turn_lookup_bound CHECK (
                (lookup_attempts=0 AND lookup_generation IS NULL AND lookup_after IS NULL AND recovered_at IS NULL)
                OR (lookup_attempts>0 AND lookup_generation IS NOT NULL AND lookup_after IS NOT NULL
                    AND outcome IS NOT DISTINCT FROM 'check' AND native_binding IS NOT NULL))
    """)
    op.execute("""
        CREATE INDEX ix_turn_claim_lookup ON workbench_turn_claims (sandbox_id,lookup_after,closed_at)
        WHERE outcome='check' AND native_binding IS NOT NULL AND lookup_attempts<3 AND recovered_at IS NULL
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE workbench_turn_claims IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_turn_claims WHERE native_binding IS NOT NULL) THEN
                RAISE EXCEPTION 'Keep the original native dispatch evidence';
            END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE workbench_turn_claims DROP CONSTRAINT turn_lookup_bound,
            DROP COLUMN native_binding, DROP COLUMN lookup_attempts, DROP COLUMN lookup_after,
            DROP COLUMN lookup_generation, DROP COLUMN recovered_at
    """)
