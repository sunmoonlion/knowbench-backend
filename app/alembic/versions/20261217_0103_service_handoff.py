"""Route a consented service question to the original runtime queue."""

from alembic import op

revision = "20261217_0103"
down_revision = "20261216_0102"

ORIGINAL = """
 (task_id IS NOT NULL AND task_revision IS NOT NULL AND step_index IS NOT NULL
    AND turn_request_id IS NULL AND source_session IS NULL) OR
 (task_id IS NULL AND task_revision IS NULL AND step_index IS NULL
    AND turn_request_id IS NOT NULL AND attempt_id IS NULL)
"""
ACTIONS = """'report','claim','handover','revoked','expired','conflict',
             'ask','answer','withdraw','finding','close'"""


def upgrade():
    op.execute(f"""
       ALTER TABLE runtime_issue DROP CONSTRAINT runtime_issue_one_origin,
          ADD COLUMN location_kind text CHECK(location_kind IN ('project','conversation','interaction')),
          ADD COLUMN location_id uuid, ADD COLUMN location_version char(64),
          ADD CONSTRAINT runtime_issue_one_origin CHECK (
            (num_nonnulls(location_kind,location_id,location_version)=0 AND ({ORIGINAL}))
            OR (num_nonnulls(location_kind,location_id,location_version)=3 AND
                num_nonnulls(task_id,task_revision,step_index,turn_request_id,source_session,attempt_id)=0))
    """)
    op.execute("""
        CREATE UNIQUE INDEX runtime_location_open ON runtime_issue
           (owner_id,location_kind,location_id,location_version,category)
           WHERE location_id IS NOT NULL AND closed_at IS NULL
    """)
    op.execute(f"""
        ALTER TABLE runtime_issue_event DROP CONSTRAINT runtime_issue_event_action_check,
        ADD CONSTRAINT runtime_issue_event_action_check CHECK(action IN ({ACTIONS},'decline'))
    """)
    op.execute("""
        CREATE TABLE runtime_service (
          source text NOT NULL CHECK(source='knowservice'),
          work uuid NOT NULL, revision bigint NOT NULL CHECK(revision>0),
          address jsonb NOT NULL, digest char(64) NOT NULL,
          refusal text CHECK(refusal IN ('changed','unsupported','ended')),
          issue_id uuid, start_revision bigint,
          received timestamptz NOT NULL DEFAULT clock_timestamp(),
          PRIMARY KEY(source,work,revision),
          FOREIGN KEY(issue_id,start_revision) REFERENCES runtime_issue_event(issue_id,revision),
          CHECK ((refusal IS NOT NULL AND issue_id IS NULL AND start_revision IS NULL)
              OR (refusal IS NULL AND issue_id IS NOT NULL AND start_revision IS NOT NULL))
        )
    """)
    op.execute("CREATE INDEX service_issue_links ON runtime_service(issue_id)")


def downgrade():
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE runtime_service, runtime_issue, runtime_issue_event IN ACCESS EXCLUSIVE MODE;
            IF EXISTS(SELECT FROM runtime_service) OR EXISTS(SELECT FROM runtime_issue WHERE location_id IS NOT NULL)
              OR EXISTS(SELECT FROM runtime_issue_event WHERE action='decline') THEN
                RAISE EXCEPTION 'Preserve all service references and receipts';
            END IF;
        END $$
    """)
    op.drop_table("runtime_service")
    op.execute(f"""
        ALTER TABLE runtime_issue_event DROP CONSTRAINT runtime_issue_event_action_check,
        ADD CONSTRAINT runtime_issue_event_action_check CHECK(action IN ({ACTIONS}))
    """)
    op.execute(f"""
        ALTER TABLE runtime_issue DROP CONSTRAINT runtime_issue_one_origin,
           DROP COLUMN location_kind,DROP COLUMN location_id,DROP COLUMN location_version,
           ADD CONSTRAINT runtime_issue_one_origin CHECK ({ORIGINAL})
    """)
