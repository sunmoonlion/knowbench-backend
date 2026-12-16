"""Remove per-session execution overrides. Runtime policy is selected by the host."""

from alembic import op

revision = "20261216_0095"
down_revision = "20261216_0094"


def _install_session_trigger(*extra: str) -> None:
    watched = (
        "owner_actor_id",
        "active_task_id",
        "agent_target",
        "thread_id",
        "environment_id",
        "sandbox_id",
        "project_id",
        "project_root",
        "wheel",
    )
    watched += extra
    old = ",".join(f"old.{key}" for key in watched)
    new = ",".join(f"new.{key}" for key in watched)
    op.execute(f"""create trigger expire_native_grants after update on workbench_sessions
        for each row when (new.archived_at is not null or ({old}) is distinct from ({new}))
        execute function expire_native_grants_sessions()""")


def upgrade() -> None:
    op.execute("lock table workbench_sessions in access exclusive mode")
    # Do not carry forward permissions granted under a removed execution policy.
    op.execute("""update workbench_native_grants g set expired_at=clock_timestamp()
        from workbench_sessions s
        where s.id=g.session_id and s.thread_settings <> '{}'::jsonb
        and g.expired_at is null and g.revoked_at is null""")
    op.execute("drop trigger expire_native_grants on workbench_sessions")
    op.drop_column("workbench_sessions", "thread_settings")
    _install_session_trigger()


def downgrade() -> None:
    # Rollback restores only the schema. No historical policy or grant is reactivated.
    op.execute("drop trigger expire_native_grants on workbench_sessions")
    op.execute(
        "alter table workbench_sessions add column thread_settings jsonb not null default '{}'::jsonb"
    )
    _install_session_trigger("thread_settings")
