"""Only the workbench receipt worker can use this relation."""

from app.domain.billing_usage import UsageAck, UsageRecord
from app.infrastructure.external.service_client import ServiceClient, service_relation


class UsageReceiver:
    def __init__(self, client: ServiceClient):
        self.client = client

    async def send(self, record: UsageRecord, *, lookup: bool) -> UsageAck | None:
        path = "/api/internal/v1/billing/usage"
        status, data = await self.client.request(
            "POST",
            path + "/lookup" if lookup else path,
            json=record.model_dump(mode="json"),
        )
        if status != 200:
            raise ValueError("Missing usage response")
        if lookup and data is None:
            return None
        return UsageAck.model_validate(data)


def receiver():
    relation = service_relation("knowservice", "billing-usage")
    return UsageReceiver(ServiceClient(relation, timeout=5)) if relation else None
