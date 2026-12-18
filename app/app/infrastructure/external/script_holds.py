"""The test-only funding identity has no model, payment or release permissions outside simulation."""

from app.domain.script_holds import HoldAction, HoldReceipt
from app.infrastructure.external.service_client import ServiceClient, service_relation
from core.config import get_settings


class SimulationClient:
    def __init__(self, client: ServiceClient):
        self.client = client

    async def send(self, cmd: HoldAction):
        status, data = await self.client.request(
            "POST",
            "/api/internal/v1/billing/simulated-holds",
            json=cmd.model_dump(mode="json"),
        )
        if status != 200:
            raise ValueError("Cannot verify funding")
        return HoldReceipt.model_validate(data)


def simulated_client():
    if get_settings().env != "test":
        return None
    relation = service_relation("knowservice", "simulated-holds")
    return SimulationClient(ServiceClient(relation, timeout=5)) if relation else None
