"""A three-year statement. Only a correctly cited table may feed the calculation."""

from decimal import Decimal

from commission_example import candidate, start, success, supply, value, verify, version
from jsonschema import Draft202012Validator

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
        for field, raw in (("revenue", amount), ("cost", cost)):
            e = Evidence(kind="line", source=version("report." + year), location=field)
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
    j, intent = engine.dispatch(j, action, a, 1, expected=j.revision)
    assert intent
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
