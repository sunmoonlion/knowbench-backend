"""The only holder of secret material is a credential bound to one live account."""

import pytest
from connection_change_fixture import confirm
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_capabilities_db import OTHER, OWNER, body, service
from test_workbench_ledger_db import db as db

from app.domain.workbench.capabilities import CapabilityError
from app.infrastructure.workbench.repository import WorkbenchRepository


async def test_credentials_cannot_be_substituted_even_for_same_service_and_token(db):
    async with db() as s:
        repo = WorkbenchRepository(s)
        svc = service(repo)
        first = await svc.library.create_connection(OWNER, body())
        second = await svc.library.create_connection(OWNER, body("create-connection-2"))
        assert first["id"] == (await svc.library.create_connection(OWNER, body()))["id"]
        a, b = [
            await repo.capability_asset(OWNER, item["id"]) for item in (first, second)
        ]
        assert a["credential_ref"] != b["credential_ref"]
        assert all(
            str(item["credential_ref"]) not in str([first, second]) for item in (a, b)
        )
        assert (
            await s.scalar(text("SELECT count(*) FROM workbench_mcp_credentials")) == 2
        )
        assert not await s.scalar(
            text("""
            SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema()
                AND table_name='workbench_capability_assets' AND column_name='secret'
        """)
        )
        for owner, account in [
            (OTHER, a),
            (OWNER, dict(a, credential_ref=b["credential_ref"])),
            (OWNER, dict(a, status="disabled")),
            (OWNER, dict(a, revision=2)),
            (OWNER, dict(a, detail={**a["detail"], "service_revision": 2})),
        ]:
            with pytest.raises(CapabilityError):
                await svc.library.bearer(owner, account)
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                await s.execute(
                    text(
                        "UPDATE workbench_capability_assets SET status='reauth_required' WHERE id=:id"
                    ),
                    dict(id=a["id"]),
                )
        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                await s.execute(
                    text("""
                  UPDATE workbench_capability_assets SET credential_ref=:other WHERE id=:id
                """),
                    dict(other=b["credential_ref"], id=a["id"]),
                )
                await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        async with repo.transaction():
            await s.execute(
                text("""
            UPDATE workbench_mcp_credentials SET ciphertext=(
              SELECT ciphertext FROM workbench_mcp_credentials WHERE ref=:other
            ) WHERE ref=:local
            """),
                dict(other=b["credential_ref"], local=a["credential_ref"]),
            )
        with pytest.raises(CapabilityError):
            await svc.library.bearer(OWNER, a)
        assert await svc.library.bearer(OWNER, b) == "only-server-knows"
        await confirm(svc, OWNER, a["id"], "disconnect", 1)
        assert not await s.scalar(
            text(
                "SELECT count(*) FROM workbench_mcp_credentials WHERE connection_id=:id"
            ),
            dict(id=a["id"]),
        )
        assert await svc.library.bearer(OWNER, b) == "only-server-knows"
        assert not await s.scalar(text("SELECT count(*) FROM workbench_calls"))
