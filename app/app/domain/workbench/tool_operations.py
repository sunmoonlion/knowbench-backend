"""Operator-owned MCP operation mappings; discovery and model input cannot grant rights."""

from __future__ import annotations

import base64
import hashlib
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.workbench.browser_operations import BrowserBinding
from app.domain.workbench.capabilities import (
    CapabilityError,
    digest,
    require_open_protocol,
)
from app.domain.workbench.link_operations import LinkBinding
from app.domain.workbench.tool_registry import ToolRegistration

Name = Annotated[str, Field(strict=True, min_length=1, max_length=128)]
ResourceValue = Annotated[str, Field(strict=True, min_length=1, max_length=2048)]


class ResourceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    resource_kind: Literal["connector"] = "connector"
    resource_role: Name
    # Object keys only: no expressions, wildcards, implicit defaults or array traversal.
    argument_path: tuple[Name, ...] = Field(min_length=1, max_length=8)
    cardinality: Literal["one", "many"] = "one"
    # None means no *operator* ceiling, never a user's authorization grant.
    allowed_values: tuple[ResourceValue, ...] | None = Field(
        default=None, min_length=1, max_length=1000
    )

    @model_validator(mode="after")
    def unique_values(self):
        if self.allowed_values is not None and len(set(self.allowed_values)) != len(
            self.allowed_values
        ):
            raise ValueError("Duplicate resource value")
        return self

    def resolve(self, arguments: dict[str, Any]) -> dict[str, Any]:
        value: Any = arguments
        for key in self.argument_path:
            if not isinstance(value, dict) or key not in value:
                raise CapabilityError("Required operation resource is missing")
            value = value[key]
        values = [value] if self.cardinality == "one" else value
        if (
            not isinstance(values, list)
            or not 1 <= len(values) <= 1000
            or any(not isinstance(v, str) or not v or len(v) > 2048 for v in values)
        ):
            raise CapabilityError("Operation resource has an unsupported value")
        resolved = sorted(set(values))
        if self.allowed_values is not None and not set(resolved).issubset(
            self.allowed_values
        ):
            raise CapabilityError("Operation resource is outside the platform scope")
        return {
            "resource_kind": self.resource_kind,
            "resource_role": self.resource_role,
            "values": resolved,
        }


