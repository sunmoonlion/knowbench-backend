"""A three-year statement. Only a correctly cited table may feed the calculation."""

from decimal import Decimal

from commission_example import candidate, start, success, supply, value, verify, version
from jsonschema import Draft202012Validator

from app.domain.execution.editions import CatalogReply, Edition, ReadGrant, ReadRequest
from app.domain.execution.engine import Refused
from app.domain.execution.records import Candidate, Citation
from app.domain.method_contract.model import Definition
from app.domain.method_contract.values import Cell, Evidence, Row, Value


def check_annual(definition: Definition) -> None:
    engine, j, a = start(definition, "five")
    j = supply(engine, j, a, value("issuer", "demo"))
    j = supply(engine, j, a, value("closing_year", "2025"))
    key, read = next(iter(engine.inspect(j, a, 1).ready.items()))
    assert read.method.method == "annual_reports"
    j, intent = engine.dispatch(j, key, a, 1, expected=j.revision)
    assert intent
    manifest = Evidence(kind="all", source=version("register"), location="three_years")
    citations = [Citation(key="years", coverage=True, evidence=manifest)]
    rows = []
    for year, amount, cost in (
        ("2025", "15.15", "7.12"),
        ("2023", "100.00", "90.00"),
        ("2024", "12.00", "13.00"),
    ):
        cells = []
        source = version("report." + year)
        query = ReadRequest(
            commission=j.commission.fingerprint(),
            use=read.chain[-1],
            path=read.path,
            method=read.method,
            direction="output",
            port="years",
            column="revenue",
            source=source.method,
            scope=j.inputs[0].fingerprint(),
            object_id=year,
            period=year,
            mode="as_of",
            at=1,
            timezone="Asia/Shanghai",
        )
        disclosure = Edition(
            version=source,
            initial=True,
            disclosed=0,
            discovered=1,
            effective=0,
            obtained=1,
            formats=("table", "pages"),
            locations=("revenue", "cost"),
        )
        facts = CatalogReply(
            request=query.fingerprint(),
            evidence="d" * 64,
            checked=1,
            covered_through=1,
            complete=True,
            editions=(disclosure,),
        )
        grant = ReadGrant(
            receipt="grant." + year,
            request=query.fingerprint(),
            beneficiary=a.owner,
            purpose=j.commission.purpose,
            version=source,
            formats=disclosure.formats,
            locations=disclosure.locations,
            expires=90,
        )
        a = a.model_copy(update={"reads": (*a.reads, grant)})
        j = engine.pin_reading(
            j, query, facts, "use." + year, a, 1, expected=j.revision
        )
        for field, raw in (("revenue", amount), ("cost", cost)):
            e = Evidence(
                kind="line", source=source, location=field, reading="use." + year
            )
            cells.append(Cell(column=field, value=raw, evidence=(e,)))
            citations.append(Citation(key="years", row=year, column=field, evidence=e))
        rows.append(Row(identity=year, cells=tuple(cells)))
    r = success(read, charge=1).model_copy(update={"inventory": tuple(citations)})
    j = engine.record(j, r, expected=j.revision)
    request = engine.inspect(j, a, 1).requests[key]
    validator = Draft202012Validator(request.schema_for_step())
    table = Value(key="years", coverage=manifest, rows=tuple(rows))
    bad_cell = (
        rows[0].cells[0].model_copy(update={"evidence": rows[1].cells[0].evidence})
    )
    wrong = table.model_copy(
        update={
            "rows": (
                rows[0].model_copy(update={"cells": (bad_cell, rows[0].cells[1])}),
                *rows[1:],
            )
        }
    )
    # A valid reference to the wrong year can satisfy the model's schema.
    for item in (wrong, table):
        validator.validate(Candidate(values=(item,)).model_dump(mode="json"))
    try:
        candidate(engine, j, r, wrong)
    except Refused as error:
        assert str(error) == "unverified_cell"
    else:
        raise AssertionError("cross-year reference accepted")
    assert not engine.inspect(j, a, 1).ready and not j.submissions
    j = candidate(engine, j, r, table)
    view = engine.inspect(j, a, 1)
    assert not view.ready and len(view.checks) == 1
    j = verify(engine, j, a, next(iter(view.checks)))
    action, calc = next(iter(engine.inspect(j, a, 1).ready.items()))
    assert calc.method.method == "calculate" and calc.arguments[0].value == table
    without_one = a.model_copy(update={"reads": a.reads[1:]})
    assert not engine.inspect(j, without_one, 1).ready
    j = engine.restore(
        j.model_dump_json().encode(),
        expected_digest=j.fingerprint(),
        commission=j.commission,
    )
    j, intent = engine.dispatch(j, action, a, 1, expected=j.revision)
    assert intent
    assert {(u.object_id, u.column, u.location, u.grant) for u in intent.reads} == {
        (y, f, f, "grant." + y)
        for y in ("2023", "2024", "2025")
        for f in ("revenue", "cost")
    }
    total = sum(
        Decimal(str(row.cells[0].value)) - Decimal(str(row.cells[1].value))
        for row in calc.arguments[0].value.rows
    )
    assert total == Decimal("17.03")
    done = success(calc, charge=1)
    j = engine.record(j, done, expected=j.revision)
    j = candidate(engine, j, done, value("margin", str(total)))
    for _ in range(2):
        j = verify(engine, j, a, next(iter(engine.inspect(j, a, 1).checks)))
    final = engine.inspect(j, a, 1)
    assert final.complete and final.paid == 2
    assert final.deliverable["margin"].examination.value == value("margin", "17.03")
    print(
        "five annual dispatches", len(j.dispatches), "accepted", len(j.products), "PASS"
    )
