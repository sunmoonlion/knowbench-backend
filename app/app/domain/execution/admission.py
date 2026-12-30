"""Execution admission. Host reads the decision independently of the wire bytes."""

from typing import Literal, Self

from pydantic import Field, model_validator

from app.domain.method_contract.model import (
    Closed,
    Definition,
    Digest,
    Fee,
    Key,
    Version,
    distinct,
)
from app.domain.method_contract.review import Path, review
from app.domain.method_contract.wire import decode

from .records import Commission
from .rights import StepTerms, ThisPlan


class Refused(ValueError):
    """Domain refusal with no state change."""


class Registered(Closed, frozen=True):
    digest: Digest


class Step(Closed, frozen=True):
    site: Key
    method: Version
    registration: Key


class Plan(Closed, frozen=True):
    """One adopted graph, not a registration. Does not contain the Agent session."""

    schema_version: Literal["sunmoon.instant.1"]
    commission: Key
    owner: Key
    beneficiary: Key
    revision: Key
    order: Digest
    proposal: Digest
    adoption: Key
    definition: Definition
    routes: tuple[Step, ...] = Field(min_length=1, max_length=100)
    facts: tuple[tuple[Key, Digest], ...] = Field(max_length=64)
    facts_until: int | None = Field(ge=0)

    @model_validator(mode="after")
    def whole(self) -> Self:
        d = self.definition
        root = next((m for m in d.methods if m.version == d.root), None)
        distinct(tuple(r.site for r in self.routes))
        distinct(tuple(k for k, _ in self.facts))
        if (
            not root
            or bool(self.facts) != (self.facts_until is not None)
            or root.tool
            or {r.site: r.method for r in self.routes}
            != {c.key: c.method for c in root.calls}
            or not {k for k, _ in self.facts} <= {p.key for p in root.inputs}
        ):
            raise ValueError("invalid_plan_root")
        return self


class Preparation(Closed, frozen=True):
    revision: Key
    plan: Digest
    terms: tuple[StepTerms, ...] = Field(min_length=1, max_length=100)
    limit: Fee
    inputs: tuple[tuple[Key, Digest], ...] = Field(max_length=64)

    def check(self, plan: Plan) -> None:
        distinct(tuple(t.site for t in self.terms))
        distinct(
            tuple(
                t.entitlement.agreement for t in self.terms if t.entitlement.agreement
            )
        )
        distinct(tuple(k for k, _ in self.inputs))
        root = next(
            m for m in plan.definition.methods if m.version == plan.definition.root
        )
        if self.plan != plan.fingerprint() or self.limit > root.limits.cost:
            raise Refused("stale_preparation")
        if {(t.site, t.method, t.entitlement.registration) for t in self.terms} != {
            (r.site, r.method, r.registration) for r in plan.routes
        }:
            raise Refused("changed_step_terms")
        if {k for k, _ in self.inputs} != {p.key for p in root.inputs} or not set(
            plan.facts
        ) <= set(self.inputs):
            raise Refused("changed_prepared_inputs")

        fees = {t.site: t.fee for t in self.terms}

        def check_cost(path: Path) -> None:
            # Each direct use is priced once. Mutually exclusive paths do not add.
            if path.demand.size.cost + sum(fees[k] for k in path.active) > self.limit:
                raise Refused("plan_budget")

        review(plan.definition, audit=check_cost)


class Confirmed(Closed, frozen=True):
    """From the committed confirmation record, never inferred from a client plan."""

    preparation: Preparation
    seen: Digest
    owner: Key
    receipt: Key

    def commission(self, plan: Plan) -> Commission:
        self.preparation.check(plan)
        if self.owner != plan.owner or self.seen != self.preparation.fingerprint():
            raise Refused("wrong_plan_confirmation")
        root = next(
            m for m in plan.definition.methods if m.version == plan.definition.root
        )
        return Commission(
            identity=plan.commission,
            owner=self.owner,
            beneficiary=plan.beneficiary,
            purpose=root.purpose,
            version=root.version,
            definition=self.preparation.plan,
            currency=root.limits.currency,
            limit=self.preparation.limit,
            terms=self.preparation.terms,
            entitlement=ThisPlan(
                kind="instant",
                adoption=self.preparation.plan,
                preparation=self.seen,
                confirmation=self.receipt,
                facts_until=plan.facts_until,
            ),
        )


def admit(
    wire: bytes, authority: Registered | Confirmed
) -> tuple[Definition, Digest, Commission | None]:
    if isinstance(authority, Registered):
        definition = decode(Definition, wire)
        if authority.digest != definition.fingerprint():
            raise Refused("registration_mismatch")
        return definition, authority.digest, None
    plan = decode(Plan, wire)
    commission = authority.commission(plan)
    return plan.definition, commission.definition, commission
