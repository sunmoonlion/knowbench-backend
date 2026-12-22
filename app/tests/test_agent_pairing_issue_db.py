"""An interrupted pairing can be inspected, never approved or delivered twice."""

import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_workbench_ledger_db import db as db

from app.application.ports.workbench import Provisioner, RelayAdmin
from app.application.workbench.agent_onboarding import AgentOnboarding, secret_digest
from app.application.workbench.provisioning import (
    ProvisionerFailed,
    SandboxProvisioning,
)
from app.application.workbench.tokens import (
    TokenIssuer,
    generate_private_key_pem,
    jti_of,
)
from app.domain.workbench.errors import (
    AgentPairingBusy,
    AgentPairingRejected,
    RelayIdentityBusy,
)
from app.infrastructure.workbench.repository import WorkbenchRepository


class Station:
    def __init__(self, session, issuer=None):
        self.owner = str(uuid4())
        self.secret = uuid4().hex
        self.repo = WorkbenchRepository(session)
        self.relay = create_autospec(RelayAdmin, instance=True, spec_set=True)
        provisioner = create_autospec(Provisioner, instance=True, spec_set=True)
        self.sandbox = provisioner
        provisioner.status.side_effect = ProvisionerFailed("sandbox unavailable")
        self.cipher = Fernet(Fernet.generate_key())
        self.provisioning = SandboxProvisioning(
            self.repo,
            cipher=self.cipher,
            provisioner=provisioner,
            relay_admin=self.relay,
            relay_public_url="wss://relay.example.test",
            issuer=issuer,
        )
        self.service = self.client(self.repo)

    def client(self, repo):
        return AgentOnboarding(
            repo,
            cipher=self.cipher,
            pairing_hmac_key=b"x" * 32,
            provisioning=self.provisioning if repo is self.repo else None,
        )

    async def request(self):
        async with self.repo.transaction():
            result = await self.service.create_request(
                machine_name="Desk",
                os_name="Windows",
                agent_version="1",
                codex_version="2",
                device_secret_sha256=secret_digest(self.secret),
                source_ip="unknown",
                verify_url="https://bench.example.test",
            )
        self.id = result["request_id"]
        self.lookup = dict(owner_actor_id=self.owner, user_code=result["user_code"])
        self.approval = dict(**self.lookup, pairing_id=self.id)
        self.device = dict(pairing_id=self.id, device_secret=self.secret)


async def test_pairing_rotates_agent_only_when_sandbox_is_unavailable(db):
    async with db() as session:
        station = Station(session)
        previous, original = await station.provisioning.ensure_relay_identity(
            station.owner
        )
        original_sandbox = station.cipher.decrypt(
            previous["sandbox_token_ciphertext"].encode()
        ).decode()
        await station.request()
        assert await station.service.approve(**station.approval) == {
            "status": "approved",
            "machine_name": "Desk",
        }
        station.sandbox.status.assert_not_awaited()
    async with db() as observer:
        repo = WorkbenchRepository(observer)
        service = station.client(repo)
        pairing = await repo.get_agent_pairing(station.id)
        assert pairing is not None
        assert pairing["decided_at"] and pairing["token_ciphertext"] is not None
        assert await service.lookup(**station.lookup) == {
            "status": "approved",
            "machine_name": "Desk",
            "id": station.id,
        }
        with pytest.raises(AgentPairingRejected):
            await service.lookup(**(station.lookup | {"owner_actor_id": str(uuid4())}))
        assert await service.receipt(
            owner_actor_id=station.owner, pairing_id=station.id
        ) == await service.lookup(**station.lookup)
        with pytest.raises(AgentPairingRejected):
            await service.receipt(owner_actor_id=str(uuid4()), pairing_id=station.id)
        with pytest.raises(AgentPairingRejected):
            await service.poll(**(station.device | {"device_secret": uuid4().hex}))
        received = await service.poll(**station.device)
        assert received["status"] == "approved"
        assert received["relay_user"] == previous["relay_user"]
        assert received["agent_token"] != original
        identity = await repo.get_relay_identity(station.owner)
        assert identity is not None
        user, *issued = station.relay.set_tokens.await_args.args
        assert (
            user == previous["relay_user"] and station.relay.set_tokens.await_count == 2
        )
        assert issued[0] == received["agent_token"] != original
        assert issued[1] == original_sandbox
        assert identity["registered_at"] is not None
        assert (
            station.cipher.decrypt(identity["agent_token_ciphertext"].encode()).decode()
            == issued[0]
        )
        assert (
            station.cipher.decrypt(
                identity["sandbox_token_ciphertext"].encode()
            ).decode()
            == original_sandbox
        )
        assert await service.lookup(**station.lookup) == {
            "status": "delivered",
            "machine_name": "Desk",
            "id": station.id,
        }
        assert await service.receipt(
            owner_actor_id=station.owner, pairing_id=station.id
        ) == await service.lookup(**station.lookup)
        assert (
            await observer.scalar(
                text(
                    "select count(*) from workbench_agent_audit_events where pairing_id=:id"
                ),
                {"id": station.id},
            )
            == 1
        )
        station.relay.revoke.assert_awaited_once_with(previous["relay_user"])


