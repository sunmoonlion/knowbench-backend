"""Verify and move encrypted account credentials before dropping the asset column."""

import json

from sqlalchemy import text

from alembic import op

revision = "20261218_0121"
down_revision = "20261218_0120"


def key_ring():
    from app.infrastructure.workbench.connection_keys import connection_keys
    from core.config import get_settings

    cipher = connection_keys(get_settings())
    if not cipher:
        raise RuntimeError(
            "Configure the account key ring before migrating stored credentials"
        )
    return cipher


def relocate(db, *, forward):
    from app.domain.workbench.connection_credentials import Credential, seal, unseal

    query = (
        """
        SELECT id,owner_actor_id,detail,secret FROM workbench_capability_assets a
        WHERE secret IS NOT NULL
    """
        if forward
        else """
        SELECT a.id,a.owner_actor_id,a.detail,c.ref,c.ciphertext
        FROM workbench_capability_assets a JOIN workbench_mcp_credentials c
          ON (a.credential_ref,a.owner_actor_id,a.id)=(c.ref,c.owner_actor_id,c.connection_id)
    """
    )
    last = None
    keys = None
    while True:
        cursor = "" if last is None else " AND a.id>:last"
        rows = (
            db.execute(
                text(query + cursor + " ORDER BY a.id LIMIT 100"), dict(last=last)
            )
            .mappings()
            .all()
        )
        if not rows:
            break
        keys = keys or key_ring()
        for item in rows:
            owner, asset, detail = item.owner_actor_id, item.id, item.detail
            try:
                if forward:
                    raw = keys.decrypt(item.secret.encode()).decode()
                    value = json.loads(raw) if detail["auth"] == "oauth" else raw
                    new = seal(keys, owner, asset, detail, value)
                    if unseal(keys, owner, asset, detail, new) != value:
                        raise ValueError
                else:
                    value = unseal(
                        keys,
                        owner,
                        asset,
                        detail,
                        Credential(item.ref, item.ciphertext),
                    )
                    raw = json.dumps(value) if detail["auth"] == "oauth" else value
                    restored = keys.encrypt(raw.encode()).decode()
                    if keys.decrypt(restored.encode()).decode() != raw:
                        raise ValueError
            except Exception:
                raise RuntimeError(
                    "Connection identity or credential verification failed. Roll back the whole migration."
                ) from None
            if forward:
                db.execute(
                    text("""INSERT INTO workbench_mcp_credentials(ref,owner_actor_id,connection_id,ciphertext)
                  VALUES(:ref,:owner,:asset,:data)"""),
                    dict(ref=new.ref, owner=owner, asset=asset, data=new.ciphertext),
                )
                db.execute(
                    text("""UPDATE workbench_capability_assets SET credential_ref=:ref
                    WHERE id=:asset AND owner_actor_id=:owner"""),
                    dict(ref=new.ref, owner=owner, asset=asset),
                )
            else:
                db.execute(
                    text("""UPDATE workbench_capability_assets SET secret=:data
                    WHERE id=:asset AND owner_actor_id=:owner"""),
                    dict(data=restored, asset=asset, owner=owner),
                )
            last = asset
        if len(rows) < 100:
            break


def upgrade():
    db = op.get_bind()
    op.execute("LOCK TABLE workbench_capability_assets IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM workbench_capability_assets WHERE secret IS NOT NULL AND
            (kind<>'connection' OR status NOT IN ('active','disabled') OR owner_actor_id IS NULL
              OR coalesce(detail->>'auth','') NOT IN ('oauth','bearer') OR coalesce(detail->>'url','')=''))
        THEN RAISE EXCEPTION 'Resolve inconsistent credential ownership or state first';
        END IF;
    END $$""")
    op.execute("""CREATE TABLE workbench_mcp_credentials (
        ref uuid PRIMARY KEY,owner_actor_id uuid NOT NULL,connection_id uuid NOT NULL UNIQUE,
        ciphertext text NOT NULL CHECK(length(ciphertext)>0), generation bigint NOT NULL DEFAULT 1 CHECK(generation>0),
        changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE(ref,owner_actor_id,connection_id)
    )""")
    op.execute("ALTER TABLE workbench_capability_assets ADD COLUMN credential_ref uuid")
    relocate(db, forward=True)
    op.execute("""ALTER TABLE workbench_capability_assets
        ADD CONSTRAINT owned_account_reference UNIQUE(credential_ref,owner_actor_id,id),
        ADD CONSTRAINT account_credential_state CHECK(credential_ref IS NULL OR
           (kind='connection' AND status IN ('active','disabled') AND coalesce(detail->>'auth','') IN ('oauth','bearer'))),
        ADD CONSTRAINT account_credential_identity FOREIGN KEY (credential_ref,owner_actor_id,id)
          REFERENCES workbench_mcp_credentials(ref,owner_actor_id,connection_id)
          DEFERRABLE INITIALLY DEFERRED,
        DROP COLUMN secret""")
    op.execute("""ALTER TABLE workbench_mcp_credentials
        ADD CONSTRAINT account_credential_owner FOREIGN KEY (ref,owner_actor_id,connection_id)
        REFERENCES workbench_capability_assets(credential_ref,owner_actor_id,id)
        ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED""")


def downgrade():
    db = op.get_bind()
    op.execute(
        "LOCK TABLE workbench_capability_assets,workbench_mcp_credentials IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("ALTER TABLE workbench_capability_assets ADD COLUMN secret text")
    relocate(db, forward=False)
    op.execute(
        "ALTER TABLE workbench_mcp_credentials DROP CONSTRAINT account_credential_owner"
    )
    op.execute("""ALTER TABLE workbench_capability_assets DROP CONSTRAINT account_credential_identity,
        DROP CONSTRAINT account_credential_state,DROP CONSTRAINT owned_account_reference,
        DROP COLUMN credential_ref""")
    op.execute("DROP TABLE workbench_mcp_credentials")
