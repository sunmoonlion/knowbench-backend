from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.workbench.capabilities import digest
from app.domain.workbench.link_operations import (
    Begin,
    Decision,
    LocalEvent,
    LocalKey,
    LocalReceipt,
    RecordedAction,
)
from scripts.link_contract import bundle


def example():
    return deepcopy(bundle()[0]["begin.sample.json"])


def test_private_links_are_closed_and_bound_to_one_turn():
    original = example()
    record = Begin.model_validate(original)
    assert record.model_dump() == original
    for patch in [
        dict(device_id="abc"),
        dict(generation=0),
        dict(command="ping"),
        dict(task_digest="a" * 64),
        dict(task={**original["task"], "key": "OTHER"}),
    ]:
        with pytest.raises(ValidationError):
            Begin.model_validate({**original, **patch})
    for patch in [
        dict(cost="0.01"),
        dict(expires=original["task"]["issued"] + 301),
        dict(account="a\ncode"),
        dict(driver_digest="a" * 64),
        dict(driver_version="other"),
        dict(target=dict(mode="browser", site="https://example.local/file")),
        dict(target=dict(mode="browser", site="https://example.test/file?leak")),
        dict(target=dict(mode="browser", site="https://127.0.0.1/")),
        dict(
            target=dict(
                mode="desktop", image="C:\\usr.exe", binary="a" * 64, version="1.0"
            )
        ),
    ]:
        change = {**original["task"], **patch}
        with pytest.raises(ValidationError):
            Begin.model_validate(
                {**original, "task": change, "task_digest": digest(change)}
            )


def test_one_decision_for_one_pending_step():
    key = example()
    del key["task"]
    base = LocalKey.model_validate(key)
    decision = Decision(
        **base.model_dump(), revision=2, directive="allow", challenge=str(uuid4())
    )
    for patch in [
        dict(challenge=None),
        dict(directive="resume"),
        dict(revision=-1),
        dict(target="other"),
    ]:
        with pytest.raises(ValidationError):
            Decision.model_validate({**decision.model_dump(), **patch})


def test_partial_receipts_never_supply_a_value_or_cover_up_an_uncertain_click():
    key = example()
    del key["task"]
    history = [
        {"stage": stage, "proof": "f" * 64}
        for stage in (
            "claimed",
            "approved",
            "fill_sent",
            "filled",
            "query_sent",
            "verified",
        )
    ]
    receipt = LocalReceipt(
        **key,
        status="completed",
        reason="none",
        revision=12,
        events=[LocalEvent.model_validate(e) for e in history],
        value="2026-05-04",
        challenge=None,
        pending=None,
    )
    unfinished = {
        **receipt.model_dump(),
        "status": "unknown",
        "reason": "disconnected",
        "value": None,
        "events": history[:-1],
    }
    LocalReceipt.model_validate(unfinished)
    for change in [
        dict(value="2026-05-04"),
        dict(status="stopped"),
        dict(status="completed", reason="none"),
        dict(events=history[1:]),
        dict(events=history[:2] + history[3:]),
        dict(revision=1),
        dict(status="waiting", reason="none", pending="fill", challenge=str(uuid4())),
    ]:
        with pytest.raises(ValidationError):
            LocalReceipt.model_validate({**unfinished, **change})


def current_request():
    import time

    req = example()
    now = int(time.time())
    req["task"].update(issued=now, expires=now + 240)
    req["task_digest"] = digest(req["task"])
    return Begin.model_validate(req)


def receipt_factory(request):
    payload = request.model_dump(exclude={"task"})
    events = [dict(stage="claimed", proof=request.task_digest)]

    def result(*steps, revision, status="active", pending=None, value=None):
        for stage in steps:
            events.append(
                dict(stage=stage, proof=digest([events[-1]["proof"], stage, value]))
            )
        return LocalReceipt.model_validate(
            dict(
                **payload,
                events=events,
                revision=revision,
                status=status,
                reason="none",
                challenge=str(uuid4()) if pending else None,
                pending=pending,
                value=value,
            )
        )

    return result


def test_manifest_observation_cannot_change_format_or_add_a_path():
    from app.application.workbench.link_lookup import verify_receipt
    from app.domain.workbench.capabilities import CapabilityOutcomeUnknown

    raw = example()
    form = raw["task"]["form"]
    labels = dict(
        kind="file_manifest",
        version_label="版本",
        bytes_label="字节数",
        sha256_label="SHA-256",
    )

    def revise(fmt):
        form.update(format=fmt, label="发货明细")
        return Begin.model_validate(dict(raw, task_digest=digest(raw["task"])))

    for change in (
        dict(path="/export"),
        dict(bytes_label="订单号"),
        dict(version_label="单号"),
        dict(sha256_label="测试员工 7"),
        dict(version_label="版本\n"),
        dict(bytes_label="SHA"),
    ):
        with pytest.raises(ValidationError):
            revise(dict(labels, **change))
    listing = dict(name="shipments.csv", bytes=544, sha256="f" * 64, version="r13")

    def verified(request, value):
        return receipt_factory(request)(
            "launch_sent",
            "launched",
            "approved",
            "fill_sent",
            "filled",
            "query_sent",
            "verified",
            revision=15,
            status="completed",
            value=value,
        )

    request = revise(labels)
    receipt = verified(request, listing)
    verify_receipt(request, receipt)
    for change in (
        dict(path="/any"),
        dict(name="../file"),
        dict(bytes="544"),
        dict(bytes=0),
        dict(bytes=524289),
        dict(name="ARGUMENTS.json"),
    ):
        with pytest.raises(ValidationError):
            verified(request, dict(listing, **change))
    for value in ["2026-10-02", dict(listing, name="COM1.csv")]:
        with pytest.raises(CapabilityOutcomeUnknown):
            verify_receipt(request, verified(request, value))
    tampered = receipt.model_dump()
    tampered["value"]["bytes"] += 1
    with pytest.raises(CapabilityOutcomeUnknown):
        verify_receipt(request, LocalReceipt.model_validate(tampered))
    scalar = revise("date")
    with pytest.raises(CapabilityOutcomeUnknown):
        verify_receipt(scalar, verified(scalar, listing))


