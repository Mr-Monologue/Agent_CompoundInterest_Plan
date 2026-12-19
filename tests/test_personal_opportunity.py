"""Public synthetic inputs only, no network or private packet."""

from decimal import Decimal

import pytest

from investor_core.personal_daily import remaining
from investor_core.personal_execution import cumulative
from investor_core.personal_increment import increment
from investor_core.personal_opportunity import classify, exposures, retain, summary
from investor_core.personal_scan import adjusted, families, fees, holdings


def test_directory_groups_do_not_merge_terms_or_currencies():
    rows = families(
        'var list=[["111111","","甲中证红利低波动指数A","指数型-股票"],'
        '["111112","","甲中证红利低波动指数C","指数型-股票"],'
        '["111113","","甲中证红利低波动指数美元A","指数型-股票"]];'
    )
    assert rows == {"listed": 3, "groups": {"甲中证红利低波动指数": {"A": "111111", "C": "111112"}}}
    page = "<title>test(111111)</title>交易状态 申购状态 暂停申购 日累计申购限额 10元"
    assert fees(page, "111111")["申购状态"] == "暂停申购"
    with pytest.raises(ValueError):
        fees(page, "111112")


def test_stale_late_conflict_and_parse_correction_are_not_new_investments():
    old = {
        "through": "2025-01-10",
        "late": ["x"],
        "digest": "a",
        "holdings": [1],
        "status": {"x": "暂停"},
    }
    assert classify(old, old) == "无实质变化"
    assert "迟到" in classify(dict(old, late=[]), old)
    assert "订正" in classify(dict(old, holdings=[2]), old)
    assert "渠道条件变化" in classify(dict(old, status={"x": "开放"}), old)
    raw = {
        "end": "2025-01-11",
        "checked_at": "2025-01-11T11:00:00+08:00",
        "errors": {"fees/x": "timeout"},
    }
    first = dict(
        raw,
        fees={
            "x": {
                "terms": {"申购状态": "暂停"},
                "source": {"retrieved_at": "2025-01-11T10:00:00+08:00"},
            }
        },
        checked_at="2025-01-11T10:00:00+08:00",
    )
    retain(raw, first)
    assert raw["retained"]["fees/x"] == first["checked_at"]
    raw.update(
        listing={"groups": {}, "listed": None},
        index={
            "sh000001": {
                "status": "SOURCE_CONFLICT",
                "sources": [{"retrieved_at": "2025-01-11T10:00:00+08:00"}],
            }
        },
    )
    spec = {
        "announcements": {"x": {"checked_at": first["checked_at"], "state": "开放"}},
        "held": [],
        "watch": [],
        "reports": {},
        "start": "2023-12-01",
        "period": "2024-09-30",
        "allocation": {"002340": 10},
    }

    def run(prior):
        return summary(
            raw,
            spec,
            {"compiled_on": "2024-12-31", "funds": {}},
            {"observed_on": "2025-01-10"},
            prior,
        )

    result = run({})
    assert result["facts"]["late"] == ["040046", "016452"]
    assert "市场来源冲突" in result["display_text"] and "渠道来源冲突" in result["display_text"]
    assert run(result)["state"] == "无实质变化"
    assert run(result)["research"] == result["research"]


def test_ex_date_exact_and_no_monthly_rebalance():
    quotes = {
        "observations": [{"date": "2025-01-01", "nav": "1"}, {"date": "2025-01-02", "nav": "0.9"}]
    }
    div = {"events": [{"ex_date": "2025-01-02", "cash_per_unit": "0.1"}]}
    assert adjusted(quotes, div)["2025-01-02"].quantize(Decimal("0.01")) == 1
    with pytest.raises(ValueError):
        adjusted({"observations": quotes["observations"][:1]}, div)
    months = [f"2025-{n:02}" for n in range(1, 13)]
    flat = [Decimal(1)] * 12
    factors = {
        "000032": flat,
        "022463": flat,
        "002340": flat,
        "111111": [Decimal(2), Decimal(".5"), *flat[2:]],
    }
    params = {"022463": 20, "000032": 20, "cash": 20, "002340": 20, "budget": 80}
    result = increment(months, factors, "111111", params)
    assert result["plans"]["各半"]["end_cny"] == "80.00"
    assert result["plans"]["只换新增"]["drawdown_pct"] == "-20.00"
    assert result["plans"]["原安排"]["vs_original_cny"] == "0.00"
    assert result["tests"]["windows"] == 1
    with pytest.raises(ValueError):
        increment(months, factors, "111111", dict(params, budget=70))


def test_target_and_direct_same_period_only():
    html = (
        "<h4>/123456.html 2025-03-31</h4>股票代码占净值<tbody>"
        + "".join(
            f"<tr><td>{i}</td><td>{i + 100000}</td><td>x</td><td>1%</td><td></td><td></td></tr>"
            for i in range(1, 11)
        )
        + "</tbody>"
    )
    rows = holdings(html, "123456", "2025-03-31")
    with pytest.raises(ValueError):
        holdings(html, "123456", "2025-06-30")
    data = {"period": "2025-03-31", "rows": rows}
    cfg = {
        "allocation": {"002340": 20},
        "period": data["period"],
        "reports": {
            "a": {
                "period": data["period"],
                "target": "b",
                "target_pct": 80,
                "finance": 1,
                "manufacturing": 2,
                "target_finance": 25,
                "target_manufacturing": 40,
            }
        },
    }
    result = exposures({"top": {"a": data, "b": data}}, cfg, {"funds": {}}, ["a"])
    assert result["exposures"]["a"]["finance_cny"] == "4.20"
    assert result["exposures"]["a"]["known_top_pct"] == "18.00"


def test_shared_budget_and_overlapping_advice_windows():
    week = {
        "budget": "100",
        "complete": True,
        "scheduled": 5,
        "nasdaq_scheduled": 5,
        "nasdaq_budget": 25,
        "orders": {"ref": {"code": "040046", "occupied": 10, "gross": 10}},
    }
    remaining(week, {}, [])
    assert (week["remaining"], week["remaining_nasdaq_cny"]) == ("85.00", "10.00")
    rows = [
        {
            "version": v,
            "issued_at": str(i),
            "week": ["2025-01-06", "2025-01-12"],
            "actual_minus_preferred_cny": delta,
            "valuation_on": "2025-01-10",
        }
        for i, (v, delta) in enumerate(zip("abc", ("0.10", "0.23", None), strict=True))
    ]
    totals = cumulative(rows, [{"version": v, "status": "待补证"} for v in "abc"])
    assert totals == {
        "included": ["a"],
        "overlap": ["b"],
        "missing": ["c"],
        "actual_minus_preferred_cny": "0.10",
    }
