"""第五个运行角色：工作台 runner。同一镜像，`python -m app.bootstrap.runner`。

长连接不适合 Celery，所以单独一个 asyncio 进程：保持到各沙箱 app-server 的 WebSocket，投影事件，执行命令。
第一期单实例；多实例时命令由 `for update skip locked` 分摊，但同一沙箱的连接会重复——多实例分片留到 D9。
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable

from app.application.workbench.script_holds import reconcile
from app.application.workbench.usage_reporting import deliver
from app.application.workbench.usage_reporting import poll as poll_receipts
from app.bootstrap.environment_checks import collect_checks
from app.bootstrap.expert_duties import poll as poll_expert_duties
from app.bootstrap.workbench import (
    build_data_waiter,
    build_deliverable_reader,
    build_grant_releaser,
    build_incubation_conductor,
    build_machine_sync,
    build_output_writer,
    build_runner,
    build_test_conductor,
    event_publisher,
)
from app.infrastructure.external.script_holds import simulated_client
from app.infrastructure.external.usage_receiver import receiver
from app.infrastructure.logging.logging import setup_logging
from app.infrastructure.storage.capacity import Pool, Process
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.storage.redis import get_redis
from app.infrastructure.workbench.script_holds import HoldQueue
from app.infrastructure.workbench.skill_executor import configured_executor
from app.infrastructure.workbench.usage_outbox import UsageQueue
from core.config import get_settings

logger = logging.getLogger(__name__)


async def poll(
    stop: asyncio.Event,
    name: str,
    step: Callable[[], Awaitable[int]],
    interval: float,
) -> None:
    """每个任务独立轮询。上轮结束后计时，停止时让正在处理的一轮完成。"""
    logger.info("%s starting interval=%ss", name, interval)
    while not stop.is_set():
        try:
            await step()
        except Exception:  # noqa: BLE001 — 捕获单轮失败，取消信号仍向上传递
            logger.exception("%s iteration failed", name)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def main() -> None:
    settings = get_settings()
    setup_logging()
    if not settings.workbench_enabled:
        logger.error("WORKBENCH_ENABLED is false; runner refuses to start")
        raise SystemExit(2)
    await get_redis().init()
    postgres = get_postgres()
    await postgres.init(Process.RUNNER)
    execution = postgres.sessions(Pool.EXECUTION)
    maintenance_sessions = postgres.sessions(Pool.MAINTENANCE)
    metering = postgres.sessions(Pool.METERING)
    deliverables = build_deliverable_reader(
        execution,
        relay_url=settings.workbench_relay_admin_url,
        signing_key=settings.workbench_token_signing_key,
        issuer_name=settings.workbench_token_issuer,
    )
    runner = build_runner(
        execution,
        publisher=event_publisher(
            get_redis().client, settings.workbench_redis_key_prefix
        ),
        runner_id=settings.workbench_runner_id,
        environment_key=settings.workbench_environment_key,
        poll_seconds=settings.workbench_poll_seconds,
        records=settings.workbench_records_mcp_enabled,
        deliverables=deliverables,
        fixed_as_plan_owners=frozenset(settings.workbench_fixed_as_plan_owners),
    )
    # 我的机器：同一个进程里另起一条线，隔一会儿和会合点对一遍谁在线（没配管理通道就没有这条线）
    machines = build_machine_sync(
        maintenance_sessions,
        relay_admin_url=settings.workbench_relay_admin_url,
        relay_admin_token=settings.workbench_relay_admin_token,
        interval_seconds=settings.workbench_machine_sync_seconds,
    )
    stopping = asyncio.Event()

    def stop() -> None:
        runner.stop()
        stopping.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    logger.info("service_starting service=%s role=runner", settings.service_name)
    syncing = asyncio.create_task(machines.run_forever(stopping)) if machines else None
    if syncing is None:
        logger.warning("machine sync is off: relay admin channel not configured")
    # 作为运行方跑分身测试（SDD 0027 §3.4）：同一个进程里再起一条线推进在跑的测试
    tests = build_test_conductor(execution, settings)
    testing = asyncio.create_task(
        poll(
            stopping,
            "knowbot test conductor",
            tests.tick,
            settings.knowbot_test_poll_seconds,
        )
    )
    # 作为运行方跑孵化的一轮（专家孵化方案第八节）：再起一条线推进在跑的孵化
    incubations = build_incubation_conductor(execution, settings)
    incubating = asyncio.create_task(
        poll(
            stopping,
            "incubation conductor",
            incubations.tick,
            settings.knowbot_incubation_poll_seconds,
        )
    )
    # 请专家用自己的数据（SDD 0042）：委托结束后交还它的运行授权
    releasing = asyncio.create_task(
        poll(
            stopping,
            "grant release",
            build_grant_releaser(maintenance_sessions).sweep,
            30,
        )
    )
    # 清单 v2 的专家等数据（SDD 0043 第 3.4 节）：数据齐了自动接着跑
    waiting = asyncio.create_task(
        poll(stopping, "data waiter", build_data_waiter(maintenance_sessions).sweep, 15)
    )
    # 委托交付的成稿替用户写进 knowbase 产出区（SDD 0043 第 2.6 节）
    outputs = build_output_writer(maintenance_sessions, settings)
    writing = (
        asyncio.create_task(poll(stopping, "output writer", outputs.sweep, 30))
        if outputs
        else None
    )
    duties = (
        asyncio.create_task(poll_expert_duties(maintenance_sessions, stopping))
        if settings.workbench_duty_schedule_enabled
        else None
    )
    executor = configured_executor(settings)
    checks = (
        asyncio.create_task(collect_checks(maintenance_sessions, executor, stopping))
        if executor
        else None
    )
    maintenance = None
    if settings.workbench_mcp_maintenance:
        from app.application.workbench.public_wording import maintain
        from app.bootstrap.workbench import capability_service, workbench_stores

        maintenance = asyncio.create_task(
            maintain(
                workbench_stores(maintenance_sessions),
                lambda repo: capability_service(repo, maintenance=True),
                stopping,
            )
        )
    funding = simulated_client()
    reservations = (
        asyncio.create_task(
            poll_receipts(HoldQueue(metering), funding, stopping, reconcile)
        )
        if funding
        else None
    )
    billing = receiver()
    receipts = (
        asyncio.create_task(
            poll_receipts(UsageQueue(metering), billing, stopping, deliver)
        )
        if billing
        else None
    )
    if receipts is None:
        logger.warning("Billing receiver unavailable, preserving original usage")
    if writing is None:
        logger.warning(
            "output writer is off: WORKBENCH_OUTPUT_WRITE_ENABLED is off,"
            " or relay or signing key not configured"
        )
    try:
        await runner.run_forever()
    finally:
        stopping.set()
        if checks is not None:
            await checks
        if maintenance is not None:
            await maintenance
        if reservations is not None:
            await reservations
        if receipts is not None:
            await receipts
        if duties is not None:
            await duties
        await releasing
        await waiting
        if writing is not None:
            await writing
        if syncing is not None:
            await syncing
        await testing
        await incubating
        await get_postgres().shutdown()
        await get_redis().shutdown()


if __name__ == "__main__":
    asyncio.run(main())