async def test_replaced_driver_allows_history_but_cannot_start_a_stream(monkeypatch):
    from unittest.mock import Mock

    from test_workbench_agent_service import issuer

    from app.domain.workbench import link_inventory
    from app.infrastructure.workbench.agent_service_ws import WsAgentService

    request = current_request()
    monkeypatch.setattr(link_inventory, "DRIVER", "replacement")
    original = RecordedAction.model_validate(request.model_dump())
    assert original.task_digest == request.task_digest
    with pytest.raises(ValidationError):
        Begin.model_validate(original.model_dump())
    service = WsAgentService("ws://127.0.0.1:1", issuer())
    stream = Mock()
    monkeypatch.setattr(service, "_stream", stream)
    with pytest.raises(ValidationError):
        await service.run_local(request, Mock())
    stream.assert_not_called()


async def test_real_socket_uses_one_connection_and_a_fresh_decision_for_every_send():
    import json
    from unittest.mock import AsyncMock

    from test_workbench_agent_service import issuer
    from websockets.asyncio.server import serve

    from app.application.workbench.link_lookup import LocalReview
    from app.infrastructure.workbench.agent_service_ws import WsAgentService

    request = current_request()
    report = receipt_factory(request)
    responses = [
        report(revision=1),
        report(revision=2, status="waiting", pending="launch"),
        report(
            "launch_sent",
            "launched",
            "approved",
            revision=7,
            status="waiting",
            pending="fill",
        ),
        report("fill_sent", "filled", revision=11, status="waiting", pending="query"),
        report(
            "query_sent",
            "verified",
            revision=15,
            status="completed",
            value="2026-04-18",
        ),
    ]
    sent = []

    async def handler(ws):
        hello = json.loads(await ws.recv())
        assert hello["role"] == "workbench" and hello["user"] == request.task.relay_user
        await ws.send(
            json.dumps({"type": "welcome", "conn": "link01", "kind": "service"})
        )
        for seq, event in enumerate(responses, start=1):
            msg = json.loads(await ws.recv())
            assert msg["id"] == seq
            sent.append((msg["method"], msg["params"]))
            await ws.send(
                json.dumps(dict(jsonrpc="2.0", id=seq, result=event.model_dump()))
            )
        await ws.wait_closed()

    authorize, observe = AsyncMock(return_value="run"), AsyncMock()
    async with serve(handler, "127.0.0.1", 0) as server:
        service = WsAgentService(
            f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}", issuer()
        )
        result = await service.run_local(
            request, LocalReview(request, authorize, observe)
        )
    assert result == responses[-1]
    assert sent[0] == ("ui/begin", request.model_dump())
    for i, (method, params) in enumerate(sent[1:]):
        assert method == "ui/decision"
        decision = Decision.model_validate(params)
        assert decision.challenge == responses[i].challenge
        assert decision.directive == ("poll" if i == 0 else "allow")
    assert observe.await_count == 5 and authorize.await_count == 4


async def test_cancelled_input_cannot_be_forged_into_success_or_permitted_after_revocation():
    from unittest.mock import AsyncMock

    from app.application.workbench.link_lookup import LocalReview
    from app.domain.workbench.capabilities import (
        CapabilityError,
        CapabilityOutcomeUnknown,
    )

    request = current_request()
    report = receipt_factory(request)
    initial = report(revision=1)
    pending = report(revision=2, status="waiting", pending="launch")
    authorize = AsyncMock(side_effect=["run", CapabilityError("revoked")])
    review = LocalReview(request, authorize, AsyncMock())
    first = await review(initial)
    assert first and first.directive == "poll"
    answer = await review(pending)
    assert answer and answer.directive == "revoke" and answer.challenge is None
    with pytest.raises(CapabilityOutcomeUnknown):
        await review(initial)
    with pytest.raises(CapabilityOutcomeUnknown):
        await review(report("launch_sent", "launched", "approved", revision=5))
    with pytest.raises(CapabilityOutcomeUnknown):
        await review(pending.model_copy(update={"generation": 2}))


async def test_lost_reply_can_only_query_the_exact_action():
    from unittest.mock import AsyncMock

    from app.application.workbench.link_lookup import recover
    from app.domain.workbench.capabilities import CapabilityOutcomeUnknown

    request = current_request()
    record = receipt_factory(request)(
        "launch_sent",
        "launched",
        "approved",
        "fill_sent",
        "filled",
        "query_sent",
        "verified",
        revision=15,
        status="completed",
        value="2026-03-01",
    )
    service = AsyncMock()
    service.call.return_value = record.model_dump()
    assert await recover(service, request) == record
    service.call.assert_awaited_once_with(
        request.task.relay_user,
        "ui/receipt",
        request.model_dump(exclude={"task"}),
        wait_seconds=5,
    )
    for change in (
        dict(value="2026-04-01"),
        dict(device_id=str(uuid4())),
        dict(action_id=str(uuid4())),
    ):
        service.call.return_value = {**record.model_dump(), **change}
        with pytest.raises(CapabilityOutcomeUnknown):
            await recover(service, request)
    assert all(call.args[1] == "ui/receipt" for call in service.call.await_args_list)
