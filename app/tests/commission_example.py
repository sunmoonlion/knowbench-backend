"""Offline trusted-host fixture. No task runner, registry, model or network."""

from app.domain.execution.admission import Registered
from app.domain.execution.engine import Engine
from app.domain.execution.records import (
    Access,
    Candidate,
    Commission,
    Input,
    Invocation,
    Journal,
    Receipt,
    Verdict,
)
from app.domain.execution.rights import CurrentUse, Entitlement, MethodUse
from app.domain.method_contract.model import (
    Check,
    Definition,
    Limits,
    Meaning,
    Method,
    Port,
    Right,
    Scalar,
    Term,
    Version,
    Vocabulary,
)
from app.domain.method_contract.values import Cell, Row, Value


def value(key: str, raw: str | int | bool) -> Value:
    return Value(key=key, rows=(Row(cells=(Cell(value=raw),)),))


def version(name: str) -> Version:
    return Version(method=name, revision="1")


def admitted(*, multiple: bool = False) -> Definition:
    def numbered(name: str) -> Port:
        return Port(
            key=name,
            meaning=Meaning(terms=(Term(scope="demo", term_id=name, revision="1"),)),
            scalar=Scalar(kind="integer", floor=0),
        )

    source = numbered("order")
    outputs = (
        (numbered("count"), numbered("balance")) if multiple else (numbered("count"),)
    )
    rights = (
        Right(
            resource=version("ledger"),
            account="demo",
            operation="read",
            purpose="audit",
            destination="customer",
            scope="demo",
            fields=("order",),
        ),
    )
    m = Method(
        version=version("count"),
        inputs=(source,),
        outputs=outputs,
        tool=version("ledger.reader"),
        limits=Limits(currency="CNY", cost=20),
        attempt_cost=10,
        checks=tuple(
            Check(
                output=p.key,
                rule=version("audit." + p.key),
                independent=p.key == "count",
            )
            for p in outputs
        ),
        rights=rights,
        purpose="audit",
        approvals=("owner",),
        max_attempts=2,
        correct_once=True,
    )
    vocab = Vocabulary(
        revision="demo", terms=tuple(p.meaning.terms[0] for p in (source, *outputs))
    )
    return Definition(
        schema_version="sunmoon.expert.2",
        root=m.version,
        methods=(m,),
        vocabulary=vocab,
    )


def uses(
    e: Engine,
    c: Commission,
    *,
    collection: str | None = None,
    reservation: str | None = None,
) -> tuple[CurrentUse, ...]:
    result = []

    def visit(method: Method, site: tuple[str, ...], parent: str | None) -> None:
        right = (
            c.entitlement
            if not site
            else Entitlement(
                kind="included",
                registration=method.version.fingerprint(),
                reference=f"package.{len(result)}",
            )
        )
        held = reservation if not site else None
        buyer = collection if not site else None
        if len(site) == 1 and c.terms:
            right = next(t.entitlement for t in c.terms if site[0] == t.site)
            if right.kind in ("licensed", "per_use"):
                buyer = "purchase." + site[0]
            if right.kind == "per_use":
                held = "hold." + site[0]
        use = MethodUse(
            commission=c.fingerprint(),
            beneficiary=c.beneficiary,
            method=method.version,
            site=site,
            parent=parent,
            entitlement=right,
            collection=buyer,
            reservation=held,
        )
        result.append(
            CurrentUse(use=use, receipt=f"permission.{len(result)}", expires=500)
        )
        for call in method.calls:
            visit(e.methods[call.method], (*site, call.key), use.fingerprint())

    visit(e.root, (), None)
    return tuple(result)


def start(
    d: Definition, identity: str = "case1", limit: int = 100
) -> tuple[Engine, Journal, Access]:
    e = Engine(
        d.model_dump_json().encode(), authority=Registered(digest=d.fingerprint())
    )
    c = Commission(
        identity=identity,
        beneficiary="buyer",
        entitlement=Entitlement(
            kind="own", registration=d.fingerprint(), reference="self"
        ),
        owner="buyer",
        purpose=e.root.purpose,
        version=e.root.version,
        definition=d.fingerprint(),
        currency="CNY",
        limit=limit,
    )
    from app.domain.method_contract.capacity import Capacity, Quota

    resources = dict.fromkeys(r.resource for m in d.methods for r in m.rights)
    access = Access(
        capacity=Capacity(
            revision="bench-v1",
            currency=c.currency,
            cost=10000,
            max_batch=100,
            attempts=300,
            quotas=tuple(Quota(resource=r, attempts=300) for r in resources),
        ),
        commission=identity,
        owner="buyer",
        authorization="epoch",
        methods=uses(e, c),
        rights=e.root.rights,
        allowed_inputs=tuple(p.key for p in e.root.inputs),
        allowed_outputs=tuple(p.key for p in e.root.outputs),
        expires=500,
    )
    return e, e.start(c), access


def supply(e: Engine, j: Journal, a: Access, v: Value) -> Journal:
    return e.supply(
        j, Input(receipt="input." + v.key, value=v), a, 1, expected=j.revision
    )


def success(inv: Invocation, *, charge: int | None = 3) -> Receipt:
    return Receipt(
        currency=inv.currency,
        receipt=inv.fingerprint(),
        action=inv.fingerprint(),
        path=inv.path,
        implementation=inv.implementation,
        attempt=inv.attempt,
        outcome="successful",
        charge=charge,
        artifact="c" * 64,
    )


def candidate(e: Engine, j: Journal, r: Receipt, *outputs: Value) -> Journal:
    assert r.artifact
    return e.submit(
        j,
        r.action,
        "extract." + r.receipt,
        r.artifact,
        Candidate(values=outputs).model_dump_json().encode(),
        expected=j.revision,
    )


def verify(e: Engine, j: Journal, a: Access, key: str) -> Journal:
    check = e.inspect(j, a, 1).checks[key]
    decision = Verdict(
        receipt=key,
        examination=key,
        rule=check.rule,
        evidence="e" * 64,
        permitted=("bind", "branch", "return", "deliver"),
        expires=100,
    )
    return e.assess(j, decision, a, 1, expected=j.revision)
