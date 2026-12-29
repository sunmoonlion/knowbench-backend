"""Task allocations constrain the same commission. None is not a zero amount."""

from dataclasses import dataclass
from decimal import Decimal

from app.domain.workbench.errors import BudgetExhausted
from app.domain.workbench.models import Budget


@dataclass(frozen=True)
class CommissionBudget:
    root: str
    currency: str
    decision: str
    ceiling: Decimal | None
    used: Decimal
    held: Decimal
    pending: int
    members: int
    coverage_verified: bool
    local_pending: bool

    @property
    def blocked(self) -> bool:
        return (
            not self.coverage_verified
            or self.decision in ("unverified", "historical")
            or self.currency != "CNY"
        )

    def available(self, local: Budget) -> Decimal:
        available = local.available
        if self.ceiling is not None:
            available = min(available, self.ceiling - self.used - self.held)
        if self.currency != local.currency or self.blocked:
            return Decimal("-Infinity")
        return available

    def authorize(self, local: Budget, amount: Decimal, *, billable: bool = False):
        available = self.available(local)
        if (
            amount.is_finite()
            and amount == 0
            and not billable
            and self.currency == local.currency == "CNY"
            and self.decision not in ("unverified", "historical")
        ):
            return
        if not amount.is_finite() or amount < 0 or amount > available:
            raise BudgetExhausted(
                "Insufficient verified commission or task budget",
                work_id=self.root,
                available=str(available) if available.is_finite() else None,
                required=str(amount),
            )

    def offer(self, proposed: str | None, required: str | None):
        limit = Decimal(proposed) if proposed is not None else None
        remaining = None if limit is None else limit - self.used - self.held
        blocked = self.blocked
        if blocked:
            remaining = None
        exceeds = remaining is not None and (
            remaining < 0 or (required is not None and Decimal(required) > remaining)
        )
        return dict(
            id=self.root,
            currency=self.currency,
            decision=self.decision,
            current=None if self.ceiling is None else str(self.ceiling),
            used=str(self.used),
            held=str(self.held),
            pending=self.pending,
            members=self.members,
            proposed=proposed,
            available=None if remaining is None else str(max(Decimal("0"), remaining)),
            required=required,
            increase=self.ceiling is not None
            and (limit is None or limit > self.ceiling),
            blocked=blocked,
            exceeds=exceeds,
        )
