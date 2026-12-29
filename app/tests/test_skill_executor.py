import hashlib
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.script_contract_generated import SCRIPT_API
from app.infrastructure.workbench.skill_executor import SkillExecutor


def test_script_contract_matches_provider_lock():
    app = Path(__file__).resolve().parents[1]
    consumer = app / "app/domain/workbench/script_contract_generated.py"
    lock = json.loads(consumer.with_suffix(".lock.json").read_text())
    source = consumer.read_bytes().split(b"\n", 1)[1]
    assert hashlib.sha256(source).hexdigest() == lock["sha256"]
    assert lock["provider"] == "sandbox-platform/provisioner/script_contract.py"
    provider = (
        app.parents[2]
        / "sunmoonun/infrastructure/build/component-images"
        / lock["provider"]
    )
    assert source == provider.read_bytes()


async def test_executor_authentication_strict_result_and_no_redirects():
    owner, run = str(uuid4()), str(uuid4())
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer private-provider-token"
        assert request.url.path == f"{SCRIPT_API}/script-executions/{owner}/{run}"
        return httpx.Response(200, json={"state": "finished"})

    executor = SkillExecutor(
        "http://provisioner.test",
        "private-provider-token",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ValueError):
        await executor.status(owner, run)
    assert len(calls) == 1


@pytest.mark.parametrize("receipt", [{"stopped": False}, {}, {"accepted": True}])
async def test_stop_requires_confirmed_termination(receipt):
    executor = SkillExecutor(
        "http://provisioner.test",
        "private-provider-token",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=receipt)
        ),
    )
    with pytest.raises(CapabilityError, match="termination is not confirmed"):
        await executor.cancel(str(uuid4()), str(uuid4()))


async def test_local_prepare_failure_is_proven_unbilled_but_invalid_reply_is_not():
    from app.domain.workbench.capabilities import ScriptNotProvisioned

    sent = []

    def invalid_reply(request):
        sent.append(request.method)
        return httpx.Response(200, json={"state": "finished"})

    executor = SkillExecutor(
        "http://test", "test-only", transport=httpx.MockTransport(invalid_reply)
    )
    owner, run = str(uuid4()), str(uuid4())
    file = {
        "path": "run.py",
        "sha256": hashlib.sha256(b"").hexdigest(),
        "data_base64": "",
    }
    with pytest.raises(ScriptNotProvisioned) as error:
        await executor.prepare(owner, run, {"path": "missing.py", "files": [file]})
    assert error.value.stage == "invalid_execution_before_creation"
    assert sent == []
    with pytest.raises(ValueError):
        await executor.prepare(owner, run, {"path": "run.py", "files": [file]})
    assert sent == ["POST"]


async def test_lost_upload_response_recovers_through_status_without_sending_again():
    from app.domain.workbench.script_contract_generated import (
        ScriptExecution,
        execution_frame,
    )

    owner, run = str(uuid4()), str(uuid4())
    calls = []
    payload = {
        "path": "main.py",
        "files": [
            {"path": name, "sha256": hashlib.sha256(b"").hexdigest(), "data_base64": ""}
            for name in ("SKILL.md", "main.py")
        ],
    }
    expected, _ = execution_frame(ScriptExecution.model_validate(payload))

    def handler(request):
        last = request.url.path.rsplit("/", 1)[1]
        calls.append((request.method, last))
        if last == "prepare":
            assert json.loads(request.content) == expected.model_dump()
        if last == "input":
            raise httpx.ReadTimeout("response lost after input")
        return httpx.Response(200, json={"state": "running"})

    executor = SkillExecutor(
        "http://test", "test-only", transport=httpx.MockTransport(handler)
    )
    await executor.prepare(owner, run, payload)
    from app.domain.workbench.capabilities import ScriptInputUnconfirmed

    with pytest.raises(ScriptInputUnconfirmed):
        await executor.start(owner, run, payload)
    await executor.status(owner, run)
    assert calls == [("POST", "prepare"), ("PUT", "input"), ("GET", run)]


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_input_connection_failure_is_definite_and_never_retried(failure):
    from app.domain.workbench.capabilities import ScriptInputNotSent

    seen = []

    def refused(request):
        seen.append(request.method)
        raise failure("test connect failure", request=request)

    executor = SkillExecutor(
        "http://test", "test-only", transport=httpx.MockTransport(refused)
    )
    body = {
        "path": "run.py",
        "files": [
            {"path": name, "sha256": hashlib.sha256(b"").hexdigest(), "data_base64": ""}
            for name in ("run.py", "SKILL.md")
        ],
    }
    with pytest.raises(ScriptInputNotSent):
        await executor.start(str(uuid4()), str(uuid4()), body)
    assert seen == ["PUT"]


