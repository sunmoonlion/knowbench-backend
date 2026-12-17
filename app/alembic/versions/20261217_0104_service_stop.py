"""Track the outcome of stopping a service referral independently of original work."""

from alembic import op

revision = "20261217_0104"
down_revision = "20261217_0103"
EVENTS = """'report','claim','handover','revoked','expired','conflict',
             'ask','answer','withdraw','finding','close','decline'"""


def upgrade():
    op.execute(f"""
       ALTER TABLE runtime_issue_event DROP CONSTRAINT runtime_issue_event_action_check,
         ADD CONSTRAINT runtime_issue_event_action_check CHECK (action IN ({EVENTS},'cancel'))
    """)
    op.execute("""
       ALTER TABLE runtime_service ADD COLUMN stop uuid UNIQUE,
         ADD COLUMN stop_result text CHECK(stop_result IN ('stopped','decided','shared','changed')),
         ADD COLUMN stop_at timestamptz,
         ADD COLUMN stop_revision bigint,
         ADD CHECK (num_nonnulls(stop,stop_result,stop_at,stop_revision) IN (0,4)),
         ADD FOREIGN KEY (issue_id,stop_revision) REFERENCES runtime_issue_event(issue_id,revision)
    """)


def downgrade():
    op.execute("""
      DO $$ BEGIN
        LOCK TABLE runtime_service IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT FROM runtime_service WHERE stop IS NOT NULL) THEN
          RAISE EXCEPTION 'Preserve professional stop receipts';
        END IF;
      END $$
    """)
    op.execute("""
      ALTER TABLE runtime_service DROP COLUMN stop,DROP COLUMN stop_result,
         DROP COLUMN stop_at,DROP COLUMN stop_revision
    """)
    op.execute(f"""
       ALTER TABLE runtime_issue_event DROP CONSTRAINT runtime_issue_event_action_check,
         ADD CONSTRAINT runtime_issue_event_action_check CHECK (action IN ({EVENTS}))
    """)
