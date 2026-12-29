from app.application.workbench.runner import Runner
from app.bootstrap.workbench import workbench_stores


async def scan(db):
    runner = Runner(
        workbench_stores(db), connector=None, publisher=None, runner_id="receipts"
    )
    await runner._call_receipts()


async def trial(repo, sid, tid=None):
    """Give the isolated session the same retention linkage as an expired trial."""
    from sqlalchemy import text

    params = {"r": str(sid), "sid": sid, "tid": tid}
    async with repo.transaction():
        for sql in (
            """insert into auth_user(id,issuer,subject,roles,scopes)
                select owner_actor_id,'https://casdoor.test','testing','[]','[]'
                from workbench_sessions where id=:sid on conflict (id) do nothing""",
            """update workbench_projects set purpose='knowlab-test' where id=(
                select project_id from workbench_sessions where id=:sid)""",
            "update workbench_sessions set origin='knowlab-test' where id=:sid",
            """insert into workbench_test_runs(run_id,caller,owner_subject,digest,request,status,budget_limit,
                timeout_seconds,max_wait_seconds,finished_at,cleanup_after)
                select :r,'knowlab',u.subject,'test','{}','timeout',1,10,10,now()-interval '32 days',now()-interval '25 days'
                from auth_user u join workbench_sessions s on s.owner_actor_id=u.id where s.id=:sid""",
            """insert into workbench_test_cases(run_id,case_id,position,project_id,session_id,task_id,outputs)
                select :r,'retention',1,project_id,:sid,:tid,'{"case":"sensitive body"}'
                from workbench_sessions where id=:sid""",
        ):
            await repo.session.execute(text(sql), params)
