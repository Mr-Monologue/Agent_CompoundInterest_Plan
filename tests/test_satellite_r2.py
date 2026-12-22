"""S02-R2 — only synthetic quotes, via the production research-brief parser."""

import json
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path

import pytest
from s02_sample import fixture
from test_satellite_r1 import public
from test_satellite_r1 import query as query


def trial(rec):
    (t,) = rec["review"]["trials"]
    return t


@pytest.mark.parametrize("field", ["min_redeem_units", "min_remaining_units"])
def test_partial_rejected_without_sale_or_release(query, field):
    raw = fixture()
    raw["funds"][0]["terms"][field] = "10"
    rec = query(raw)
    full, staged = trial(rec)["runs"]
    assert len(full["exits"]) == 1 and D(full["exits"][0]["units"]) == D("19.98")
    assert staged["exit_blocked"] and not staged["horizon_complete"]
    assert not any(D(x["units"]) == D("9.99") for x in staged["exits"])
    rejection = staged["blocked_orders"][0]
    assert rejection["day"] == "2025-07-08" and D(rejection["units"]) == D("9.99")
    assert rejection["reason"] in rec["display_text"]
    row = next(x for x in staged["ledger"] if x["day"] == rejection["day"])
    assert D(row["units"]) == D("19.98") and row["receivable"] == "0.00"
    assert row["cash"] == "8000.00" and "受阻" in row["action"]
    assert rec["review"]["stats"]["breakout_staged"]["n"] == 0
    assert rec["review"]["stats"]["breakout_dynamic"]["n"] == 1
    raw["captured_at"] = "2025-07-08T21:00:00+08:00"
    partial = trial(query(raw))["runs"][1]
    assert partial["fees"] == "2.00" and not partial["exits"]


def test_minimum_applies_even_to_full_redemption(query):
    raw = fixture("double")
    raw["funds"][0]["terms"]["min_redeem_units"] = "50"
    rec = query(raw)
    for run in trial(rec)["runs"]:
        assert not run["exits"] and run["exit_blocked"]
        assert run["fees"] == "2.00" and run["realized_double"] is None
        for row in run["ledger"][1:]:
            assert D(row["units"]) == D("19.98") and row["cash"] == "8000.00"
            assert row["receivable"] == "0.00"
        stat = rec["review"]["stats"]["breakout_" + run["style"]]
        assert stat["n"] == 0 and stat["unavailable"] == 1 and stat["double_pct"] is None
    assert "最低赎回份额" in rec["display_text"]


def test_exact_minimum_and_no_residual_on_full_sale(query):
    raw = fixture()
    raw["funds"][0]["terms"].update(min_redeem_units="9.99", min_remaining_units="9.99")
    full, staged = trial(query(raw))["runs"]
    assert not full["exit_blocked"] and not staged["exit_blocked"]
    assert [D(x["units"]) for x in staged["exits"]] == [D("9.99")] * 2


def siblings():
    raw = fixture()
    raw["funds"].append(dict(deepcopy(raw["funds"][0]), code="900004"))
    raw["paths"]["900004"] = dict(deepcopy(raw["paths"]["900003"]), code="900004")
    raw["funds"][0]["terms"].update(cutoff="09:00", until="2025-07-02")
    return raw


@pytest.mark.parametrize("cutoff,delay", [("09:00", 0), ("15:00", 1)])
def test_expiry_checked_before_sibling_selection(query, cutoff, delay):
    raw = siblings()
    raw["funds"][0]["terms"].update(cutoff=cutoff, apply_delay=delay)
    complete = query(raw)
    assert trial(complete)["signal"]["code"] == "900004"
    assert trial(complete)["runs"][0]["pricing"] == "2025-07-02"
    for path in raw["paths"].values():
        path["rows"] = path["rows"][:21]
    raw["captured_at"] = "2025-07-01T20:00:00+08:00"
    start = query(raw)
    assert trial(start)["id"] == trial(complete)["id"]
    assert "过期" in start["screen"]["tools"]["900003"]["blocked"]
    assert "900004" in start["display_text"]
    assert trial(start)["runs"][0]["ledger"][0]["reserved"] == "2000.00"
    raw["funds"][0]["terms"]["until"] = "2025-07-03"
    assert trial(query(raw))["signal"]["code"] == "900003"


