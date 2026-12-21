"""Keep a version's entry choices with its original contract and task evidence."""

from alembic import op

revision = "20261221_0166"
down_revision = "20261221_0165"

CONTRACTS = (
    ("workbench_registry_sources", "program_contract", "version_program_entries"),
    ("workbench_program_drafts", "fields", "draft_program_entries"),
)


def upgrade():
    for table, column, constraint in CONTRACTS:
        op.execute(f"""
            ALTER TABLE {table} ADD CONSTRAINT {constraint}
            CHECK (CASE
              WHEN NOT COALESCE({column} ? 'alternatives', false) THEN true
              WHEN jsonb_typeof({column}->'alternatives')='array'
              THEN jsonb_array_length({column}->'alternatives') BETWEEN 1 AND 15
              ELSE false END)
        """)


def downgrade():
    op.execute("""
        LOCK TABLE workbench_registry_sources, workbench_program_drafts,
                   workbench_tasks IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_registry_sources WHERE program_contract ? 'alternatives')
        OR EXISTS (SELECT FROM workbench_program_drafts WHERE fields ? 'alternatives')
        OR EXISTS (SELECT FROM workbench_tasks
                   WHERE pack_source IN ('program-trial','turn-program')
                   AND pack_snapshot #> '{source,program_contract,alternatives}' IS NOT NULL)
        THEN RAISE EXCEPTION 'Preserve program entries and original execution evidence';
        END IF;
    END $$""")
    for table, _, constraint in CONTRACTS:
        op.drop_constraint(constraint, table, type_="check")
