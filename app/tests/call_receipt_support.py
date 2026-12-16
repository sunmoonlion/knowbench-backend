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
            "update workbench_sessions set origin='knowlab-test' where id=:sid",
            """insert into workbench_test_runs(run_id,caller,owner_subject,digest,request,status,budget_limit,
                timeout_seconds,max_wait_seconds,finished_at,cleanup_after)
                values(:r,'knowlab','testing','test','{}','timeout',1,10,10,now()-interval '32 days',now()-interval '25 days')""",
            """insert into workbench_test_cases(run_id,case_id,position,session_id,task_id,outputs)
                values(:r,'retention',1,:sid,:tid,'{"case":"sensitive body"}')""",
        ):
            await repo.session.execute(text(sql), params)
