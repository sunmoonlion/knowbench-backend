"""测试共用的夹具。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml
from sample_packs import SAMPLE_PACKS

from app.domain.workbench import packs


@pytest.fixture
def registration_organizations(monkeypatch):
    """Match the two distinct browser organizations used by the application."""
    from core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "web_casdoor_organizations", "sunmoonai")
    monkeypatch.setattr(settings, "casdoor_organization", "sunmoon-staff")
    return settings


@pytest.fixture
def celery_probe_config(tmp_path, monkeypatch):
    """Use the deployed Celery queue policy in opt-in real broker probes."""
    if not os.environ.get("CELERY_PROBE_TEST_BROKER_URL"):
        return
    platform = (
        Path(__file__).resolve().parents[4] / "sunmoonun/gitops/components/app-platform"
    )
    runtime = platform / "common/backend/runtime"
    config = platform / "knowbench-app/knowbench-backend/config.yaml"
    deployment = yaml.safe_load(config.read_text())["knowbench_backend_deployment"]
    inputs = yaml.safe_load((runtime / "chart-inputs.yaml").read_text())
    # Render the shared chart offline with only the queue settings from KnowBench.
    values: dict[str, str | bool] = {
        "applicationName": "knowbench",
        "appNamespace": "test",
    }
    for queue in ("control", "event"):
        field = f"celery_{queue}_queue_exclusive"
        key = f"celery{queue.title()}QueueExclusive"
        assert inputs[key] == "{{ cfg." + field + " | bool }}"
        assert isinstance(deployment[field], bool)
        values[key] = deployment[field]
    rendered = subprocess.run(
        ["helm", "template", "probe", str(runtime / "chart"), "--values", "-"],
        input=yaml.safe_dump(values),
        capture_output=True,
        check=True,
        text=True,
    )
    configs = [
        doc["data"]["celeryconfig.py"]
        for doc in yaml.safe_load_all(rendered.stdout)
        if isinstance(doc, dict)
        and doc.get("kind") == "ConfigMap"
        and "celeryconfig.py" in doc.get("data", {})
    ]
    assert len(configs) == 1, "expected one deployed Celery configuration"
    module = "broker_test_celeryconfig"
    (tmp_path / f"{module}.py").write_text(configs[0])
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("CELERY_CONFIG_MODULE", module)
    monkeypatch.setenv(
        "PYTHONPATH", str(tmp_path) + os.pathsep + os.environ.get("PYTHONPATH", "")
    )


@pytest.fixture(autouse=True)
def sample_packs(monkeypatch: pytest.MonkeyPatch) -> None:
    """测委托机制的样例专家（tests/sample_packs.py，产品里 10-28 已撤）放进内置专家表：
    和撤之前一样是内部的（用户看不到、请不了）。"""
    for pack in SAMPLE_PACKS:
        monkeypatch.setitem(packs.BUILTIN_PACKS, pack.profile_id, pack)


@pytest.fixture
def builtin_packs_on_offer(sample_packs: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """测委托机制的测试借用样例专家：这里把它们临时放成可请的状态；撤下本身由
    test_builtin_experts_are_withdrawn_from_users 钉住。"""
    for pack in SAMPLE_PACKS:
        monkeypatch.setitem(
            packs.BUILTIN_PACKS,
            pack.profile_id,
            pack.model_copy(update={"internal": False}),
        )
