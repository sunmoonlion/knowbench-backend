import json

import pytest
from pydantic import ValidationError
from sample_packs import FIN_FORECAST

from app.application.workbench.acceptance import judge
from app.domain.workbench.delivery_assertion import matches_assertion
from app.domain.workbench.packs import AcceptanceRule


@pytest.mark.parametrize(
    ("count", "rows", "expected"),
    [
        (0, [], True),
        (2, [], True),
        (3, [{"period": "2025-01"}], True),
        (6, [{"period": "2025-01"}], True),
        (2, [{"period": "2025-01"}], False),
        (3, [], False),
        (-1, [], False),
        (True, [], False),
        ("2", [], False),
        (2.5, [], False),
    ],
)
def test_sample_forecast_window(count, rows, expected):
    step = next(s for s in FIN_FORECAST.workflow if s.step_id == "forecast")
    result = {
        "method": "两期不足以预测",
        "window": {"count": count},
        "assumptions": ["已排除未完月份", "窗口不足三期"],
        "rows": rows,
        "backtest": None,
        "sql": ["fixture query"],
    }
    assert judge(json.dumps(result), step.acceptance).ok is expected
    if count == 2 and expected:
        for change in (
            {"method": " "},
            {"assumptions": ["", " "]},
            {"backtest": {}},
            {"sql": []},
        ):
            assert not judge(json.dumps(result | change), step.acceptance).ok


def test_invalid_assertion_at_admission():
    for expression in ("unknown()", 'num("items[0]")', 'num("x") ** 3'):
        with pytest.raises(ValidationError):
            AcceptanceRule(kind="assertion", expression=expression)


def test_selectors_check_rows_and_coordinates_against_the_admitted_contract():
    data = {"rows": [{"a": 1, "b": 2, "unit": "day"}, {"a": 2, "b": 4, "unit": "week"}]}
    expression = (
        'pairs("rows", first="a", second="b") == 2 and num("rows[].a", unit="day") == 1'
    )
    rule = AcceptanceRule(kind="assertion", expression=expression)
    assert matches_assertion(rule.expression, data)
    assert not matches_assertion(rule.expression, {"rows": data["rows"][:1]})


@pytest.mark.parametrize(
    "expression",
    [
        'pairs("rows", first="x") == 1',
        'num("rows[].a", unit="day", unit="week") == 1',
        'num("rows[].a", **filters) == 1',
        'num("rows[].a", unit=1) == 1',
        'num("rows[].a", a="1", b="2", c="3", d="4", e="5") == 1',
        'num("a", unit="day") == 1',
        "num(field) == 1",
        'other.num("a") == 1',
    ],
)
def test_malformed_selector_rejected_at_admission_and_execution(expression):
    with pytest.raises(ValidationError):
        AcceptanceRule(kind="assertion", expression=expression)
    assert not matches_assertion(expression, {})
