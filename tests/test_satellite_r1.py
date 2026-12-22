"""Independent review regressions through the daily research-brief command."""

import json
import sys
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path

import pytest
from s02_sample import fixture

from investor_core.daily_client import main
from investor_core.satellite_daily import QUESTION
from investor_core.satellite_replay import summary

EARLY = "2025-07-01T18:30:00+08:00"
LATE = "2025-07-01T22:00:00+08:00"


@pytest.fixture
def query(tmp_path, monkeypatch, capsys):
    def submit(raw, prior=None):
        path = tmp_path / "input.json"
        path.write_text(json.dumps(raw))
        args = [
            "investor-assistant",
            "--json",
            "research-brief",
            "--question",
            QUESTION,
            "--quotes",
            str(path),
            "--research-state-dir",
            str(tmp_path),
        ]
        if prior:
            args.extend(["--previous", prior["record"]])
        monkeypatch.setattr(sys, "argv", args)
        main()
        result = json.loads(capsys.readouterr().out)
        assert json.loads(Path(result["record"]).read_text(encoding="utf-8")) == result
        assert json.loads(Path(result["snapshot"]).read_text(encoding="utf-8")) == raw
        return result

    return submit


@pytest.mark.parametrize("mode", ["SYNTHETIC", "HISTORICAL"])
@pytest.mark.parametrize("key", ["directory", "fund", "terms"])
def test_intraday(query, mode, key):
    raw = fixture()
    raw.update(mode=mode, captured_at=EARLY)
    if mode == "HISTORICAL":
        for p in raw["paths"].values():
            p["rows"] = p["rows"][:21]
    f = raw["funds"][0]
    {"directory": raw["directory"], "fund": f, "terms": f["terms"]}[key]["known_at"] = LATE
    early = query(raw)
    assert not any(t["runs"] for t in early["review"]["trials"])
    assert "仅影子模拟。" not in early["display_text"]
    assert not any(s["n"] or s["pending"] for s in early["review"]["stats"].values())
    raw["captured_at"] = "2025-07-01T22:30:00+08:00"
    later = query(raw)
    assert later["record"] != early["record"] and later == query(raw)
    assert len(later["review"]["trials"][0]["runs"]) == 2
    assert json.loads(Path(early["record"]).read_text(encoding="utf-8")) == early


def test_cut_only(query, tmp_path):
    raw = fixture()
    raw["captured_at"] = EARLY
    first = query(raw)
    raw["captured_at"] = LATE
    second = query(raw)
    assert first["record"] != second["record"]
    assert len(list((tmp_path / "signals").glob("*.json"))) == 2


def test_late_context_and_original(query):
    raw = fixture()
    raw["captured_at"] = EARLY
    raw["sample"].update(asof=LATE, held=["900002"])
    assert query(raw)["review"]["trials"]
    raw = fixture()
    raw["original"]["terms"]["known_at"] = LATE.replace("07-01", "07-02")
    assert set(query(raw)["review"]["trials"][0]["tools"]["end_cny"]) == {"hold", "new_only"}


def public(i):
    raw = fixture()
    stamp = raw["paths"]["510300"]["rows"][20 + i]["known_at"]
    raw.update(mode="PUBLIC", captured_at=stamp)
    raw["directory"]["known_at"] = stamp
    raw["funds"][0].update(known_at=stamp, terms=None)
    for p in raw["paths"].values():
        p["rows"] = p["rows"][: 21 + i]
        for r in p["rows"]:
            r["known_at"] = stamp
    return raw


def test_follow_public(query):
    a = query(public(0))
    b = query(public(1), a)
    c = query(public(2), b)
    first = a["review"]["trials"][0]
    for rec in [b, c]:
        (tracked,) = rec["review"]["trials"]
        assert tracked["id"] == first["id"] and tracked["blocked"] == first["blocked"]
        assert not tracked["runs"] and "既有跟踪 1" in rec["display_text"]
    assert c["review"]["trials"][0]["price_control"]["gross_cny"] == "500.00"
    assert query(public(2), b) == c
    raw = public(3)
    raw["funds"][0]["terms"] = fixture()["funds"][0]["terms"]
    raw["paths"]["900003"]["conflicts"] = ["2025-07-04"]
    d = query(raw, c)
    assert d["review"]["trials"][0]["id"] == first["id"]
    assert d["review"]["trials"][0]["price_control"] == c["review"]["trials"][0]["price_control"]
    raw["paths"]["510300"]["rows"] = []
    assert query(raw, d)["review"]["trials"][0]["blocked"] == first["blocked"]


def test_siblings(query):
    raw = fixture()
    raw["funds"].append(dict(deepcopy(raw["funds"][0]), code="900004"))
    raw["paths"]["900004"] = dict(raw["paths"]["900003"], code="900004")
    raw["funds"][0]["terms"]["limit"] = "100"
    result = query(raw)
    assert result["observations"][0]["candidate"]["code"] == "900004"
    assert "限额" in result["screen"]["tools"]["900003"]["blocked"]
    assert result["review"]["trials"][0]["runs"]
    for f in raw["funds"]:
        f["family"] = f["target"]
    assert query(raw)["screen"]["admitted_count"] == 2


