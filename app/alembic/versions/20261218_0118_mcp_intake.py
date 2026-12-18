"""Separate service requests, staff decisions, deployment and delivery receipts."""

from alembic import op

revision = "20261218_0118"
down_revision = "20261218_0117"


def upgrade():
    op.execute("""
      CREATE TABLE workbench_mcp_requests (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        owner_actor_id uuid NOT NULL,
        name text NOT NULL, documentation text NOT NULL,
        submitted_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        revision bigint NOT NULL DEFAULT 1 CHECK(revision>0),
        state text NOT NULL DEFAULT 'submitted'
            CHECK (state IN ('submitted','reviewing','accepted','declined')),
        reviewer uuid, public_reason text, service_id uuid,
        CHECK ((state='submitted')=(reviewer IS NULL)),
        CHECK (state='accepted' OR service_id IS NULL),
        CHECK ((state IN ('accepted','declined'))=(public_reason IS NOT NULL))
      )
    """)
    for fields, name in (
        ("owner_actor_id", "owner"),
        ("state", "state"),
        ("reviewer", "reviewer"),
        ("service_id", "service"),
    ):
        op.execute(
            f"CREATE INDEX mcp_request_{name} ON workbench_mcp_requests ({fields},submitted_at DESC,id DESC)"
        )
    op.execute("""
      CREATE TABLE workbench_mcp_events (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        request_id uuid NOT NULL REFERENCES workbench_mcp_requests(id),
        revision bigint NOT NULL, operation_id uuid NOT NULL,
        actor_id uuid NOT NULL, role text NOT NULL, policy text NOT NULL,
        request_digest text NOT NULL,
        action text NOT NULL CHECK (action IN ('submit','claim','transfer','accept','decline','link')),
        reviewer uuid, internal_note text, service_id uuid, check_id uuid, target_check_id uuid,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE(request_id,revision), UNIQUE(actor_id,operation_id)
      )
    """)
    op.execute("""
      CREATE TABLE workbench_mcp_notices (
        event_id uuid NOT NULL REFERENCES workbench_mcp_events(id),
        audience text NOT NULL CHECK (audience IN ('review','owner','operations')),
        received_at timestamptz, PRIMARY KEY(event_id,audience)
      )
    """)
    op.execute("""
      CREATE INDEX mcp_notice_pending ON workbench_mcp_notices(audience,event_id) WHERE received_at IS NULL
    """)
    op.execute("""
      CREATE TABLE workbench_mcp_deployments (
        service_id uuid NOT NULL, environment text NOT NULL, revision bigint NOT NULL CHECK (revision>0),
        config_digest text NOT NULL, status text NOT NULL
            CHECK (status IN ('checking','ready','failed','stopped','unknown')),
        started_at timestamptz NOT NULL DEFAULT now(), checked_at timestamptz,
        attempt uuid NOT NULL UNIQUE, actor_id uuid NOT NULL, request_id uuid NOT NULL REFERENCES workbench_mcp_requests(id),
        fault text,
        PRIMARY KEY(service_id, environment, revision)
      )
    """)
    op.execute("""
      CREATE TABLE workbench_mcp_deployment_events (
        operation_id uuid NOT NULL, actor_id uuid NOT NULL,
        service_id uuid NOT NULL, environment text NOT NULL, revision bigint NOT NULL,
        attempt uuid NOT NULL, request_digest text NOT NULL, policy text NOT NULL,
        action text NOT NULL CHECK (action IN ('check','stop','retry','verify')),
        recorded_at timestamptz NOT NULL DEFAULT now(),
        check_id uuid NOT NULL, request_id uuid NOT NULL REFERENCES workbench_mcp_requests(id),
        PRIMARY KEY(actor_id,operation_id),
        FOREIGN KEY(service_id,environment,revision)
          REFERENCES workbench_mcp_deployments(service_id,environment,revision)
      )
    """)

    op.execute("""
      CREATE TABLE workbench_mcp_discoveries (
        id uuid PRIMARY KEY, service_id uuid NOT NULL, environment text NOT NULL,
        revision bigint NOT NULL, config_digest text NOT NULL,
        scope text NOT NULL CHECK (scope IN ('public','personal','supply')),
        connection_id uuid, connection_revision bigint,
        owner_actor_id uuid, started_at timestamptz NOT NULL DEFAULT now(),
        status text NOT NULL CHECK (status IN ('fetching','complete','login','incomplete','unknown','stale')),
        finished_at timestamptz, content_digest text, count integer,
        CHECK ((scope='public')=(connection_id IS NULL)),
        CHECK ((connection_id IS NULL)=(connection_revision IS NULL)),
        CHECK ((scope='personal')=(owner_actor_id IS NOT NULL)),
        CHECK ((status='complete')=(content_digest IS NOT NULL AND count IS NOT NULL))
      )
    """)
    op.execute("""CREATE UNIQUE INDEX mcp_one_fetch ON workbench_mcp_discoveries
        (service_id,environment,revision,scope,connection_id,connection_revision)
        NULLS NOT DISTINCT WHERE status='fetching'""")
    op.execute("""CREATE INDEX mcp_snapshot_history ON workbench_mcp_discoveries
       (service_id,environment,scope,connection_id,finished_at DESC) WHERE status='complete'""")
    op.execute("""
      CREATE TABLE workbench_mcp_pages (
        discovery_id uuid NOT NULL REFERENCES workbench_mcp_discoveries(id),
        page_number int NOT NULL CHECK (page_number>0), cursor_digest text,
        item_count integer NOT NULL CHECK(item_count>=0),
        PRIMARY KEY(discovery_id,page_number)
      )
    """)
    op.execute("""
      CREATE TABLE workbench_mcp_definitions (
        discovery_id uuid NOT NULL, page_number int NOT NULL,
        native_name text NOT NULL, descriptor_digest text NOT NULL, descriptor jsonb NOT NULL,
        PRIMARY KEY(discovery_id,native_name),
        FOREIGN KEY(discovery_id,page_number) REFERENCES workbench_mcp_pages(discovery_id,page_number)
      )
    """)


def downgrade():
    op.execute("LOCK TABLE workbench_mcp_requests IN ACCESS EXCLUSIVE MODE")
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM workbench_mcp_requests) OR EXISTS (SELECT 1 FROM workbench_mcp_discoveries) THEN
          RAISE EXCEPTION 'Retain MCP requests, decisions and deployment receipts';
        END IF;
      END $$
    """)
    for name in (
        "definitions",
        "pages",
        "discoveries",
        "deployment_events",
        "deployments",
        "notices",
        "events",
        "requests",
    ):
        op.execute(f"DROP TABLE workbench_mcp_{name}")