class FormalExecutionCost(BaseModel):
    """Operator-reviewed absence of incremental provider fees for this adapter.

    Formal execution has no external billing ledger yet; an absent record closes
    that entry. Discovery, authors and remote annotations cannot supply it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    incremental_cost: Literal["0"]
    currency: Literal["CNY"]
    evidence_reference: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,511}$")
    evidence_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")


def reviewed_zero_cost(terms: object) -> bool:
    """Only a complete, operator-reviewed fee record can support this claim."""
    if not isinstance(terms, dict):
        return False
    try:
        return FormalExecutionCost.model_validate(terms).incremental_cost == "0"
    except ValueError:
        return False


class McpOperation(BaseModel):
    """A reviewed adapter definition, bounded by technical evidence and exact deployment identity.

    Exact resource sets are the first supported constraint. Provider-specific
    semantics (aliases, folder hierarchies, queries) need a reviewed adapter;
    this resolver must not guess them from names or remote annotations.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    service_url: str = Field(min_length=8, max_length=1000)
    tool_name: Name
    descriptor_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    capability_ref: Name
    version: Name
    operation: Name
    effect: Literal["read", "write", "send"]
    resources: tuple[ResourceBinding, ...] = Field(max_length=30)
    formal_execution_cost: FormalExecutionCost | None = None
    browser: BrowserBinding | None = Field(
        default=None, exclude_if=lambda val: val is None
    )
    local: LinkBinding | None = Field(default=None, exclude_if=lambda val: val is None)

    @property
    def agent_approved(self) -> bool:
        return True

    @property
    def direct_approved(self) -> bool:
        return self.formal_execution_cost is not None

    @property
    def current(self) -> bool:
        return True

    @property
    def lookup(self):
        return self.browser or self.local

    @property
    def location(self):
        return (
            self.local.location
            if self.local
            else "cloud_browser"
            if self.browser
            else None
        )

    def resource_terms(self):
        """Only reviewed argument roles, never account values or operator limits."""
        return {
            "resource_fields": [
                {"role": r.resource_role, "path": list(r.argument_path)}
                for r in self.resources
            ],
            "attachment_field": self.inline_attachments_field,
            **self.lookup_terms(),
        }

    def lookup_terms(self):
        if self.browser:
            return {"browser": self.browser.preview()}
        if self.local:
            return {"local": self.local.preview()}
        return {}

    # Opt-in profiles for reviewed adapters. Scoped reads return records tagged with their requested IDs.
    read_result_id_field: Name | None = None
    read_result_items_field: Name | None = None
    read_result_fields: tuple[Name, ...] = Field(default=(), max_length=64)
    inline_attachments_field: Name | None = None

    def require_location(self, detail):
        paired = detail.get("paired")
        if (paired or self.local) and (
            not self.local or not paired or paired.get("location") != self.location
        ):
            raise CapabilityError("A matching paired device is required")

    def formal_fields(self):
        lookup = self.formal_lookup()
        return {"local" if self.local else "browser": lookup} if lookup else {}

    def formal_lookup(self):
        from app.domain.workbench.formal_method_generated import (
            AppLookup,
            BrowserLookup,
            PageLookup,
        )
        from app.domain.workbench.link_operations import LocalPage

        binding = self.lookup
        if not binding:
            return None
        form = binding.form
        common = dict(
            action="read_once",
            input_label=form.textbox,
            submit_label=form.button,
            result_heading=form.heading,
            result_label=form.label,
            sends=binding.argument_field,
            returns=binding.result_field,
            format=form.format,
        )
        if self.local:
            # The method pins the target application, controls and permissions.
            # Only the reviewed driver build belongs exclusively to dispatch.
            terms = self._policy_document()
            del terms["local"]["driver_version"], terms["local"]["driver_digest"]
            common.update(policy_digest=digest(terms), echo_label=self.local.form.echo)
            target = self.local.target
            if isinstance(target, LocalPage):
                return PageLookup.model_validate(
                    dict(common, location="local_browser", site=target.site)
                )
            return AppLookup.model_validate(
                dict(
                    common,
                    location="local_desktop",
                    image=target.image,
                    version=target.version,
                )
            )
        if not self.browser:
            raise CapabilityError("Missing lookup binding")
        return BrowserLookup.model_validate(
            dict(
                common,
                location="cloud_browser",
                result_path=self.browser.form.result_path,
                parameter=self.browser.form.parameter,
            )
        )

    @model_validator(mode="after")
    def valid_definition(self):
        parts = urlsplit(self.service_url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Operation requires an HTTPS endpoint without credentials")
        if self.browser and (self.local or self.service_url != self.browser.form.entry):
            raise ValueError("An operation must have exactly one execution location")
        lookup = self.lookup
        if lookup and (
            self.effect != "read"
            or not self.formal_execution_cost
            or self.read_result_id_field
            or self.inline_attachments_field
            or len(self.resources) != 1
            or self.resources[0].cardinality != "one"
            or self.resources[0].argument_path != (lookup.argument_field,)
            or digest(lookup.descriptor(self.tool_name)) != self.descriptor_digest
        ):
            raise ValueError("Browser forms require one exact, reviewed zero-cost read")
        if self.read_result_id_field and (
            self.effect != "read"
            or len(self.resources) != 1
            or (self.resources[0].cardinality == "many")
            != bool(self.read_result_items_field)
        ):
            raise ValueError(
                "Reusable reads require one exact resource and a tagged result"
            )
        if self.read_result_items_field and not self.read_result_id_field:
            raise ValueError(
                "A result collection requires a reviewed resource identity"
            )
        if self.read_result_fields and (
            not self.read_result_id_field
            or len(set(self.read_result_fields)) != len(self.read_result_fields)
        ):
            raise ValueError(
                "Reviewed output fields require a scoped read and unique names"
            )
        if self.inline_attachments_field and self.effect not in ("write", "send"):
            raise ValueError(
                "Outbound attachments require a reviewed write or send operation"
            )
        roles = [r.resource_role for r in self.resources]
        paths = [r.argument_path for r in self.resources]
        if len(set(roles)) != len(roles) or len(set(paths)) != len(paths):
            raise ValueError("Duplicate operation resource role or argument path")
        return self

    def _policy_document(self) -> dict[str, Any]:
        document = self.model_dump(mode="json")
        for field in (
            "formal_execution_cost",
            "read_result_id_field",
            "read_result_items_field",
            "inline_attachments_field",
        ):
            if document[field] is None:
                document.pop(field)
        if not self.read_result_fields:
            document.pop("read_result_fields")
        return document

    @property
    def policy_digest(self) -> str:
        """Bind service review, permissions and calls to the entire deployment."""
        return digest(self._policy_document())

    def resolve(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.lookup:
            self.lookup.key(arguments)
        attachments = []
        if self.inline_attachments_field:
            files = arguments.get(self.inline_attachments_field, [])
            if not isinstance(files, list) or len(files) > 100:
                raise CapabilityError("Invalid outbound attachment list")
            for item in files:
                if (
                    not isinstance(item, dict)
                    or set(item) != {"name", "content_base64"}
                    or not isinstance(item["name"], str)
                    or not 1 <= len(item["name"]) <= 255
                    or not isinstance(item["content_base64"], str)
                    or len(item["content_base64"]) > 64000
                ):
                    raise CapabilityError(
                        "Attachments require a file name and frozen inline bytes"
                    )
                try:
                    content = base64.b64decode(item["content_base64"], validate=True)
                except ValueError:
                    raise CapabilityError("Invalid attachment bytes") from None
                attachments.append(
                    {
                        "name": item["name"],
                        "size": len(content),
                        "sha256": hashlib.sha256(content).hexdigest(),
                    }
                )
        return {
            **self.lookup_terms(),
            **({"attachments": attachments} if self.inline_attachments_field else {}),
            **(
                {
                    "read_result_id_field": self.read_result_id_field,
                    "read_result_fields": list(self.read_result_fields),
                    "read_result_items_field": self.read_result_items_field,
                    "read_resource_path": list(self.resources[0].argument_path),
                }
                if self.read_result_id_field
                else {}
            ),
            **(
                {
                    "formal_execution_cost": self.formal_execution_cost.model_dump(
                        mode="json"
                    )
                }
                if self.formal_execution_cost
                else {}
            ),
            "policy_digest": self.policy_digest,
            "capability_ref": self.capability_ref,
            "version": self.version,
            "operation": self.operation,
            "effect": self.effect,
            "resources": [r.resolve(arguments) for r in self.resources],
            # Even a read can send sensitive query arguments to the provider.
            "data_transfer": {
                "destination": self.service_url,
                "arguments_digest": digest(arguments),
            },
        }


class OperationCatalog:
    def __init__(
        self, operations: tuple[McpOperation, ...] = (), *, script_tariff=None
    ):
        self.script_tariff = script_tariff
        self._operations = {}
        for operation in operations:
            key = (operation.service_url, operation.tool_name)
            if key in self._operations:
                raise ValueError("Duplicate MCP operation binding")
            self._operations[key] = operation

    @classmethod
    def for_service(cls, catalog, tariff):
        if not isinstance(catalog, cls):
            return cls(tuple(catalog), script_tariff=tariff)
        # Request-local views share only the repository's current operation map.
        service = cls(script_tariff=tariff)
        service._operations = catalog._operations
        return service

    def replace(self, operations):
        current = OperationCatalog(operations)
        self._operations.clear()
        self._operations.update(current._operations)

    def listing_operations(self, services: set[str]):
        """Reviewed display candidates. Recheck the definition and mode at use."""
        for (url, name), op in self._operations.items():
            if url in services and op.current:
                require_open_protocol("mcp", name)
                yield op

    def lookup_operations(self, url):
        return tuple(
            p
            for (address, _), p in self._operations.items()
            if address == url and p.lookup and p.current
        )

    def formal_policy(self, registration, *, caller: Literal["model", "host"] = "host"):
        if registration.source in ("skill_script", "registered_script"):
            from app.domain.workbench.script_pricing import ScriptOperation

            if self.script_tariff is None:
                raise CapabilityError(
                    "No reviewed container tariff for this execution environment"
                )
            return ScriptOperation(self.script_tariff, registration)
        policy = (
            self.require(registration)
            if caller == "model"
            else self.reviewed(registration)
        )
        if policy.formal_execution_cost is None:
            raise CapabilityError(
                "The zero incremental cost policy must confirm that the provider charges no incremental fees"
            )
        if caller != "model" and not policy.direct_approved:
            raise CapabilityError("Direct calls are not approved for this operation")
        return policy

    def require(self, tool: ToolRegistration) -> McpOperation:
        policy = self.reviewed(tool)
        if not policy.agent_approved:
            raise CapabilityError("Agent calls are not approved for this operation")
        return policy

    def reviewed(self, tool: ToolRegistration) -> McpOperation:
        require_open_protocol(tool.source, tool.name)
        if tool.source not in ("mcp", "service_function"):
            raise CapabilityError(
                "Tool has no matching reviewed operation; contact the administrator"
            )
        from app.domain.workbench.data_function import DATA_QUERIES, destination

        if (tool.service in {destination(name) for name in DATA_QUERIES}) != (
            tool.source == "service_function"
        ):
            raise CapabilityError(
                "Registered service functions have a dedicated dispatch path"
            )
        policy = self.require_source(tool.service, tool.name, tool.descriptor_digest)
        return policy

    def require_source(
        self, service_url: str, tool_name: str, descriptor_digest: str
    ) -> McpOperation:
        """Resolve an exact reviewed MCP descriptor without fabricating discovery."""
        require_open_protocol("", tool_name)
        return self._reviewed(service_url, tool_name, descriptor_digest)

    def history_policy(
        self, service_url: str, name: str, descriptor_digest: str
    ) -> McpOperation:
        effect = {
            "a2a_get_task": "read",
            "a2a_reconcile_task": "read",
            "a2a_cancel_task": "write",
        }.get(name)
        policy = self._reviewed(service_url, name, descriptor_digest)
        if not effect or policy.effect != effect:
            raise CapabilityError("External receipt action is unavailable")
        return policy

    def _reviewed(
        self, service_url: str, tool_name: str, descriptor_digest: str
    ) -> McpOperation:
        policy = self._operations.get((service_url, tool_name))
        if (
            policy is None
            or not policy.current
            or policy.descriptor_digest != descriptor_digest
        ):
            raise CapabilityError(
                "Tool has no matching reviewed operation; contact the administrator"
            )
        return policy
