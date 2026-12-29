"""The composition root must not become another public execution API."""

from app.application.workbench.action_delivery import ActionDelivery
from app.application.workbench.action_requests import ActionRequests
from app.application.workbench.action_scope import ActionScope
from app.application.workbench.capabilities import Capabilities
from app.application.workbench.conversation_choices import ConversationChoices
from app.application.workbench.gateway_access import GatewayAccess
from app.application.workbench.resource_library import ResourceLibrary
from app.application.workbench.turn_preparation import TurnPreparation


def test_composition_has_no_business_or_compatibility_entry_points():
    assert {name for name in vars(Capabilities) if not name.startswith("__")} == set()
    handlers = {
        ResourceLibrary: {"create_connection", "installation", "discover"},
        ConversationChoices: {"selection", "save_selection"},
        TurnPreparation: {"prepare"},
        GatewayAccess: {"verify_invocation", "runtime_tools"},
        ActionScope: {"lock_call", "lock_turn"},
        ActionRequests: {"request_call", "decide"},
        ActionDelivery: {"dispatch_approved", "send", "finish_dispatch"},
    }
    for owner, operations in handlers.items():
        for operation in operations:
            assert [cls for cls in handlers if hasattr(cls, operation)] == [owner]
