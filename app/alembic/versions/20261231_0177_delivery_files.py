"""Turn the output queue into pinned workspace files and query-only history."""

import sqlalchemy as sa

from alembic import op

revision = "20261231_0177"
down_revision = "20261231_0176"


def upgrade() -> None:
    op.rename_table("workbench_task_outputs", "workbench_delivery_files")
    op.drop_index(
        "ix_workbench_task_outputs_due", table_name="workbench_delivery_files"
    )
    op.execute("""ALTER TABLE workbench_delivery_files
        DROP CONSTRAINT ck_workbench_task_outputs_status,
        DROP CONSTRAINT ck_workbench_task_outputs_written,
        ADD COLUMN operation uuid UNIQUE,
        ADD COLUMN confirmation_digest text CHECK(confirmation_digest ~ '^[a-f0-9]{64}$'),
        DROP CONSTRAINT uq_workbench_task_outputs_file,
        ALTER COLUMN status DROP DEFAULT, ALTER COLUMN run_ref DROP NOT NULL,
        ALTER COLUMN attempts DROP DEFAULT, ALTER COLUMN attempts DROP NOT NULL,
        ALTER COLUMN next_try_at DROP DEFAULT, ALTER COLUMN next_try_at DROP NOT NULL,
        ADD COLUMN artifact_id uuid REFERENCES workbench_artifacts(id),
        ADD COLUMN handback_id uuid REFERENCES workbench_artifacts(id),
        ADD UNIQUE(artifact_id)""")
    op.execute("""UPDATE workbench_delivery_files SET status='unconfirmed'
                   WHERE status='pending'""")
    op.execute("""ALTER TABLE workbench_delivery_files
        ADD CONSTRAINT delivery_result CHECK (
           (status IN ('written','saved')) = (material_id IS NOT NULL)
           AND (status IN ('saving','saved','declined')) = (operation IS NOT NULL)
           AND (status='saving') = (confirmation_digest IS NOT NULL)
           AND (status <> 'saved' OR
                (version_no > 0 AND version_no IS NOT NULL AND sha256 IS NOT NULL
                AND accepted_sha256 IS NOT NULL AND sha256=accepted_sha256))
        ),
        ADD CONSTRAINT delivery_origin CHECK (
           (status IN ('workspace','saving','saved','declined')
            AND artifact_id IS NOT NULL AND handback_id IS NOT NULL
            AND attempts IS NULL AND next_try_at IS NULL)
           OR (status IN ('unconfirmed','written','failed') AND artifact_id IS NULL
               AND handback_id IS NULL AND run_ref IS NOT NULL AND attempts IS NOT NULL AND next_try_at IS NOT NULL)
        )""")
    op.create_index("delivery_by_task", "workbench_delivery_files", ["task_id", "path"])


def downgrade() -> None:
    op.execute("LOCK TABLE workbench_delivery_files IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("""SELECT EXISTS(SELECT FROM workbench_delivery_files
             WHERE status NOT IN ('written','failed'))""")
    ):
        raise RuntimeError(
            "Preserve deliveries and unresolved receipts; never restart transfers"
        )
    op.drop_index("delivery_by_task", table_name="workbench_delivery_files")
    op.execute("""ALTER TABLE workbench_delivery_files
        DROP CONSTRAINT delivery_result, DROP COLUMN operation, DROP COLUMN confirmation_digest,
        ADD CONSTRAINT ck_workbench_task_outputs_written
           CHECK ((status='written') = (material_id IS NOT NULL)),
        DROP CONSTRAINT delivery_origin, DROP COLUMN artifact_id, DROP COLUMN handback_id,
        ALTER COLUMN run_ref SET NOT NULL, ALTER COLUMN attempts SET DEFAULT 0, ALTER COLUMN attempts SET NOT NULL,
        ALTER COLUMN next_try_at SET DEFAULT now(), ALTER COLUMN next_try_at SET NOT NULL,
        ADD CONSTRAINT uq_workbench_task_outputs_file UNIQUE(task_id,run_ref,path),
        ADD CONSTRAINT ck_workbench_task_outputs_status CHECK (status IN ('written','failed'))""")
    # A rollback may expose historical reads only. Fail closed even for an old runner.
    op.rename_table("workbench_delivery_files", "workbench_task_outputs")
    op.create_index(
        "ix_workbench_task_outputs_due",
        "workbench_task_outputs",
        ["next_try_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )
