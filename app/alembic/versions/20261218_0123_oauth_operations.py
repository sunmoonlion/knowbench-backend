"""Consolidate in-flight authorizations and callback evidence into owner setup results."""

import json

from sqlalchemy import text

from alembic import op

revision = "20261218_0123"
down_revision = "20261218_0122"


def constraints(*, upgrading):
    op.execute("DROP INDEX mcp_one_setup_per_target")
    op.execute("DROP INDEX mcp_one_setup_per_origin")
    for name in ("auth_check", "check1", "check2", "status_check"):
        op.execute(
            f"ALTER TABLE workbench_mcp_setups DROP CONSTRAINT workbench_mcp_setups_{name}"
        )
    auth = "'bearer','none'"
    targets = "'bearer'"
    phases = "'checking','discovering'"
    done = "'connected','incomplete','rejected','different_account','changed','unavailable'"
    if upgrading:
        auth += ",'oauth'"
        targets += ",'oauth'"
        phases += ",'authorizing','exchanging','granted','unknown'"
        done += ",'expired','cancelled','denied','external_unconfirmed'"
    op.execute(f"""ALTER TABLE workbench_mcp_setups
        ADD CONSTRAINT workbench_mcp_setups_auth_check CHECK(auth IN ({auth})),
        ADD CONSTRAINT workbench_mcp_setups_check1 CHECK(target_id IS NULL OR auth IN ({targets})
            AND target_revision>0 AND (connection_id IS NULL OR connection_id=target_id)),
        ADD CONSTRAINT workbench_mcp_setups_check2 CHECK((finished_at IS NULL)=(status IN ({phases}))),
        ADD CONSTRAINT workbench_mcp_setups_status_check CHECK(status IN ({phases},{done}))""")
    for kind, column in (("target", "target_id"), ("origin", "handoff_id")):
        op.execute(f"""CREATE UNIQUE INDEX mcp_one_setup_per_{kind} ON workbench_mcp_setups(owner_actor_id,{column})
            WHERE status IN ({phases}) AND {column} IS NOT NULL""")


def verify_pending():
    from app.infrastructure.workbench.connection_keys import connection_keys
    from core.config import get_settings

    cipher = None
    for row in op.get_bind().execute(
        text("""
        SELECT verifier FROM workbench_connection_oauth WHERE expires_at>statement_timestamp()
    """)
    ):
        try:
            cipher = cipher or connection_keys(get_settings())
            if not cipher:
                raise ValueError
            proof = json.loads(cipher.decrypt(row.verifier.encode()))
            if not isinstance(proof, str) or not 43 <= len(proof) <= 128:
                raise ValueError
        except Exception:
            raise RuntimeError(
                "Verify outstanding PKCE keys before switching authorizations"
            ) from None


