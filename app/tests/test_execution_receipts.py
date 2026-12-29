"""The business side can accept a different adapter without assuming Job fields."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from test_formal_script_execution_db import TARIFF

from app.application.workbench.script_budget import verify_proof
from app.domain.workbench.capabilities import CapabilityError, digest
from app.domain.workbench.execution_receipts import Delivery, Usage
from app.domain.workbench.script_pricing import rated_usage


def test_run_scoped_delivery_and_alternative_usage_without_infrastructure_ids():
    tariff = TARIFF.model_copy(update={"executor_revision": "fixture/7"})
    quote = tariff.quote()
    assert tariff.target.key != TARIFF.target.key
    assert quote["tariff_digest"] != TARIFF.quote()["tariff_digest"]
    run = uuid4()
    start = datetime.now(UTC)
    raw = {"receipt": "sample-8"}
    report = Delivery(
        run_id=run,
        executor_digest=tariff.target.key,
        state="finished",
        result={"exit_code": 0},
    )
    assert report.for_run(run, quote["executor_digest"]).result == {"exit_code": 0}
    with pytest.raises(CapabilityError):
        report.for_run(uuid4(), quote["executor_digest"])
    receipt = Usage(
        run_id=run,
        executor_digest=tariff.target.key,
        state="ended",
        unit="container_second",
        started_at=start,
        finished_at=start + timedelta(seconds=2),
        evidence=raw,
        evidence_digest=digest(raw),
    )
    amount, usage = rated_usage(quote, run, receipt)
    proof = dict(amount=amount, quote=quote, usage=usage)
    assert verify_proof(proof, run, quote) == amount == Decimal("0.02")
    for other in (
        receipt.model_copy(update={"unit": "cpu_second"}),
        receipt.model_copy(update={"run_id": uuid4()}),
        receipt.model_copy(update={"executor_digest": TARIFF.target.key}),
    ):
        with pytest.raises(CapabilityError):
            rated_usage(quote, run, other)
    usage["meter"]["evidence"]["receipt"] = "changed"
    with pytest.raises(ValueError):
        verify_proof(proof, run, quote)


@pytest.mark.parametrize(
    "reply",
    [{}, {"requested": 1}, {"requested": False}, {"requested": True, "finished": True}],
)
async def test_stop_request_needs_a_valid_acknowledgement(reply):
    import httpx

    from app.infrastructure.workbench.skill_executor import SkillExecutor

    client = SkillExecutor(
        "http://test",
        "unused",
        transport=httpx.MockTransport(lambda req: httpx.Response(202, json=reply)),
    )
    with pytest.raises(CapabilityError):
        await client.request_stop(str(uuid4()), str(uuid4()))


def test_mismatched_revision_rejected_at_configuration_and_at_trial_preview():
    from types import SimpleNamespace

    from test_config_security import production_settings

    from app.application.workbench.source_tasks import script_quote

    config = dict(WORKBENCH_PROVISIONER_URL=TARIFF.provisioner_url)
    production_settings(**config, workbench_script_tariff=TARIFF)
    other = TARIFF.model_copy(update={"executor_revision": "different"})
    with pytest.raises(ValueError, match="configured provisioner"):
        production_settings(**config, workbench_script_tariff=other)
    svc = SimpleNamespace(
        operations=SimpleNamespace(script_tariff=TARIFF),
        script_executor=SimpleNamespace(target=other.target),
    )
    with pytest.raises(CapabilityError, match="executor is unavailable"):
        script_quote(svc)
