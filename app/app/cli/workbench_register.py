"""按已登录用户的有效身份登记环境和沙箱。重复登记复用同名环境和同地址沙箱，仅返回标识。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.bootstrap.workbench import workbench_store
from app.domain.workbench.engine_release import CODEX_VERSION
from app.infrastructure.storage.postgres import get_postgres
from app.infrastructure.workbench.registration_owner import operator_owner


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    identity = parser.add_mutually_exclusive_group(required=True)
    identity.add_argument("--email", help="unique email of a user who has logged in")
    identity.add_argument("--subject", help="stable auth_user.subject")
    parser.add_argument("--environment-name", default="this-pc")
    parser.add_argument(
        "--root",
        action="append",
        required=True,
        help="whitelisted root on the user's machine (repeatable)",
    )
    parser.add_argument("--codex-version", default=CODEX_VERSION)
    parser.add_argument("--agent-version", default="0.1.0")
    parser.add_argument(
        "--sandbox-url", required=True, help="ws://…:47800 of the user's app-server"
    )
    parser.add_argument(
        "--token-ref",
        required=True,
        help="env:NAME | file:/path | inline:… (how the runner finds the capability token)",
    )
    return parser.parse_args(argv)


async def register(session_factory, args: argparse.Namespace) -> dict:
    async with session_factory() as s:
        repo = workbench_store(s)
        async with repo.transaction():
            try:
                owner = await operator_owner(s, subject=args.subject, email=args.email)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            envs = await repo.list_environments(owner_actor_id=owner)
            env = next((e for e in envs if e["name"] == args.environment_name), None)
            env_id = (
                str(env["id"])
                if env
                else await repo.register_environment(
                    owner_actor_id=owner,
                    name=args.environment_name,
                    agent_version=args.agent_version,
                    codex_version=args.codex_version,
                    roots=list(args.root),
                    ceiling={"sandbox": "workspace-write", "network": False},
                )
            )
            sb_id, reused = await repo.enroll_operator_sandbox(
                owner_actor_id=owner,
                app_server_url=args.sandbox_url,
                token_ref=args.token_ref,
                codex_version=args.codex_version,
            )
        return {
            "owner_actor_id": owner,
            "environment_id": env_id,
            "environment_reused": env is not None,
            "sandbox_id": sb_id,
            "sandbox_reused": reused,
        }


async def run(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    pg = get_postgres()
    await pg.init()
    try:
        result = await register(pg.session_factory, args)
    finally:
        await pg.shutdown()
    print(json.dumps(result, ensure_ascii=False))
    return 0


def main() -> int:
    return asyncio.run(run(sys.argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