def rolled(day, trim, price="160"):
    raw = public(day)
    raw["paths"]["900003"]["rows"][-1]["price"] = price
    for path in raw["paths"].values():
        path["rows"] = path["rows"][trim:]
    return raw


def test_maturity_survives_rolling_and_endpoint_correction(query):
    rec = None
    for i in (0, 1, 2, 60):
        rec = query(public(i), rec)
    saved = Path(rec["record"]).read_bytes()
    end = trial(rec)["price_control"]
    assert end["through"] == "2025-09-23" and end["gross_cny"] == "700.00"
    raw = rolled(61, 22)
    later = query(raw, rec)
    assert trial(later)["price_control"] == end
    assert trial(later)["id"] == trial(rec)["id"]
    assert trial(later)["tracking_status"] == "archived"
    assert "截至 2025-09-23 毛变动 700.00 元" in later["display_text"]
    assert query(raw, rec) == later
    raw["paths"]["900003"]["rows"][-2]["price"] = "140"
    revised = query(raw, later)
    change = trial(revised)["price_control"]
    assert change["through"] == end["through"] and change["gross_cny"] == "800.00"
    assert revised["record"] != later["record"] and Path(rec["record"]).read_bytes() == saved
    assert (
        trial(json.loads(Path(later["record"]).read_text(encoding="utf-8")))["price_control"] == end
    )


def test_rolling_before_maturity_and_missing_endpoint(query):
    first = query(public(0))
    day2 = query(public(2), first)
    raw = rolled(60, 22, "135")
    raw["paths"]["900003"]["rows"].pop()
    missing = query(raw, day2)
    assert trial(missing)["evaluation_end"] == "2025-09-23"
    assert trial(missing)["gap_on"] == "2025-09-23"
    assert "缺数" in missing["display_text"]
    recovered = query(rolled(61, 23), missing)
    assert trial(recovered)["price_control"]["gross_cny"] == "700.00"
    assert "gap_on" not in trial(recovered)
    assert trial(recovered)["tracking_status"] == "archived"
    assert (
        trial(query(rolled(62, 25), recovered))["price_control"]
        == trial(recovered)["price_control"]
    )


def test_partial_block_then_independent_full_trigger(query):
    raw = fixture()
    raw["funds"][0]["terms"]["min_remaining_units"] = "10"
    staged = trial(query(raw))["runs"][1]
    (exit1,) = staged["exits"]
    assert exit1["signal"] == "2025-07-09" and exit1["pricing"] == "2025-07-10"
    assert D(exit1["units"]) == D("19.98") and exit1["reason"] == "移动止盈"
    assert D(staged["fees"]) == D(exit1["fee"]) + 2
    for row in staged["ledger"]:
        if row["day"] < exit1["pricing"]:
            assert row["receivable"] == "0.00" and row["cash"] == "8000.00"


def test_no_settlement_dates_for_rejected_original(query):
    raw = fixture()
    raw["original"]["terms"]["min_redeem_units"] = "100"
    tools = trial(query(raw))["tools"]
    assert "exit_cash" in tools["reasons"] and "replace_part" in tools["reasons"]
    assert tools["redeem_on"] is None and tools["cash_on"] is None


def test_gap_before_maturity_is_not_a_final_result(query):
    first = query(public(0))
    raw = public(1)
    del raw["paths"]["900003"]
    missing = query(raw, first)
    assert trial(missing)["evaluation_end"] is None
    assert trial(missing)["evaluation_status"] == "missing"
    recovered = query(public(2), missing)
    assert trial(recovered)["evaluation_status"] == "tracking"
    assert trial(recovered)["evaluation_end"] is None
    done = query(public(60), recovered)
    assert trial(done)["evaluation_status"] == "matured"
    assert trial(done)["evaluation_end"] == "2025-09-23"
