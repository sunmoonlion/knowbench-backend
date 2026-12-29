"""沙箱按需拉起（0003 D9）：用户的 key（设置页登记）→ 会合点身份 → 供给器建 pod → 登记为该用户的沙箱。

一用户一个沙箱。厂商 key 只在这里解密、只在内存里经过、经内网送到供给器，不落日志不进事件。
会合点令牌由工作台签发（每用户一对），密文入库，经管理通道登记到会合点；代理令牌只在签发时回给用户一次。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime
from typing import Any

from app.application.ports.workbench import (
    Cipher,
    Provisioner,
    RelayAdmin,
    WorkbenchStore,
)
from app.application.workbench.tokens import TokenIssuer, jti_of
from app.domain.workbench.engine_release import CODEX_VERSION
from app.domain.workbench.errors import RelayIdentityChanged, WorkbenchError

log = logging.getLogger(__name__)


class ProvisioningUnavailable(WorkbenchError):
    code = "provisioning_unavailable"
    http_status = 503


class NoCredential(WorkbenchError):
    code = "no_active_credential"
    http_status = 409


class ProvisionerFailed(WorkbenchError):
    code = "provisioner_failed"
    http_status = 502


class InstructionPrepareNotSent(ProvisionerFailed):
    """Connection establishment failed before the reservation could reach the provisioner."""


class SandboxChanged(WorkbenchError):
    code = "sandbox_changed"
    http_status = 409


class SandboxCapacityFull(WorkbenchError):
    """F-SBX-08：全局沙箱数到上限。已有沙箱的用户不受影响（更新照常），新用户稍后再试。"""

    code = "sandbox_capacity_full"
    http_status = 503


class RelayAdminFailed(WorkbenchError):
    code = "relay_admin_failed"
    http_status = 502


def relay_user_for(owner_actor_id: str) -> str:
    """稳定、可读、合 DNS 标签：u-<actor id 前 12 位>。"""
    return "u-" + re.sub(r"[^0-9a-f]", "", owner_actor_id.lower())[:12]


class SandboxProvisioning:
    def __init__(
        self,
        repo: WorkbenchStore,
        *,
        cipher: Cipher,
        provisioner: Provisioner,
        relay_admin: RelayAdmin,
        relay_public_url: str,
        codex_version: str = CODEX_VERSION,
        issuer: TokenIssuer | None = None,
        global_limit: int = 0,
        records_url: str = "",
    ) -> None:
        self.records_url = records_url  # 空 = 沙箱里不配读项目记录的工具服务
        self.repo = repo
        self.cipher = cipher
        self.provisioner = provisioner
        self.relay_admin = relay_admin
        self.relay_public_url = relay_public_url
        self.codex_version = codex_version
        self.issuer = issuer  # D10：有签名密钥时发 JWT；否则不透明随机令牌
        self.global_limit = global_limit  # F-SBX-08；0 = 不设上限

    def identity_metadata(self, row: dict[str, Any]) -> dict[str, Any]:
        # Metadata only from our stored credential, never a browser-provided JWT.
        token = self.cipher.decrypt(row["agent_token_ciphertext"].encode()).decode()
        expires = None
        try:
            part = token.split(".")[1]
            exp = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))[
                "exp"
            ]
            if isinstance(exp, int) and not isinstance(exp, bool):
                expires = datetime.fromtimestamp(exp, UTC).isoformat()
        except (IndexError, KeyError, ValueError, TypeError, OverflowError):
            pass  # legacy opaque tokens have no declared expiry
        return {
            "agent_token_expires_at": expires,
            "identity_revision": hashlib.sha256(
                row["agent_token_ciphertext"].encode()
            ).hexdigest(),
        }

    async def ensure_relay_identity(
        self, owner: str
    ) -> tuple[dict[str, Any], str | None]:
        """返回 (身份行, 新签发的代理令牌或 None)。令牌只在首次签发时明文返回。"""
        row = await self.repo.get_relay_identity(owner)
        fresh: str | None = None
        if row is None:
            row = await self._issue_identity(owner)
            fresh = row["_agent_token"]
        assert row is not None
        agent_token = self.cipher.decrypt(
            row["agent_token_ciphertext"].encode()
        ).decode()
        sandbox_token = self.cipher.decrypt(
            row["sandbox_token_ciphertext"].encode()
        ).decode()
        await self._register(row["relay_user"], agent_token, sandbox_token)
        async with self.repo.transaction():
            await self.repo.mark_relay_registered(owner)
        row["_sandbox_token"] = sandbox_token
        return row, fresh

    async def issue_agent_identity_for_pairing_in_operation(
        self, owner: str
    ) -> dict[str, Any]:
        """换发本机 Link 凭据；不触碰独立的沙箱凭据或供给器。"""
        old = await self.repo.get_relay_identity(owner)
        if old is None:
            identity, fresh = await self.ensure_relay_identity(owner)
            if fresh is None:
                raise ProvisionerFailed("could not issue agent identity")
            return {
                "url": self.relay_public_url,
                "user": identity["relay_user"],
                "agent_token": fresh,
                **self.identity_metadata(identity),
            }

        relay_user = old["relay_user"]
        old_agent = self.cipher.decrypt(old["agent_token_ciphertext"].encode()).decode()
        sandbox_token = self.cipher.decrypt(
            old["sandbox_token_ciphertext"].encode()
        ).decode()
        agent_token = (
            self.issuer.agent_token(relay_user).token
            if self.issuer is not None
            else secrets.token_urlsafe(32)
        )

        # The account has one active local Link. Replace its agent credential,
        # while preserving the separately scoped sandbox credential in both the
        # identity store and relay. A pending or unavailable sandbox must not
        # strand local-device pairing after the agent token has been rotated.
        async with self.repo.transaction():
            await self.repo.put_relay_identity(
                owner,
                relay_user=relay_user,
                agent_token_ciphertext=self.cipher.encrypt(
                    agent_token.encode()
                ).decode(),
                sandbox_token_ciphertext=old["sandbox_token_ciphertext"],
            )
        old_jti = jti_of(old_agent)
        if old_jti:
            await self.relay_admin.revoke_jti([old_jti])
        else:
            # Opaque development credentials have no per-token revoke. Replace
            # the user's relay entry below with the unchanged sandbox credential.
            await self.relay_admin.revoke(relay_user)
        await self._register(relay_user, agent_token, sandbox_token)
        async with self.repo.transaction():
            await self.repo.mark_relay_registered(owner)
        current = await self.repo.get_relay_identity(owner)
        if current is None:
            raise ProvisionerFailed("could not confirm agent identity")
        return {
            "url": self.relay_public_url,
            "user": relay_user,
            "agent_token": agent_token,
            **self.identity_metadata(current),
        }

    def _mint(self, relay_user: str) -> tuple[str, str]:
        if self.issuer is not None:
            return (
                self.issuer.agent_token(relay_user).token,
                self.issuer.sandbox_token(relay_user, sandbox=relay_user).token,
            )
        return secrets.token_urlsafe(32), secrets.token_urlsafe(32)

    async def _issue_identity(self, owner: str) -> dict[str, Any]:
        relay_user = relay_user_for(owner)
        agent, sandbox = self._mint(relay_user)
        async with self.repo.transaction():
            await self.repo.put_relay_identity(
                owner,
                relay_user=relay_user,
                agent_token_ciphertext=self.cipher.encrypt(agent.encode()).decode(),
                sandbox_token_ciphertext=self.cipher.encrypt(sandbox.encode()).decode(),
            )
        row = await self.repo.get_relay_identity(owner)
        assert row is not None
        row["_agent_token"] = agent
        return row

    async def _register(
        self, relay_user: str, agent_token: str, sandbox_token: str
    ) -> None:
        """D10：先推公钥（边缘验 JWT 用），再登记一份令牌——没有公钥的会合点（开发）靠登记表配对。"""
        if self.issuer is not None:
            await self.relay_admin.set_public_key(self.issuer.public_pem())
        await self.relay_admin.set_tokens(relay_user, agent_token, sandbox_token)

    async def rotate_relay_identity(
        self, owner: str, expected_revision: str
    ) -> dict[str, Any]:
        async with self.repo.relay_identity_operation(owner):
            return await self._rotate_relay_identity(owner, expected_revision)

    async def _rotate_relay_identity(
        self, owner: str, expected_revision: str
    ) -> dict[str, Any]:
        """撤换：旧令牌按 jti 吊销（推到会合点，F-RELAY-06），签新的一对，沙箱在线就用新沙箱令牌滚动。
        新代理令牌只在这次响应里出现一次。"""
        old = await self.repo.get_relay_identity(owner)
        if old is None:
            raise NoCredential("no relay identity to rotate; provision a sandbox first")
        if self.identity_metadata(old)["identity_revision"] != expected_revision:
            raise RelayIdentityChanged(
                "Identity changed; refresh before explicitly rotating again"
            )
        old_tokens = [
            self.cipher.decrypt(old[k].encode()).decode()
            for k in ("agent_token_ciphertext", "sandbox_token_ciphertext")
        ]
        jtis = [j for j in (jti_of(t) for t in old_tokens) if j]
        row = await self._issue_identity(owner)
        if jtis:
            await self.relay_admin.revoke_jti(jtis)
        else:
            await self.relay_admin.revoke(row["relay_user"])
        sandbox_token = self.cipher.decrypt(
            row["sandbox_token_ciphertext"].encode()
        ).decode()
        await self._register(row["relay_user"], row["_agent_token"], sandbox_token)
        async with self.repo.transaction():
            await self.repo.mark_relay_registered(owner)
        live = await self.provisioner.status(row["relay_user"])
        sandbox_rolled = False
        if live.get("status") not in (None, "absent", "deleted"):
            credential = await self._sandbox_credential(owner)
            if credential is not None:
                await self._upsert_sandbox(owner, row, sandbox_token, credential)
                sandbox_rolled = True
        return {
            "relay": {
                "url": self.relay_public_url,
                "user": row["relay_user"],
                "agent_token": row["_agent_token"],
                **self.identity_metadata(row),
            },
            "revoked": len(jtis) or 2,
            "sandbox_rolled": sandbox_rolled,
        }

    async def rotate_relay_identity_in_operation(
        self, owner: str, expected_revision: str
    ) -> dict[str, Any]:
        """Rotate while the caller already holds `relay_identity_operation`.

        Pairing approval must serialize the pairing decision and identity rotation
        under the same owner-level advisory lock; this method deliberately does not
        acquire a nested lock.
        """
        return await self._rotate_relay_identity(owner, expected_revision)

    async def _check_capacity(self, owner: str) -> None:
        """F-SBX-08：只挡"新增一个沙箱"；已有沙箱（在跑或启动中）的用户更新不受限。"""
        if not self.global_limit or await self.repo.has_live_provisioned_sandbox(owner):
            return
        live = await self.repo.count_live_provisioned_sandboxes()
        if live >= self.global_limit:
            log.warning(
                "sandbox capacity full live=%s limit=%s owner=%s",
                live,
                self.global_limit,
                owner,
            )
            raise SandboxCapacityFull(
                "sandbox capacity is full, please try again later"
            )

    async def _sandbox_credential(self, owner: str) -> dict[str, Any] | None:
        # A sandbox carries one key. Do not replace an explicit choice just
        # because a different connection was registered more recently.
        pins = (await self.repo.get_prefs(owner))["role_bindings"]
        credentials = {p["credential_id"] for p in pins.values()}
        if len(credentials) > 1:
            raise NoCredential("当前沙箱只支持一条模型连接，请核对各角色的账号。")
        selected = next(iter(credentials), None)
        current = await self.repo.current_sandbox(owner)
        provider = self.provisioner.config.model_provider
        if selected is None and current and current.get("model_credential_id"):
            selected = str(current["model_credential_id"])
        if selected is None:
            choices = [
                str(c["id"])
                for c in await self.repo.list_credentials(owner)
                if c["status"] == "active"
                and not c["sandbox_id"]
                and (not provider or c["provider"] == provider)
                and (
                    not self.provisioner.config.model
                    or self.provisioner.config.model in c["model_names"]
                )
            ]
            if len(choices) != 1:
                return None
            selected = choices[0]
        record = await self.repo.active_credential(owner, credential_id=selected)
        if not record or (provider and record["provider"] != provider):
            return None
        if record["sandbox_id"] and (
            not current
            or not current["provisioned"]
            or str(record["sandbox_id"]) != str(current["id"])
        ):
            return None
        if any(
            p["provider"] != record["provider"]
            or p["model"] not in record["model_names"]
            for p in pins.values()
        ):
            return None
        return record

    async def _upsert_sandbox(
        self,
        owner: str,
        identity: dict[str, Any],
        sandbox_token: str,
        credential: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        model_key = self.cipher.decrypt(credential["ciphertext"].encode()).decode()
        # 用户自己填的接入地址优先；没填用部署配置里的厂商默认（0021 §二之 2）
        spec = {
            "model_provider": self.provisioner.config.model_provider,
            "model": self.provisioner.config.model,
            "provider_base_url": credential.get("base_url")
            or self.provisioner.config.provider_base_url,
            "model_key": model_key,
            "model_credential_id": str(credential["id"]),
            "relay_token": sandbox_token,
            "relay_user": identity["relay_user"],
        }
        # 不再发 knowbase 的令牌：用户的沙箱到不了平台的数（数据拓扑，待办账 111）
        if self.issuer is not None:
            if self.records_url:
                # 专家读本项目别的对话与底稿的工具服务。供给器认得这两项之后才会配进沙箱
                spec["records_mcp_url"] = self.records_url
                spec["records_mcp_token"] = self.issuer.records_token(
                    identity["relay_user"],
                    owner_actor_id=owner,
                    sandbox=identity["relay_user"],
                ).token
        result = await self.provisioner.upsert(identity["relay_user"], spec)
        del model_key, spec
        async with self.repo.transaction():
            sb_id = await self.repo.upsert_provisioned_sandbox(
                owner_actor_id=owner,
                app_server_url=result["app_server_url"],
                token_ref="inline:" + result["app_server_token"],
                model_credential_id=str(credential["id"]),
                codex_version=self.codex_version,
                relay_user=identity["relay_user"],
                status=result.get("status", "starting"),
            )
        return sb_id, result

    async def provision(self, owner: str) -> dict[str, Any]:
        async with self.repo.relay_identity_operation(
            owner, limit_new_sandboxes=bool(self.global_limit)
        ):
            return await self._provision(owner)

    async def _provision(self, owner: str) -> dict[str, Any]:
        credential = await self._sandbox_credential(owner)
        if credential is None:
            raise NoCredential("register a model key in settings first")
        await self._check_capacity(owner)
        identity, fresh_agent_token = await self.ensure_relay_identity(owner)
        sb_id, result = await self._upsert_sandbox(
            owner, identity, identity["_sandbox_token"], credential
        )
        out = {
            "sandbox_id": sb_id,
            "app_server_url": result["app_server_url"],
            "status": result.get("status"),
            "ready": bool(result.get("ready")),
            "relay": {
                "url": self.relay_public_url,
                "user": identity["relay_user"],
                "agent_token": fresh_agent_token,
                **self.identity_metadata(identity),
            },
            "credential_hint": credential["hint"],
        }
        log.info(
            "sandbox provisioned owner=%s relay_user=%s status=%s",
            owner,
            identity["relay_user"],
            out["status"],
        )
        return out

    async def status(self, owner: str) -> dict[str, Any]:
        identity = await self.repo.get_relay_identity(owner)
        if identity is None:
            return {"status": "absent", "ready": False}
        sandbox = next(
            (
                row
                for row in await self.repo.list_sandboxes(owner_actor_id=owner)
                if row.get("provisioned")
            ),
            None,
        )
        result = await self._observed_status(owner, identity["relay_user"], sandbox)
        return {
            **result,
            "sandbox_id": str(sandbox["id"]) if sandbox else None,
            "provision_revision": str(sandbox["provision_revision"])
            if sandbox
            else None,
            "relay_user": identity["relay_user"],
            **self.identity_metadata(identity),
        }

    async def _observed_status(
        self, owner: str, relay_user: str, sandbox: dict[str, Any] | None
    ) -> dict[str, Any]:
        # A terminating deployment may still report a ready pod. Only a new
        # explicit provision can use the released slot again.
        deleted = {"status": "deleted", "ready": False}
        if sandbox and sandbox["status"] == "deleted":
            return deleted
        result = await self.provisioner.status(relay_user)
        if sandbox is None:
            if result.get("ready"):
                raise SandboxChanged("Check the original sandbox installation")
            return result

        # The network read may have overlapped a delete, a new installation
        # or a newer poll. Lock only after the GET.
        async with self.repo.transaction():
            sid = str(sandbox["id"])
            current = await self.repo.get_sandbox(
                sid, owner_actor_id=owner, for_update=True
            )
            if (
                current["provision_revision"] != sandbox["provision_revision"]
                or current["relay_user"] != relay_user
            ):
                raise SandboxChanged("Sandbox changed during status check")
            if current["status"] == "deleted":
                return deleted
            if current["status"] == result.get("status"):
                return result
            if current["status"] != sandbox["status"]:
                raise SandboxChanged("Sandbox status changed during check")
            if result.get("status"):
                await self.repo.set_sandbox_status(
                    sid,
                    result["status"],
                    revision=str(sandbox["provision_revision"]),
                    previous=sandbox["status"],
                )
        return result

    async def deprovision(
        self, owner: str, *, sandbox_id: str, revision: str, purge: bool = False
    ) -> dict[str, Any]:
        async with self.repo.relay_identity_operation(owner):
            sandboxes = await self.repo.list_sandboxes(owner_actor_id=owner)
            current = next((row for row in sandboxes if row.get("provisioned")), None)
            if (
                current is None
                or str(current["id"]) != sandbox_id
                or str(current["provision_revision"]) != revision
            ):
                raise SandboxChanged("refresh the sandbox before confirming deletion")
            if current["status"] == "deleted" and not purge:
                return {"status": "deleted"}
            identity = await self.repo.get_relay_identity(owner)
            if identity is None or current["relay_user"] != identity["relay_user"]:
                raise SandboxChanged("sandbox relay identity has changed")
            result = await self.provisioner.delete(identity["relay_user"], purge=purge)
            async with self.repo.transaction():
                await self.repo.set_sandbox_status(
                    sandbox_id, "deleted", revision=revision
                )
            return {"status": "deleted", **result}