async def test_pairing_revokes_only_previous_agent_jti(db):
    async with db() as session:
        issuer = TokenIssuer(generate_private_key_pem(), issuer="pairing-test")
        station = Station(session, issuer=issuer)
        previous, old_agent = await station.provisioning.ensure_relay_identity(
            station.owner
        )
        assert old_agent is not None
        old_sandbox = station.cipher.decrypt(
            previous["sandbox_token_ciphertext"].encode()
        ).decode()
        await station.request()
        await station.service.approve(**station.approval)
        delivered = await station.service.poll(**station.device)

        assert delivered["status"] == "approved"
        assert delivered["agent_token"] != old_agent
        assert station.relay.revoke_jti.await_args.args == ([jti_of(old_agent)],)
        station.relay.revoke.assert_not_awaited()
        _, current_agent, current_sandbox = station.relay.set_tokens.await_args.args
        assert current_agent == delivered["agent_token"]
        assert current_sandbox == old_sandbox
        station.sandbox.status.assert_not_awaited()


@pytest.mark.parametrize("interrupt", ["cancel", "expire", "register", "audit"])
async def test_observe_issuance_and_prevent_late_delivery(db, monkeypatch, interrupt):
    async with db() as session:
        station = Station(session)
        await station.request()

        async def during_registration(user, agent, sandbox):
            async with db() as other:
                repo = WorkbenchRepository(other)
                reader = station.client(repo)
                assert (await reader.lookup(**station.lookup))["status"] == "issuing"
                assert await reader.poll(**station.device) == {"status": "issuing"}
                identity = await repo.get_relay_identity(station.owner)
                assert identity is not None and identity["registered_at"] is None
                with pytest.raises(RelayIdentityBusy):
                    await Station(other).service.approve(**station.approval)
                with pytest.raises(AgentPairingRejected):
                    await reader.deny(
                        owner_actor_id=station.owner, pairing_id=station.id
                    )
                if interrupt == "cancel":
                    assert await reader.cancel(**station.device) == {
                        "status": "unconfirmed"
                    }
                elif interrupt == "expire":
                    async with repo.transaction():
                        await repo.cleanup_agent_onboarding(
                            now=datetime.now(UTC) + timedelta(minutes=10)
                        )
                elif interrupt == "register":
                    raise ProvisionerFailed("registration interrupted")

        async def fail_audit(**kwargs):
            raise OSError("audit unavailable")

        monkeypatch.setattr(station.relay, "set_tokens", during_registration)
        monkeypatch.setattr(station.repo, "append_agent_audit_event", fail_audit)
        error = {"audit": OSError, "register": ProvisionerFailed}.get(
            interrupt, AgentPairingBusy
        )
        with pytest.raises(error):
            await station.service.approve(**station.approval)
        assert (await station.service.lookup(**station.lookup))[
            "status"
        ] == "unconfirmed"
        assert await station.service.poll(**station.device) == {"status": "unconfirmed"}
        row = await station.repo.get_agent_pairing(station.id)
        assert row is not None
        assert row["token_ciphertext"] is None and row["delivered_at"] is None


