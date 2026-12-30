"""Keep the observed engine selection on the original dispatch only."""

from alembic import op

revision = "20261230_0175"
down_revision = "20261230_0174"


def upgrade() -> None:
    op.execute(r"""
        ALTER TABLE workbench_turn_claims ADD COLUMN engine_use jsonb
        CHECK (engine_use IS NULL OR (
          dispatch_started_at IS NOT NULL AND jsonb_typeof(engine_use)='object'
          AND jsonb_exists_all(engine_use,ARRAY['release','codex','handshake_at','link','thread'])
          AND engine_use - ARRAY['release','codex','handshake_at','link','thread'] = '{}'::jsonb
          AND jsonb_typeof(engine_use->'release')='string' AND engine_use->>'release' ~ '^[a-f0-9]{64}$'
          AND jsonb_typeof(engine_use->'codex')='string' AND engine_use->>'codex' ~ '^[0-9]+\.[0-9]+\.[0-9]+$'
          AND (engine_use->'link'='null'::jsonb OR
              (jsonb_typeof(engine_use->'link')='string' AND engine_use->>'link' ~ '^[0-9]+\.[0-9]+\.[0-9]+$'))
          AND jsonb_typeof(engine_use->'handshake_at')='string'
          AND isfinite((engine_use->>'handshake_at')::timestamptz)
          AND jsonb_typeof(engine_use->'thread')='string' AND length(btrim(engine_use->>'thread'))>0
        ))
    """)


def downgrade() -> None:
    op.execute(
        "LOCK TABLE workbench_turn_claims,workbench_attempts IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM workbench_turn_claims WHERE engine_use IS NOT NULL)
             OR EXISTS (SELECT FROM workbench_attempts WHERE refs ? 'engine_use') THEN
            RAISE EXCEPTION 'Refusing to discard dispatch engine evidence';
          END IF;
        END $$;
    """)
    op.execute("ALTER TABLE workbench_turn_claims DROP COLUMN engine_use")
