"""Release history cannot enable a live executor."""

from app.domain.workbench.engine_observation import Handshake
from app.domain.workbench.engine_release import CODEX_VERSION, PROBE_PROFILES
from app.domain.workbench.formal_model import (
    PROBE_CONFIG,
    PROBE_ISOLATION,
    verified_probe_profile,
)


def test_frozen_evidence_distinguishes_exact_configuration_and_current_admission():
    profile = {
        "version": PROBE_ISOLATION,
        "codex_version": CODEX_VERSION,
        "applied_config": PROBE_CONFIG,
    }
    assert verified_probe_profile(profile)
    assert not verified_probe_profile(
        {**profile, "applied_config": {**PROBE_CONFIG, "features.view_image": 0}}
    )
    assert not verified_probe_profile({**profile, "codex_version": None})
    assert not verified_probe_profile({**profile, "codex_version": []})
    assert not verified_probe_profile({**profile, "applied_config": None})
    assert Handshake.read({"userAgent": f"runtime/{CODEX_VERSION} (Linux)"}).accepted
    for version in PROBE_PROFILES.keys() - {CODEX_VERSION}:
        assert not Handshake.read({"userAgent": f"runtime/{version} (Linux)"}).accepted
        assert not verified_probe_profile({**profile, "codex_version": version})


def test_recovery_has_no_execution_profile_and_workers_cannot_attach_devices():
    import pytest

    from app.infrastructure.workbench.engine_access import require_request as check

    for worker, read, other in [
        (False, "thread/read", "thread/turns/list"),
        (True, "thread/turns/list", "thread/read"),
    ]:
        check(read, {"threadId": "original"}, worker=worker, history=True)
        for method in [
            other,
            "turn/start",
            "thread/start",
            "environment/info",
            "turn/interrupt",
        ]:
            with pytest.raises(ValueError):
                check(method, {}, worker=worker, history=True)
        with pytest.raises(ValueError):
            check(
                "initialize",
                {"capabilities": {"experimentalApi": True}},
                worker=worker,
                history=True,
            )
        for method in ["command/exec", "mcpServer/tool/call", "environment/add"]:
            with pytest.raises(ValueError):
                check(method, {}, worker=worker, history=False)
        with pytest.raises(ValueError):
            check(
                "thread/start",
                {"allowProviderModelFallback": True},
                worker=worker,
                history=False,
            )
        with pytest.raises(ValueError):
            check("turn/start", {"permissions": "unsafe"}, worker=worker, history=False)
    with pytest.raises(ValueError):
        check(
            "turn/start",
            {"environments": [{"environmentId": "user-pc"}]},
            worker=True,
            history=False,
        )
