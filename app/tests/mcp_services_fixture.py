"""Published directory for tests exercising existing account flows."""

from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import text

from app.domain.workbench.mcp_services import McpService
from app.infrastructure.workbench import mcp_deployments

MAIL = "https://tools.example.test/mcp"
RECORDS = "https://records.example.test/mcp"
OUTPUT = "https://knowbench.example.test/api/mcp/workbench"


def service(url, *, oauth=False):
    return McpService(
        service_id=uuid5(NAMESPACE_URL, url + "/oauth" if oauth else url),
        name="Office",
        provider="Office",
        purpose="Read mail",
        revision=1,
        url=url,
        audience="personal",
        environment="test",
        authentication=("oauth",) if oauth else ("none", "bearer"),
        provider_id="mcp" if oauth else None,
    )


def directory(monkeypatch, *services):
    monkeypatch.setattr(
        mcp_deployments,
        "get_settings",
        lambda: SimpleNamespace(workbench_mcp_services=services, env="test"),
    )


def oauth() -> dict:
    return service(MAIL, oauth=True).binding()


async def enable_identity(db, monkeypatch):
    spec = McpService.model_validate(
        dict(service(MAIL).model_dump(), account_url="https://tools.example.test/me")
    )
    directory(monkeypatch, spec)
    async with db.begin() as s:
        await s.execute(
            text(
                "UPDATE workbench_mcp_deployments SET config_digest=:digest WHERE service_id=:sid"
            ),
            dict(digest=spec.fingerprint, sid=spec.service_id),
        )


async def publish(session, monkeypatch):
    plain = [service(url) for url in (MAIL, RECORDS, OUTPUT)]
    directory(monkeypatch, *plain)
    for spec in [*plain, service(MAIL, oauth=True)]:
        await session.execute(
            text("""
          WITH approval AS (INSERT INTO workbench_mcp_requests
            (owner_actor_id,name,documentation,state,reviewer,public_reason,service_id)
            VALUES(gen_random_uuid(),'Office','https://office.example/guide','accepted',gen_random_uuid(),'ok',:service)
            RETURNING id)
          INSERT INTO workbench_mcp_deployments
            (service_id,environment,revision,config_digest,status,attempt,actor_id,request_id)
          SELECT :service,'test',1,:digest,'ready',:attempt,gen_random_uuid(),id FROM approval
        """),
            dict(service=spec.service_id, digest=spec.fingerprint, attempt=uuid4()),
        )
