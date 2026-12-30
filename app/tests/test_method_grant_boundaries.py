"""A method pin must not turn a different use into a qualified dispatch."""

from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.application.workbench.dispatch_authority import grants
from app.application.workbench.formal_dispatch_authority import check_formal_dispatch
from app.application.workbench.ordinary_expert_execution import check_execution
from app.domain.workbench.capabilities import CapabilityError
from app.domain.workbench.formal_method_generated import MethodRef
from app.domain.workbench.incubation_tools import IncubationGrant


def _pin() -> MethodRef:
    return MethodRef(method_id=uuid4(), version=1, digest="sha256:" + "a" * 64)


async def test_only_the_exact_conversation_pin_can_pass_the_first_gate():
    reference = _pin()
    intent = {
        "execution_kind": "formal_method_model",
        "formal_method": {"reference": reference.model_dump(mode="json")},
    }

    service = Mock()
    service.choices.require_formal_use = AsyncMock()
    approved = await grants(service, "owner", intent)
    service.choices.require_formal_use.assert_awaited_once_with(
        "owner", intent["formal_method"]["reference"]
    )
    assert approved == reference
    for wrong in (frozenset([reference]), {}, _pin(), None):
        with pytest.raises(CapabilityError, match="qualification"):
            await check_formal_dispatch(service, "owner", {}, intent, grants=wrong)
    with pytest.raises(CapabilityError, match="Conversation permission"):
        await check_formal_dispatch(
            service, "owner", {}, {"execution_kind": "formal_mcp"}, grants=approved
        )
    with pytest.raises(CapabilityError, match="qualification"):
        await check_formal_dispatch(
            service,
            "owner",
            {},
            dict(intent, formal_host={"task_id": "other"}),
            grants=approved,
        )
    service.host_calls.context.assert_not_called()


async def test_composition_grant_cannot_authorize_commission_with_same_method():
    reference = _pin()
    access = IncubationGrant(
        reference=reference,
        listing_id=uuid4(),
        owner_subject="author",
        scope="acquired",
    )
    methods = Mock()
    with pytest.raises(CapabilityError, match="Composition permission"):
        await check_execution(
            methods,
            "owner",
            {},
            Mock(reference=reference),
            {("owner", reference): access},
        )
    methods.repo.get_task.assert_not_called()


async def test_unidentified_owner_cannot_confirm_a_trial_through_an_old_license():
    from app.application.workbench.platform_programs import trial_authority

    methods = Mock()
    methods.repo.subject_of_actor = AsyncMock(return_value=None)
    assert (
        await trial_authority(methods, "user", {"source_id": str(uuid4())}, "available")
        == "unknown"
    )
    methods.source_licenses.issued_to.assert_not_called()