def upgrade():
    op.execute(
        "LOCK TABLE workbench_connection_oauth,workbench_oauth_receipts,workbench_mcp_setups IN ACCESS EXCLUSIVE MODE"
    )
    verify_pending()
    constraints(upgrading=True)
    # Original cancelled/uncertain callbacks never recorded a service or account.
    op.execute("""ALTER TABLE workbench_mcp_setups ALTER service_id DROP NOT NULL,
      ALTER service_revision DROP NOT NULL,
      ADD CONSTRAINT mcp_setup_service CHECK(
         service_id IS NOT NULL AND service_revision IS NOT NULL OR
         auth='oauth' AND status IN ('connected','cancelled','unknown'))""")
    op.execute("""CREATE TABLE workbench_mcp_oauth (
        state_hash text PRIMARY KEY, owner_actor_id uuid NOT NULL, operation_id uuid NOT NULL,
        provider_id text NOT NULL,locale text NOT NULL CHECK(locale IN ('zh-CN','en')),
        binding text, redirect_uri text, expires_at timestamptz, verifier text, callback_digest text,
        claimed_at timestamptz, requested text[], granted text[],
        revocation text NOT NULL DEFAULT 'none' CHECK(revocation IN ('none','confirmed','manual')),
        UNIQUE(owner_actor_id,operation_id),
        FOREIGN KEY(owner_actor_id,operation_id) REFERENCES workbench_mcp_setups(owner_actor_id,operation_id),
        CHECK(verifier IS NULL OR (binding IS NOT NULL AND redirect_uri IS NOT NULL AND
            expires_at IS NOT NULL AND callback_digest IS NULL))
    )""")
    op.execute(
        "CREATE INDEX mcp_auth_expiry ON workbench_mcp_oauth(expires_at) WHERE verifier IS NOT NULL"
    )
    op.execute(
        """ALTER TABLE workbench_oauth_receipts ADD COLUMN operation_id uuid NOT NULL DEFAULT gen_random_uuid()"""
    )
    op.execute("""INSERT INTO workbench_mcp_setups(owner_actor_id,operation_id,request_digest,
        service_id,service_revision,service_name,connection_name,auth,handoff_id,
        started_at,finished_at,status,connection_id,revision)
        SELECT r.owner_actor_id,r.operation_id,r.state_hash,
            (a.detail->>'service_id')::uuid,(a.detail->>'service_revision')::bigint,r.provider_id,
            coalesce(a.name,r.provider_id),'oauth',r.handoff_id,r.created_at,
            CASE WHEN r.status IN ('completed','cancelled') THEN r.created_at END,
            CASE r.status WHEN 'completed' THEN 'connected' WHEN 'cancelled' THEN 'cancelled' ELSE 'unknown' END,
            r.asset_id,r.asset_revision
        FROM workbench_oauth_receipts r LEFT JOIN workbench_capability_assets a
          ON (a.owner_actor_id,a.id)=(r.owner_actor_id,r.asset_id) AND a.kind='connection'""")
    op.execute("""INSERT INTO workbench_mcp_oauth
        (state_hash,owner_actor_id,operation_id,provider_id,locale,callback_digest)
        SELECT state_hash,owner_actor_id,operation_id,provider_id,locale,callback_digest FROM workbench_oauth_receipts""")
    op.execute(
        """ALTER TABLE workbench_connection_oauth ADD COLUMN operation_id uuid NOT NULL DEFAULT gen_random_uuid()"""
    )
    # A renewal with no reliable original subject must be reconciled before cutover.
    op.execute("""INSERT INTO workbench_mcp_setups(owner_actor_id,operation_id,request_digest,
        service_id,service_revision,service_name,connection_name,auth,handoff_id,target_id,target_revision,
        expected_subject,started_at,status)
        SELECT t.owner_actor_id,t.operation_id,t.state_hash,(t.context->>'service_id')::uuid,
            (t.context->>'service_revision')::bigint,t.provider_id,t.context->>'name','oauth',
            (t.context->>'handoff_id')::uuid,(t.context->>'connection_id')::uuid,
            (t.context->>'revision')::bigint,a.detail#>>'{oauth,account_id}',
            t.expires_at-interval '10 minutes','authorizing'
        FROM workbench_connection_oauth t LEFT JOIN workbench_capability_assets a
          ON (a.owner_actor_id,a.id)=(t.owner_actor_id,(t.context->>'connection_id')::uuid)
          AND a.kind='connection' AND a.revision=(t.context->>'revision')::bigint
          AND a.detail#>>'{oauth,provider_id}'=t.provider_id""")
    op.execute("""INSERT INTO workbench_mcp_oauth
        (state_hash,owner_actor_id,operation_id,provider_id,locale,binding,redirect_uri,expires_at,verifier)
        SELECT state_hash,owner_actor_id,operation_id,provider_id,context->>'locale',context->>'binding',
            context->>'redirect',expires_at,verifier FROM workbench_connection_oauth""")
    op.execute("DROP TABLE workbench_connection_oauth, workbench_oauth_receipts")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT FROM workbench_mcp_setups WHERE auth='oauth') THEN
            RAISE EXCEPTION 'Preserve authorizations and original callback evidence';
        END IF;
    END $$""")
    op.execute("DROP TABLE workbench_mcp_oauth")
    op.execute("""ALTER TABLE workbench_mcp_setups DROP CONSTRAINT mcp_setup_service,
        ALTER service_id SET NOT NULL,ALTER service_revision SET NOT NULL""")
    constraints(upgrading=False)
    op.execute("""CREATE TABLE workbench_connection_oauth (
        state_hash text PRIMARY KEY, owner_actor_id uuid NOT NULL, provider_id text NOT NULL,
        verifier text NOT NULL, context jsonb NOT NULL, expires_at timestamptz NOT NULL)""")
    op.execute(
        "CREATE INDEX ix_connection_oauth_expiry ON workbench_connection_oauth(expires_at)"
    )
    op.execute("""CREATE TABLE workbench_oauth_receipts (
          state_hash text PRIMARY KEY, callback_digest text NOT NULL, owner_actor_id uuid NOT NULL, provider_id text NOT NULL,
          handoff_id uuid REFERENCES workbench_resource_handoffs(reference),
          locale text NOT NULL CHECK(locale IN ('zh-CN','en')),
          status text NOT NULL CHECK(status IN ('pending','cancelled','unknown','completed')),
          created_at timestamptz NOT NULL DEFAULT now(), asset_id uuid, asset_revision bigint,
          CHECK((asset_id IS NULL)=(asset_revision IS NULL)),
          CHECK((status='completed')=(asset_id IS NOT NULL))
    )""")
