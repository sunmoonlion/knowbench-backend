"""Compose the resource library, user selections and Runtime services for this unit of work."""

from __future__ import annotations

from collections.abc import (
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from typing import TYPE_CHECKING

from app.application.ports.capability_services import (
    MethodMarket,
    ScriptExecutor,
    SkillSource,
)
from app.application.ports.mcp import McpPort
from app.application.ports.oauth import AccountTransport
from app.application.ports.workbench import Cipher, WorkbenchStore
from app.application.workbench.browser_lookup import CloudBrowser
from app.application.workbench.data_function import DataFunction
from app.application.workbench.reviewer_choices import ReviewerChoices
from app.application.workbench.scoped_data_functions import KnowbaseDataClient
from app.application.workbench.tokens import TokenIssuer
from app.domain.workbench.connection_oauth import OAuthProvider
from app.domain.workbench.environment_checks import EnvironmentAccess
from app.domain.workbench.platform_skills import PublishedSkill
from app.domain.workbench.resource_context import ResourceWindow
from app.domain.workbench.resource_delegation import ResourceDelegation
from app.domain.workbench.script_pricing import ScriptTariff
from app.domain.workbench.source_licenses import BusinessCoverageReview, SourceLicense
from app.domain.workbench.tool_operations import (
    McpOperation,
    OperationCatalog,
)

if TYPE_CHECKING:
    from app.application.workbench.agent_service import LocalActions
    from app.application.workbench.formal_methods import FormalMethods
    from app.application.workbench.instruction_requests import InstructionRequests


class Capabilities:
    def __init__(
        self,
        repo: WorkbenchStore,
        remote: McpPort,
        cipher: Cipher | None = None,
        *,
        formal_market: MethodMarket | None = None,
        oauth_providers: Sequence[OAuthProvider] = (),
        oauth_transport: AccountTransport | None = None,
        web_origin: str = "",
        runtime_url: str = "",
        skill_source: SkillSource | None = None,
        platform_skills: Mapping[str, PublishedSkill] | None = None,
        script_executor: ScriptExecutor | None = None,
        program_access: tuple[EnvironmentAccess, ...] = (),
        browser_executor: CloudBrowser | None = None,
        link_service: LocalActions | None = None,
        script_material_source: tuple[KnowbaseDataClient, TokenIssuer] | None = None,
        instruction_service: Callable[
            [FormalMethods, str], Awaitable[InstructionRequests]
        ]
        | None = None,
        operations: tuple[McpOperation, ...] | OperationCatalog = (),
        script_tariff: ScriptTariff | None = None,
        source_licenses: tuple[SourceLicense, ...] = (),
        business_reviews: tuple[BusinessCoverageReview, ...] = (),
        resource_delegations: tuple[ResourceDelegation, ...] = (),
        data_function: DataFunction | None = None,
        task_outputs_url: str = "",
        review_policy: ReviewerChoices | None = None,
        resource_windows: tuple[ResourceWindow, ...] = (),
    ) -> None:
        from app.application.workbench.action_delivery import ActionDelivery
        from app.application.workbench.action_requests import ActionRequests
        from app.application.workbench.action_scope import ActionScope
        from app.application.workbench.connection_oauth import ConnectionOAuth
        from app.application.workbench.conversation_choices import ConversationChoices
        from app.application.workbench.formal_host_calls import FormalHostCalls
        from app.application.workbench.formal_methods import FormalMethods
        from app.application.workbench.gateway_access import GatewayAccess
        from app.application.workbench.resource_library import ResourceLibrary
        from app.application.workbench.turn_preparation import TurnPreparation
        from app.domain.workbench.planning_capabilities import host_capabilities
        from app.domain.workbench.resource_delegation import ResourceDelegationCatalog

        self.repo, self.remote, self.cipher, self.runtime_url = (
            repo,
            remote,
            cipher,
            runtime_url,
        )
        self.oauth = ConnectionOAuth(
            self, oauth_providers, oauth_transport, remote, cipher, web_origin
        )
        self.resource_windows = resource_windows
        self.formal_market = formal_market
        self.task_outputs_url = task_outputs_url
        if task_outputs_url in self.oauth.urls:
            raise ValueError("An OAuth provider cannot claim an internal service URL")
        self.data_function = data_function
        self.skill_source = skill_source
        self.platform_skills = platform_skills or {}
        self.instruction_service = instruction_service
        self.script_executor = script_executor
        self.program_access = program_access
        self.browser_executor = browser_executor
        self.link_service = link_service
        self.script_material_source = script_material_source
        self.operations = OperationCatalog.for_service(operations, script_tariff)
        self.resource_delegations = ResourceDelegationCatalog(resource_delegations)
        self.formal_sources = FormalMethods(
            repo,
            market=formal_market,
            planning_runtime=lambda: host_capabilities(
                self.instruction_service is not None,
                self.script_executor is not None,
                self.data_function is not None,
            ),
            operations=operations,
            script_tariff=script_tariff,
            source_licenses=source_licenses,
            business_reviews=business_reviews,
            review_policy=review_policy,
        )

        self.library = ResourceLibrary(self)
        self.scope = ActionScope(repo)
        self.choices = ConversationChoices(self)
        self.turns = TurnPreparation(self)
        self.gateway = GatewayAccess(self)
        self.actions = ActionRequests(self)
        self.delivery = ActionDelivery(self)
        self.host_calls = FormalHostCalls(self)
