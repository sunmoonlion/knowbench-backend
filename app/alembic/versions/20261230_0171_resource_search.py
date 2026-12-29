"""Private summary search without touching immutable program receipts."""

import sqlalchemy as sa

from alembic import op
from app.infrastructure.workbench.catalog_entries import entry, terms

revision = "20261230_0171"
down_revision = "20261230_0170"


def upgrade():
    op.execute("ALTER TABLE workbench_capability_assets ADD COLUMN catalog_entry jsonb")
    op.execute("""CREATE TABLE workbench_program_search(
        owner_actor_id uuid NOT NULL,source_id uuid NOT NULL,version integer NOT NULL, terms text[] NOT NULL,
        PRIMARY KEY(owner_actor_id,source_id),
        FOREIGN KEY(owner_actor_id,source_id,version) REFERENCES workbench_registry_sources(owner_actor_id,source_id,version) ON DELETE CASCADE)""")
    # Prevent an insertion between the backfill snapshot and the version switch.
    op.execute("LOCK TABLE workbench_registry_sources IN SHARE ROW EXCLUSIVE MODE")
    op.execute("ALTER TABLE workbench_mcp_definitions ADD COLUMN public_terms text[]")
    db = op.get_bind()
    cursor_terms = dict(discovery=None, name=None)
    while True:
        batch = db.execute(
            sa.text("""SELECT d.discovery_id,d.native_name,c.descriptor->>'description' AS description
              FROM workbench_mcp_definitions d JOIN workbench_mcp_contracts c
                USING (service_id,environment,native_name,descriptor_digest)
              JOIN workbench_mcp_discoveries h ON h.id=d.discovery_id AND h.scope='public'
              WHERE CAST(:discovery AS uuid) IS NULL OR (d.discovery_id,d.native_name)>(:discovery,:name)
              ORDER BY d.discovery_id,d.native_name LIMIT 128"""),
            cursor_terms,
        ).all()
        if not batch:
            break
        db.execute(
            sa.text("""UPDATE workbench_mcp_definitions SET public_terms=:terms
                    WHERE discovery_id=:discovery AND native_name=:name"""),
            [
                dict(
                    discovery=r.discovery_id,
                    name=r.native_name,
                    terms=[r.native_name.casefold(), (r.description or "").casefold()],
                )
                for r in batch
            ],
        )
        cursor_terms = dict(
            discovery=batch[-1].discovery_id, name=batch[-1].native_name
        )
    # Publication checks every page and fingerprint once. Never mutate a checked contract in place.
    op.execute("""CREATE FUNCTION workbench_immutable_definition() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'Keep the checked MCP definition' USING ERRCODE='23514'; END $$""")
    for table in ("workbench_mcp_definitions", "workbench_mcp_contracts"):
        op.execute(f"""CREATE TRIGGER immutable_definition BEFORE UPDATE ON {table}
                    FOR EACH ROW EXECUTE FUNCTION workbench_immutable_definition()""")
    after = None
    while True:
        batch = db.execute(
            sa.text("""SELECT id,kind,name,detail-'files' AS d FROM workbench_capability_assets
            WHERE kind IN ('connection','skill') AND (CAST(:after AS uuid) IS NULL OR id>:after)
            ORDER BY id LIMIT 32"""),
            dict(after=after),
        ).all()
        if not batch:
            break
        db.execute(
            sa.text(
                "UPDATE workbench_capability_assets SET catalog_entry=CAST(:doc AS jsonb) WHERE id=:id"
            ),
            [dict(id=r.id, doc=entry(r.kind, r.name, r.d)) for r in batch],
        )
        after = batch[-1].id
    cursor = dict(owner=None, source=None)
    while True:
        batch = db.execute(
            sa.text("""SELECT DISTINCT ON (owner_actor_id,source_id) owner_actor_id,source_id,version,name,program_contract->>'purpose' AS purpose
           FROM workbench_registry_sources WHERE owner_actor_id IS NOT NULL AND kind='script'
           AND (CAST(:owner AS uuid) IS NULL OR (owner_actor_id,source_id)>(:owner,:source))
           ORDER BY owner_actor_id,source_id,version DESC LIMIT 128"""),
            cursor,
        ).all()
        if not batch:
            break
        db.execute(
            sa.text("""INSERT INTO workbench_program_search(owner_actor_id,source_id,version,terms)
                         VALUES(:o,:id,:v,:terms)"""),
            [
                dict(
                    o=r.owner_actor_id,
                    id=r.source_id,
                    v=r.version,
                    terms=terms(r.name, r.purpose or ""),
                )
                for r in batch
            ],
        )
        last = batch[-1]
        cursor = dict(owner=last.owner_actor_id, source=last.source_id)
    op.execute("""CREATE INDEX ix_resource_service ON workbench_capability_assets
           (owner_actor_id,(catalog_entry->>'service')) WHERE kind='connection' AND catalog_entry IS NOT NULL""")


def downgrade():
    for table in ("workbench_mcp_definitions", "workbench_mcp_contracts"):
        op.execute(f"DROP TRIGGER immutable_definition ON {table}")
    op.execute("DROP FUNCTION workbench_immutable_definition()")
    op.execute("ALTER TABLE workbench_mcp_definitions DROP COLUMN public_terms")
    op.execute("DROP TABLE workbench_program_search")
    op.execute("ALTER TABLE workbench_capability_assets DROP COLUMN catalog_entry")