@pytest.mark.parametrize(
    "reason",
    [
        "environment_unavailable_before_creation",
        "isolation_unavailable_before_creation",
        "slot_occupied_before_creation",
        "prepare_connection_not_established",
    ],
)
async def test_proven_preparation_failure_preserves_reason_for_zero_settlement(reason):
    from app.domain.workbench.capabilities import ScriptNotProvisioned

    run = str(uuid4())

    def fail(request):
        if reason == "prepare_connection_not_established":
            raise httpx.ConnectTimeout("connect timeout", request=request)
        return httpx.Response(409, json={"detail": {"code": reason, "run_id": run}})

    executor = SkillExecutor(
        "http://test", "test-only", transport=httpx.MockTransport(fail)
    )
    body = {
        "path": "run.py",
        "files": [
            {"path": name, "sha256": hashlib.sha256(b"").hexdigest(), "data_base64": ""}
            for name in ("run.py", "SKILL.md")
        ],
    }
    with pytest.raises(ScriptNotProvisioned) as exc:
        await executor.prepare(str(uuid4()), run, body)
    assert exc.value.stage == reason


async def test_other_calls_reservation_rejection_cannot_prove_no_usage():
    from app.domain.workbench.capabilities import ScriptNotProvisioned

    def unrelated(request):
        return httpx.Response(
            409,
            json={
                "detail": {
                    "code": "environment_unavailable_before_creation",
                    "run_id": str(uuid4()),
                }
            },
        )

    executor = SkillExecutor(
        "http://test", "test-only", transport=httpx.MockTransport(unrelated)
    )
    with pytest.raises(CapabilityError) as exc:
        await executor.prepare(
            str(uuid4()),
            str(uuid4()),
            {
                "path": "run.py",
                "files": [
                    {
                        "path": "run.py",
                        "sha256": hashlib.sha256(b"").hexdigest(),
                        "data_base64": "",
                    }
                ],
            },
        )
    assert not isinstance(exc.value, ScriptNotProvisioned)


@pytest.mark.parametrize("state", ["running", "absent", "failed"])
def test_unfinished_receipt_must_not_carry_output(state):
    from app.domain.workbench.script_contract_generated import ScriptStatus

    with pytest.raises(ValueError, match="finished execution"):
        ScriptStatus.model_validate(
            {
                "state": state,
                "result": {
                    "exit_code": 0,
                    "stdout": "unconfirmed",
                    "stderr": "",
                    "timed_out": False,
                    "received_inputs": [],
                    "capture": {"stdout": "complete", "stderr": "complete"},
                },
            }
        )


@pytest.mark.parametrize("method", ["prepare", "status", "usage", "request_stop"])
async def test_missing_executor_reply_is_not_no_usage_or_permission_to_retry(method):
    calls = []

    def broken(request):
        calls.append(request.method)
        raise httpx.ReadTimeout("fixture-private-reply", request=request)

    executor = SkillExecutor(
        "http://test", "test-only", transport=httpx.MockTransport(broken)
    )
    body = {
        "path": "run.py",
        "files": [
            {"path": name, "sha256": hashlib.sha256(b"").hexdigest(), "data_base64": ""}
            for name in ("run.py", "SKILL.md")
        ],
    }
    args = [str(uuid4()), str(uuid4())]
    with pytest.raises(ConnectionError) as error:
        if method == "prepare":
            await executor.prepare(*args, body)
        else:
            await getattr(executor, method)(*args)
    assert "fixture-private-reply" not in str(error.value)
    assert calls == ["POST" if method in ("prepare", "request_stop") else "GET"]
