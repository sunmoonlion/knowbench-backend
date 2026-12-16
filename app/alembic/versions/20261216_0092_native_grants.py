"""Keep native replies and scoped grants separate from legacy prefix permissions."""

from alembic import op

revision = "20261216_0092"
down_revision = "20261216_0091"

# These invalidations must also run for imports, cancellation and recovery.
_CHANGES = {
    "tasks": (
        "task_id",
        """new.cancel_requested_at is not null
        or new.state in ('SUCCEEDED','REJECTED','CANCELLED','FAILED')
        or (old.active_attempt_id,old.current_step,old.session_id,old.owner_actor_id,
            old.accepted_plan_version,old.workflow_version,old.execution_policy)
           is distinct from
           (new.active_attempt_id,new.current_step,new.session_id,new.owner_actor_id,
            new.accepted_plan_version,new.workflow_version,new.execution_policy)""",
    ),
    "attempts": (
        "attempt_id",
        """new.status <> 'RUNNING' or new.ended_at is not null
        or (old.step_id,old.step_version,old.role,old.arm,old.thread_id)
           is distinct from (new.step_id,new.step_version,new.role,new.arm,new.thread_id)""",
    ),
    "sessions": (
        "session_id",
        """new.archived_at is not null or
        (old.owner_actor_id,old.active_task_id,old.agent_target,old.thread_id,
         old.environment_id,old.sandbox_id,old.project_id,old.project_root,old.wheel,old.thread_settings)
         is distinct from (new.owner_actor_id,new.active_task_id,new.agent_target,new.thread_id,
         new.environment_id,new.sandbox_id,new.project_id,new.project_root,new.wheel,new.thread_settings)""",
    ),
    "environments": (
        "environment_id",
        """
         (old.owner_actor_id,old.device_id,old.host,old.roots,old.ceiling,old.codex_version)
         is distinct from (new.owner_actor_id,new.device_id,new.host,new.roots,new.ceiling,new.codex_version)""",
    ),
}


def upgrade() -> None:
    op.execute("""
        alter table workbench_approval_log
        add column channel_id uuid, add column rpc_id jsonb,
        add column dispatch_at timestamptz, add column sent_at timestamptz, add column resolved_at timestamptz,
        add column outcome text, add column outcome_at timestamptz
    """)
    op.execute("""create unique index uq_native_request on workbench_approval_log(channel_id,rpc_id)
        where channel_id is not null""")
    op.execute("""
        create table workbench_native_grants (
            id uuid primary key references workbench_interactions(id),
            task_id uuid not null references workbench_tasks(id),
            attempt_id uuid not null references workbench_attempts(id),
            session_id uuid not null references workbench_sessions(id),
            environment_id uuid not null references workbench_environments(id),
            granted_by uuid not null, scope jsonb not null,
            created_at timestamptz not null default clock_timestamp(),
            activated_at timestamptz, revoked_at timestamptz, expired_at timestamptz,
            check (revoked_at is null or expired_at is null)
        )
    """)
    op.execute(
        "create index ix_native_grant_history on workbench_native_grants(task_id,granted_by,created_at)"
    )
    for table, (key, condition) in _CHANGES.items():
        op.execute(f"""create index ix_live_grant_{table} on workbench_native_grants({key})
            where expired_at is null and revoked_at is null""")
        op.execute(f"""create function expire_native_grants_{table}() returns trigger
            language plpgsql as $$
            begin
                update workbench_native_grants set expired_at = clock_timestamp()
                where {key} = old.id and expired_at is null and revoked_at is null;
                return new;
            end $$""")
        op.execute(f"""create trigger expire_native_grants after update on workbench_{table}
              for each row when ({condition}) execute function expire_native_grants_{table}()""")


def downgrade() -> None:
    for table in _CHANGES:
        op.execute(f"drop trigger expire_native_grants on workbench_{table}")
        op.execute(f"drop function expire_native_grants_{table}()")
    op.execute("drop table workbench_native_grants")
    op.execute("drop index uq_native_request")
    op.execute("""
        alter table workbench_approval_log drop column channel_id, drop column rpc_id,
          drop column dispatch_at, drop column sent_at, drop column resolved_at, drop column outcome, drop column outcome_at
    """)
