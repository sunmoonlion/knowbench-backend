"""Remove the unused personal market list without touching task evidence."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "20261216_0102"
down_revision = "20261216_0101"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "lock table workbench_knowbot_pins, workbench_hidden_experts in access exclusive mode"
    )
    op.execute("""
        do $$
        begin
          if exists (select from workbench_knowbot_pins)
             or exists (select from workbench_hidden_experts) then
            raise exception 'personal expert list is not empty; verify ownership before removal';
          end if;
        end $$
    """)
    op.drop_table("workbench_hidden_experts")
    op.drop_table("workbench_knowbot_pins")
    op.execute("drop function workbench_knowbot_pins_never_change()")


def downgrade() -> None:
    op.create_table(
        "workbench_knowbot_pins",
        sa.Column(
            "id",
            pg.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("owner_actor_id", pg.UUID(as_uuid=True), nullable=False),
        # 跨应用的所有者是 Casdoor 用户 id，向 knowmart 核验时用它
        sa.Column("owner_subject", sa.String(512), nullable=False),
        sa.Column("knowbot_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.String(16), nullable=False),
        sa.Column("digest", sa.String(80), nullable=False),
        sa.Column("manifest", pg.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "owner_actor_id", "knowbot_id", "version", name="uq_workbench_knowbot_pin"
        ),
    )
    op.execute(
        """create function workbench_knowbot_pins_never_change() returns trigger
           language plpgsql as $$
           begin
             raise exception 'a pinned knowbot version never changes';
           end $$"""
    )
    op.execute(
        """create trigger workbench_knowbot_pins_frozen
           before update on workbench_knowbot_pins
           for each row execute function workbench_knowbot_pins_never_change()"""
    )
    op.create_table(
        "workbench_hidden_experts",
        sa.Column("owner_actor_id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("profile_id", sa.String(128), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
