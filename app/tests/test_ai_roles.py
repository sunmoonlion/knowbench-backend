import pytest

from app.application.workbench.collaboration_runtime import runtime
from app.application.workbench.default_agent import verify_instruction_duty
from app.domain.workbench.ai_roles import (
    INTERACTOR,
    REVIEWER,
    ROLES,
    RoleUnavailable,
    instruction_role,
    resolve_role,
    role_models,
)
from app.domain.workbench.capabilities import CapabilityError


def test_conversation_result_recipient_follows_authority_across_turns():
    from uuid import UUID

    from app.domain.workbench.review_routes import ModelConnection
    from app.domain.workbench.turn_budget import TurnBudget

    def recipient(*, basis="a", revision=2, account=1, model="model-a", limit="5"):
        choice = ModelConnection(
            credential_id=UUID(int=account), provider="kimi", model=model
        )
        return (
            runtime.admit_conversation("knowbench.default", ai_role=INTERACTOR)
            .bind_turn(
                choice,
                source="turn",
                revision=revision,
                basis=basis * 64,
                sandbox_revision="1",
                platform_budget=TurnBudget(scene="work", currency="CNY", limit=limit),
            )
            .result_recipient()
        )

    original = recipient()
    assert original == recipient(basis="b")
    assert original != recipient(revision=3)
    assert original != recipient(account=2)
    assert original != recipient(model="model-b")
    assert original != recipient(limit="6")


def test_registry_has_no_legacy_alias_or_unavailable_model():
    assert set(ROLES) == {
        "interactor",
        "planner",
        "executor",
        "reviewer",
        "synthesizer",
        "coordinator",
    }
    assert len(role_models()) == 6
    assert all(
        b["provider"] == "kimi" and b["model"] == "kimi-k3" for b in role_models()
    )
    for key in ("unknown", "script_author", "method_reviewer", "conversation"):
        with pytest.raises(RoleUnavailable):
            resolve_role(key, "1")
    with pytest.raises(RoleUnavailable):
        resolve_role("interactor", "0")
    with pytest.raises(RoleUnavailable):
        instruction_role("unknown")
    for phase in ("blind", "review", "comparison"):
        assert instruction_role(phase) == REVIEWER
    assert instruction_role(None).id == instruction_role("revision").id == "executor"


@pytest.mark.parametrize(
    ("purpose", "role"), [("mcp-wording", "executor"), ("service-answer", "interactor")]
)
def test_approved_turn_has_one_role_and_cannot_request_a_method_phase(purpose, role):
    assert instruction_role(None, purpose=purpose).id == role
    for phase in ("blind", "revision", "comparison", "review"):
        with pytest.raises(RoleUnavailable):
            instruction_role(phase, purpose=purpose)


def test_role_phase_and_version_are_checked_together():
    quote = {
        "provider": "kimi",
        "model": "kimi-k3",
        "credential_id": "b134b88a-8f24-4d0f-9b92-44741d3a6e78",
        "role_version": REVIEWER.version,
        "credential_revision": 1,
        "model_source": "task",
    }
    dispatch = (
        runtime.admit_conversation("knowbench.default", ai_role=INTERACTOR)
        .for_role(REVIEWER, human_role="not_required", phase="blind")
        .bind_instruction(quote)
        .record()
    )
    job = {"input": {"phase": "blind"}}
    with pytest.raises(CapabilityError):
        verify_instruction_duty(
            {
                "agent_dispatch": dispatch,
                "instruction_quote": {"provider": "kimi", "model": "kimi-k3"},
            },
            job,
        )
    verify_instruction_duty(
        {"agent_dispatch": dispatch, "instruction_quote": quote}, job
    )
    for change in (
        {"role_phase": "comparison"},
        {"credential_revision": 2},
        {"model_source": "personal"},
        {"ai_role": "executor"},
        {"role_version": "0"},
        {"ai_role": None},
        {"human_role": "session_owner"},
        {"planned_model": {"provider": "kimi", "model": "other"}},
    ):
        with pytest.raises(CapabilityError):
            verify_instruction_duty(
                {"agent_dispatch": {**dispatch, **change}, "instruction_quote": quote},
                job,
            )


def test_fixed_steps_declare_duty_before_dispatch():
    from app.domain.workbench.packs import find_pack

    for profile, version, expected in [
        ("SMOKE", "1", ["planner", "executor"]),
        ("FIND_EXPERT", "5", ["planner"]),
        ("FIND_EXPERT", "6", ["planner"]),
        ("FIND_EXPERT", "7", ["planner"]),
        ("INCUBATE", "1", ["executor"]),
        ("INCUBATE", "2", ["planner"]),
    ]:
        pack = find_pack(profile, version)
        assert pack is not None
        from pydantic import ValidationError

        from app.domain.workbench.packs import StepContract

        for field in ("human_role", "ai_role"):
            step = pack.workflow[0].model_dump()
            del step[field]
            with pytest.raises(ValidationError):
                StepContract.model_validate(step)
            for invalid in (None, "", "per_step", "admin"):
                with pytest.raises(ValidationError):
                    StepContract.model_validate({**step, field: invalid})
        assert [step.ai_role for step in pack.workflow] == expected
    with pytest.raises(RoleUnavailable):
        runtime.admit_conversation("knowbench.default", ai_role=REVIEWER)


def test_model_command_requires_complete_dispatch():
    target = "knowbench.default"
    dispatch = (
        runtime.admit_conversation(target, ai_role=INTERACTOR)
        .bind({"role_bindings": {}})
        .record()
    )
    for key in (
        "human_role",
        "ai_role",
        "role_version",
        "planned_model",
        "participant_id",
    ):
        damaged = {k: v for k, v in dispatch.items() if k != key}
        with pytest.raises(RoleUnavailable):
            runtime.prepare_command(target, "turn.start", {"agent_dispatch": damaged})


def test_reserved_agent_id_cannot_resume_as_default():
    from app.application.workbench.collaboration_runtime import AgentUnavailable

    target = "knowbench.default"
    prior = runtime.admit_conversation(target, ai_role=INTERACTOR).bind(
        {"role_bindings": {}}
    )
    personal = prior.model_copy(update={"agent_id": "not-open"})
    payload = {"agent_dispatch": personal.record()}
    with pytest.raises(AgentUnavailable):
        runtime.select(personal, target=target)
    with pytest.raises(AgentUnavailable):
        runtime.prepare_command(target, "turn.start", payload)
    with pytest.raises(AgentUnavailable):
        runtime.resume_turn(payload, target)