async def test_pairing_requires_independent_commit_then_one_real_delivery(db):
    async with db() as session:
        station = Station(session)
        await station.request()
        with pytest.raises(AgentPairingRejected):
            await station.service.receipt(
                owner_actor_id=station.owner, pairing_id=station.id
            )
        async with station.repo.transaction():
            with pytest.raises(RuntimeError, match="must commit"):
                await station.service.approve(**station.approval)
        station.relay.set_tokens.assert_not_awaited()
        assert (await station.service.lookup(**station.lookup))["status"] == "pending"
        assert (await station.service.approve(**station.approval))[
            "status"
        ] == "approved"
        assert (await station.service.lookup(**station.lookup))["status"] == "approved"
        result = await station.service.poll(**station.device)
        assert station.relay.set_tokens.await_args.args[:2] == (
            result["relay_user"],
            result["agent_token"],
        )
        assert await station.service.poll(**station.device) == {"status": "delivered"}
        assert (await station.service.lookup(**station.lookup))["status"] == "delivered"
        row = await station.repo.get_agent_pairing(station.id)
        assert row is not None and row["token_ciphertext"] is None
        assert (
            await session.scalar(
                text("select count(*) from workbench_agent_audit_events")
            )
            == 1
        )


async def test_next_identity_invalidates_an_uncollected_approval(db):
    async with db() as session:
        station = Station(session)
        station.sandbox.status.side_effect = None
        station.sandbox.status.return_value = {"status": "absent"}
        await station.request()
        await station.service.approve(**station.approval)
        old = station.device
        await station.request()
        await station.service.approve(**station.approval)
        assert await station.service.poll(**old) == {"status": "expired"}
        retired = await station.repo.get_agent_pairing(old["pairing_id"])
        assert retired is not None and retired["token_ciphertext"] is None
        assert retired["delivered_at"] is None
        result = await station.service.poll(**station.device)
        assert station.relay.set_tokens.await_count == 2
        assert station.relay.set_tokens.await_args.args[:2] == (
            result["relay_user"],
            result["agent_token"],
        )


async def test_crash_before_confirmation_survives_expiry_and_blocks_unsafe_downgrade(
    db,
):
    def migrate(sync, direction):
        path = (
            Path(__file__).resolve().parents[1]
            / "alembic/versions/20261222_0167_pairing_issue.py"
        )
        with Operations.context(MigrationContext.configure(sync.connection())):
            runpy.run_path(str(path))[direction]()

    async with db() as session:
        station = Station(session)
        await station.request()
        async with station.repo.transaction():
            await session.run_sync(migrate, "downgrade")
            await session.run_sync(migrate, "upgrade")
            assert await station.repo.update_agent_pairing(
                station.id,
                expected_status="pending",
                status="issuing",
                owner_actor_id=station.owner,
                decided_at=datetime.now(UTC),
            )
            await session.execute(
                text(
                    "update workbench_agent_pairings set expires_at=now() where id=:id"
                ),
                {"id": station.id},
            )

    async with db() as observer:
        repo = WorkbenchRepository(observer)
        reader = station.client(repo)
        assert (await reader.lookup(**station.lookup))["status"] == "unconfirmed"
        before = await repo.get_agent_pairing(station.id)
        assert before is not None and before["status"] == "issuing"
        assert await reader.poll(**station.device) == {"status": "unconfirmed"}
        with pytest.raises(IntegrityError, match="ck_workbench_agent_pairing_status"):
            async with observer.begin_nested():
                await observer.run_sync(migrate, "downgrade")
        saved = await repo.get_agent_pairing(station.id)
        assert saved is not None and saved["status"] == "unconfirmed"
        assert saved["decided_at"] == before["decided_at"]
        assert saved["owner_actor_id"] == before["owner_actor_id"]
        assert saved["token_ciphertext"] is None
