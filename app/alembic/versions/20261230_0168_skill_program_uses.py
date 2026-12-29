"""Validate new Skill program uses without rewriting old editions or receipts."""

from alembic import op

revision = "20261230_0168"
down_revision = "20261222_0167"


def upgrade():
    op.execute("""
    CREATE FUNCTION require_skill_program_uses() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE uses jsonb := NEW.detail->'program_requirements';
    BEGIN
      IF TG_OP='UPDATE' AND uses IS NOT DISTINCT FROM OLD.detail->'program_requirements' THEN
        RETURN NEW;
      END IF;
      IF EXISTS (
        SELECT FROM jsonb_array_elements(uses) item
        WHERE jsonb_typeof(item->'entry') IS DISTINCT FROM 'string'
          OR length(btrim(item->>'entry')) NOT BETWEEN 1 AND 200
          OR NOT (item ? 'trigger')
          OR NOT (item->'trigger' = 'null'::jsonb OR
              (jsonb_typeof(item->'trigger')='string' AND length(btrim(item->>'trigger')) BETWEEN 1 AND 300))
      ) OR EXISTS (
        SELECT FROM jsonb_array_elements(uses) item
        GROUP BY item->>'source_id',item->>'version',item->>'entry',item->>'purpose',item->>'trigger'
        HAVING count(*)>1
      ) OR EXISTS (
        SELECT FROM jsonb_array_elements(uses) item
        GROUP BY item->>'source_id',item->>'version'
        HAVING count(DISTINCT (item->>'digest',item->>'contract_digest'))>1
      ) THEN
        RAISE EXCEPTION 'Invalid Skill program use' USING ERRCODE='23514';
      END IF;
      RETURN NEW;
    END $$;
    """)
    op.execute("""
    CREATE TRIGGER validate_skill_program_uses BEFORE INSERT OR UPDATE OF detail
      ON workbench_capability_assets FOR EACH ROW
      WHEN (NEW.detail ? 'program_requirements')
      EXECUTE FUNCTION require_skill_program_uses()
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_capability_assets IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM workbench_capability_assets
                       WHERE jsonb_path_exists(detail,'$.program_requirements[*].entry'))
            THEN RAISE EXCEPTION 'Preserve Skill program entries, uses and conditions'; END IF;
        END $$;
    """)
    op.execute(
        "DROP TRIGGER validate_skill_program_uses ON workbench_capability_assets"
    )
    op.execute("DROP FUNCTION require_skill_program_uses()")