@pytest.mark.parametrize("level", ["packet", "path"])
def test_price_only(query, level):
    raw = fixture("double")
    (raw if level == "packet" else raw["paths"]["900003"])["basis"] = "ETF_PRICE_ONLY"
    f = raw["funds"][0]
    f["venue"] = "ETF"
    f["terms"].update(pricing="EXCHANGE_CLOSE", premium="0.001")
    report = query(raw)
    assert not report["review"]["trials"][0]["runs"]
    assert report["review"]["stats"]["breakout_dynamic"]["double_pct"] is None
    assert "分红" in report["display_text"]


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ({"buy": False}, {}, {"hold", "exit_cash", "new_only", "replace_part"}),
        ({"limit": "100"}, {}, {"hold", "exit_cash", "new_only", "replace_part"}),
        ({"sell": False}, {}, {"hold", "new_only"}),
        ({}, {"buy": False}, {"hold", "exit_cash"}),
        ({"until": "2025-07-01"}, {}, {"hold", "new_only"}),
        ({"settle": 90}, {}, {"hold", "new_only"}),
        ({}, {"until": "2025-07-02"}, {"hold", "new_only", "exit_cash"}),
        ({"min_remaining_units": "61"}, {}, {"hold", "new_only", "exit_cash"}),
    ],
)
def test_independent_routes(query, old, new, expected):
    raw = fixture()
    raw["original"]["terms"].update(old)
    raw["funds"][0]["terms"].update(new)
    t = query(raw)["review"]["trials"][0]["tools"]
    assert set(t["end_cny"]) == expected
    assert set(t["reasons"]) == {"hold", "exit_cash", "new_only", "replace_part"} - expected
    assert t["best"] in expected


def test_flat_review_and_ledger(query):
    raw = fixture()
    for r in raw["paths"]["900003"]["rows"]:
        if r["day"] >= "2025-07-08":
            r["price"] = "123"
    result = query(raw)
    exit1 = result["review"]["trials"][0]["runs"][0]["exits"][0]
    assert exit1["missed_cny"] == "0.00"
    assert exit1["legacy_missed_cny"] == exit1["fee"] == "12.29"
    assert exit1["net_vs_hold_cny"] == "-12.29"
    assert "纯价格反弹 0.00" in result["display_text"]
    raw["captured_at"] = "2025-07-10T22:00:00+08:00"
    order = query(raw)["review"]["trials"][0]["runs"][0]["exits"][0]
    assert order["review_on"] is None and order["net_vs_hold_cny"] is None
    assert order["missed_cny"] is None
    raw = fixture()
    staged = query(raw)["review"]["trials"][0]["runs"][1]
    assert [D(o["units"]) for o in staged["exits"]] == [D("9.99")] * 2
    prices = {r["day"]: D(r["price"]) for r in raw["paths"]["900003"]["rows"]}
    for item in staged["ledger"]:
        total = (
            sum(D(item[k]) for k in ("cash", "receivable", "reserved"))
            + D(item["units"]) * prices[item["day"]]
        )
        assert abs(total - D(item["equity"])) <= D(".01")


def test_denominators(query):
    raw = fixture("double")
    t = query(raw)["review"]["trials"][0]
    assert summary([t, t])["breakout_dynamic"]["n"] == 1
    raw["paths"]["900002"]["rows"][21]["price"] = "120"
    review = query(raw)["review"]
    assert review["stats"]["breakout_dynamic"]["n"] == 2
    assert review["stats"]["breakout_staged"]["n"] == 2
    assert review["stats"]["recovery_dynamic"]["n"] == 0
    del raw["paths"]["900003"]["rows"][38]
    stats = query(raw)["review"]["stats"]["breakout_dynamic"]
    assert stats["missing"] == 2 and stats["pending"] == stats["n"] == 0


def test_public_excerpt_no_backdating(query):
    src = Path(__file__).parent / "fixtures" / "s02_public_20261222.json"
    rec = query(json.loads(src.read_text(encoding="utf-8")))
    assert rec["market"]["coverage"] == [12, 12] and rec["market"]["amount_coverage"] == 0
    bank = rec["observations"][0]
    assert bank["candidate"]["code"] == "159253"
    assert bank["price_control"]["gross_cny"] == "9.38"
    assert not rec["review"]["trials"] and rec["suitability"] is None
    assert "未计分红及费用" in rec["display_text"]


def test_public_follow_missing_and_expired(query):
    first = query(public(0))
    raw = public(1)
    del raw["paths"]["900003"]
    rec = query(raw, first)
    assert rec["review"]["counts"]["archived"] == 1
    resumed = query(public(2), rec)
    assert resumed["review"]["counts"]["tracking"] == 1
    final = query(public(61), resumed)
    assert final["review"]["counts"]["archived"] == 1
    assert final["review"]["trials"][0]["first_snapshot"] == first["snapshot"]
    assert not final["review"]["trials"][0]["runs"]


def test_original_quoted_late_and_missing_endpoint(query):
    raw = fixture()
    raw["original"]["known_at"] = LATE
    raw["captured_at"] = EARLY
    assert "tools" not in query(raw)["review"]["trials"][0]
    raw = fixture()
    del raw["paths"]["000001"]["rows"][81]
    tools = query(raw)["review"]["trials"][0]["tools"]
    assert set(tools["end_cny"]) == {"exit_cash"}
    assert tools["vs_hold"]["exit_cash"] is None


def test_unknown_fee_and_different_replacement_cash(query):
    raw = fixture()
    raw["original"]["terms"]["sell_fee"] = None
    assert set(query(raw)["review"]["trials"][0]["tools"]["end_cny"]) == {"hold", "new_only"}
    raw = fixture()
    raw["funds"][0]["terms"]["limit"] = "1995"
    trial = query(raw)["review"]["trials"][0]
    assert trial["blocked"] and "replace_part" in trial["tools"]["end_cny"]
    assert "new_only" in trial["tools"]["reasons"]
