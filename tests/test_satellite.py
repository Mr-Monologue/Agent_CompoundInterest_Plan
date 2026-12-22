import json
import sqlite3
import sys
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from s02_sample import fixture
from test_weekly_reports import terminal_plan

from investor_core.daily_client import main
from investor_core.personal_discovery import LOCAL
from investor_core.satellite_daily import QUESTION, brief, observation, render
from investor_core.satellite_radar import clock, sense
from investor_core.satellite_replay import gate
from investor_core.satellite_sources import Feed


def run(raw, cut=None):
    return observation(raw, cut or clock(raw["captured_at"]), raw.get("sample", {}))


def trial(raw):
    (row,) = run(raw)["review"]["trials"]
    return row


def test_no_code_question_and_isolation(tmp_path, monkeypatch, capsys):
    settings, *_ = terminal_plan(tmp_path / "active.db")

    def state():
        with sqlite3.connect(settings.db_path) as db:
            return list(db.iterdump())

    monkeypatch.setenv("INVESTOR_DB_PATH", str(settings.db_path))
    before = state()
    packet = tmp_path / "packet.json"
    packet.write_text(json.dumps(fixture()))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "investor-assistant",
            "--json",
            "research-brief",
            "--question",
            QUESTION.replace(",", "\uff0c") + "\uff1f",
            "--quotes",
            str(packet),
            "--research-state-dir",
            str(tmp_path / "shadow"),
        ],
    )
    main()
    record = json.loads(capsys.readouterr().out)
    assert record["simulation_only"] and record["mode"] == "SYNTHETIC"
    assert record["observations"][0]["candidate"]["outside"]
    assert record["screen"]["admitted"]["900002"][0]["held_overlap"] == {"000001": "2.00"}
    assert record["review"]["trials"][0]["signal"]["day"] == "2025-07-01"
    assert state() == before
    assert len(list((tmp_path / "shadow/signals").glob("*.json"))) == 2


def test_market_same_sessions_no_lookahead():
    raw = fixture()
    rows = raw["paths"]["900002"]["rows"]
    end = clock(rows[20]["known_at"])
    first = run(raw, end)
    (event,) = first["review"]["trials"]
    assert event["signal"]["modes"] == ["breakout"]
    assert event["runs"][0]["ledger"][0]["reserved"] == "2000.00"
    assert event["runs"][0]["pricing"] is None
    assert first["review"]["stats"]["breakout_dynamic"]["double_pct"] is None
    assert first["market"]["leaders"][0]["turnover_pct"] is not None
    assert not run(raw, end - timedelta(minutes=1)).get("review")
    raw["paths"]["900003"]["rows"][-1]["price"] = "99999"
    assert run(raw, end) == first
    assert trial(raw)["id"] == event["id"]
    raw["directory"]["known_at"] = raw["captured_at"]
    assert run(raw)["review"]["trials"] == []
    assert run(raw, end)["directory"] == {}


@pytest.mark.parametrize(
    "field,value",
    [("currency", "USD"), ("calendar", "US"), ("code", "000099"), ("conflicts", ["2025-07-01"])],
)
def test_bad_alignment_and_conflicts(field, value):
    raw = fixture()
    raw["paths"]["900002"][field] = value
    report = run(raw)
    assert report["market"]["coverage"] == [1, 2]
    assert "900002" in report["market"]["gaps"]
    assert report["review"]["trials"] == []


def test_stale_and_missing_session():
    raw = fixture()
    del raw["paths"]["900002"]["rows"][-3]
    assert not run(raw)["observations"]
    stale = run(raw, clock(raw["captured_at"]) + timedelta(days=9))
    assert "过期" in render(stale) and not stale["observations"]


def test_late_price_cannot_trigger_early():
    raw = fixture("loss")
    quotes = raw["paths"]["900003"]["rows"]
    quotes[22]["known_at"] = quotes[24]["known_at"]
    run1 = trial(raw)["runs"][0]
    assert not any(e["signal"] < quotes[24]["day"] for e in run1["exits"])
    quotes[20]["known_at"] = quotes[21]["known_at"]
    assert not run(raw)["review"]["trials"]


def test_first_signal_survives_future_quote_gap():
    raw = fixture()
    original = trial(raw)
    del raw["paths"]["900003"]["rows"][-10]
    new = trial(raw)
    assert new["id"] == original["id"] and new["gap_on"]
    assert new["runs"][0]["exits"] == original["runs"][0]["exits"]
    assert not new["runs"][0]["horizon_complete"]


def test_reinvestment_and_unknown_dividend():
    raw = fixture()
    path = raw["paths"]["900003"]
    path["basis"] = "UNIT_NAV"
    assert not run(raw)["review"]["trials"]
    for row in path["rows"]:
        row["distribution"] = "0"
    path["rows"][1].update(price="90", distribution="10")
    radar = sense(raw, clock(raw["captured_at"]))
    assert round(D(list(radar["paths"]["900003"].values())[1]["price"]), 2) == 100


@pytest.mark.parametrize(
    "change",
    [
        {"active": False},
        {"target": "other"},
        {"basket": {"one": "45"}},
        {"previous": {"other": "12"}},
        {"known_at": "2028-01-01T00:00:00+08:00"},
        {"period": "2025-12-31"},
    ],
)
def test_exposure_and_vintage(change):
    raw = fixture()
    raw["funds"][0].update(change)
    result = run(raw)
    assert result["screen"]["excluded"]["900003"] and not result["review"]["trials"]


def test_siblings_and_existing_held():
    raw = fixture()
    raw["funds"].append(dict(raw["funds"][0], code="900004"))
    raw["paths"]["900004"] = dict(raw["paths"]["900003"], code="900004")
    assert "同系列" in run(raw)["screen"]["excluded"]["900004"]
    raw["sample"]["held"].append("900002")
    assert not run(raw)["review"]["trials"]


def test_fees_delay_replacement_and_settlement():
    row = trial(fixture())
    dynamic, staged = row["runs"]
    assert dynamic["pricing"] == "2025-07-02" and dynamic["confirmation"] == "2025-07-03"
    assert dynamic["fees"] == "14.29" and dynamic["net_cny"] == "445.25"
    assert row["cash_control"] == "10000.00"
    a, b = staged["exits"]
    assert a["signal"] < a["pricing"] < a["available"]
    assert a["reason"] == "分批兑现" and b["reason"] == "移动止盈"
    assert D(staged["net_cny"]) == D("266.33")
    ledger = {r["day"]: r for r in staged["ledger"]}
    assert ledger[a["pricing"]]["cash"] == "8000.00"
    assert D(ledger[a["pricing"]]["receivable"]) > 0
    assert ledger[b["available"]]["cash"] == "10266.33"
    assert row["tools"]["gap_sessions"] == 3 and len(row["tools"]["end_cny"]) == 4
    delayed = trial(fixture("late"))
    assert delayed["runs"][0]["pricing"] == "2025-07-03"
    assert "工具赶不上" in delayed["tools"]["replacement_gap"]


@pytest.mark.parametrize("case,best", [("original", "hold"), ("cash", "exit_cash")])
def test_no_preferred_winner(case, best):
    assert trial(fixture(case))["tools"]["best"] == best


def test_losses_rebound_and_double():
    row = trial(fixture("loss"))["runs"][0]
    assert row["net_cny"] == "-608.39" and row["wrong_exits"] == 1
    assert D(row["exits"][0]["missed_cny"]) > 1000
    assert row["exits"][0]["review_on"] > row["exits"][0]["pricing"]
    assert row["giveback_pct"] is None
    assert trial(fixture("recover"))["signal"]["modes"] == ["recovery"]
    assert not run(fixture("flat"))["review"]["trials"]
    stats = run(fixture("double"))["review"]["stats"]["breakout_dynamic"]
    assert stats["double_pct"] == "100.00" and stats["days_to_double"] == [2]
    assert stats["n"] == 1 and stats["worst_pct"] == stats["median_pct"]


def test_refusal_and_etf_separation():
    assert "工具赶不上" in trial(fixture("slow"))["blocked"]
    refusal = trial(fixture("blocked"))
    assert not refusal["runs"] and D(refusal["foregone_gross_cny"]) > 0
    fund = fixture()["funds"][0]
    for key in ("minimum", "confirm", "sell_fee", "cutoff", "limit", "dividends"):
        assert gate(dict(fund, terms={**fund["terms"], key: None}), "2025-07-01")
    fund["venue"] = "ETF"
    assert gate(fund, "2025-07-01")
    fund["terms"].update(pricing="EXCHANGE_CLOSE", premium=".03")
    assert gate(fund, "2025-07-01")
    fund["terms"]["premium"] = ".005"
    assert not gate(fund, "2025-07-01")


def test_idempotence_and_revision(tmp_path):
    raw = fixture()
    path = tmp_path / "in.json"
    end = date(2025, 10, 31)
    path.write_text(json.dumps(raw))
    r = brief(end, tmp_path, path)
    assert r == brief(end, tmp_path, path)
    first = Path(r["record"]).read_bytes()
    revised = deepcopy(raw)
    revised["paths"]["900003"]["rows"][22]["price"] = "79"
    path.write_text(json.dumps(revised))
    result = brief(end, tmp_path, path, previous=Path(r["record"]))
    assert result["record"] != r["record"]
    assert result["review"]["trials"][0]["id"] == r["review"]["trials"][0]["id"]
    assert Path(r["record"]).read_bytes() == first


def test_timeout_offline_and_rate_limit(tmp_path):
    class Offline:
        def download(self, url, params):
            raise httpx.ReadTimeout("offline")

    feed = Feed(tmp_path, Offline(), limit=2)
    r = brief(datetime.now(LOCAL).date(), tmp_path, provider=feed)
    assert feed.calls == 2 and not r["observations"] and "无法判定" in r["display_text"]


def test_cache_and_cross_source_conflict(tmp_path):
    class Public:
        def download(self, url, params):
            d = "2025-01-06"
            text = (
                [{"code": "cn_510300", "status": 0, "hq": [[d, 0, "4", 0, 0, 0, 0, 0, "3"]]}]
                if "sohu" in url
                else [{"day": d, "close": "5"}]
            )
            return json.dumps(text), {"url": url, "retrieved_at": "2025-01-06T17:00:00+08:00"}

    feed = Feed(tmp_path, Public())
    for _ in range(2):
        data = feed.prices("510300", date(2025, 1, 6))
        assert data["conflicts"] == ["2025-01-06"]
        assert data["rows"][0]["amount"] == "30000"
    assert feed.hits == 2 and feed.calls == 2


def test_holiday_and_stale_directory_are_checked_at_signal_time():
    raw = fixture()
    # The calendar comes from the reference, never fill a weekend or a closed session.
    for p in raw["paths"].values():
        del p["rows"][21]
    r = trial(raw)
    assert r["runs"][0]["pricing"] == "2025-07-03"
    raw = fixture()
    for p in raw["paths"].values():
        p["rows"].append(
            {**p["rows"][-1], "day": "2025-10-10", "known_at": "2025-10-10T19:00:00+08:00"}
        )
    raw["captured_at"] = "2025-10-10T20:00:00+08:00"
    report = run(raw)
    assert "陈旧" in report["screen"]["excluded"]["900003"]
    assert report["review"]["trials"][0]["signal"]["day"] == "2025-07-01"


def test_no_retroactive_channel_authorization():
    raw = fixture()
    t = raw["funds"][0]["terms"]
    t["known_at"] = "2025-07-02T09:00:00+08:00"
    row = trial(raw)
    assert row["blocked"] and not row["runs"] and row["signal"]["fund"]["terms"] is None
    raw = fixture()
    raw["funds"][0]["terms"]["until"] = "2025-07-01"
    assert "过期" in trial(raw)["blocked"]


def test_daily_observation_does_not_retrofit_current_directory(tmp_path):
    p = fixture()
    p["mode"] = "PUBLIC"
    p["directory"]["known_at"] = p["captured_at"]
    src = tmp_path / "input.json"
    src.write_text(json.dumps(p))
    report = brief(date(2025, 9, 30), tmp_path, src)
    assert not report["review"]["trials"] and report["suitability"] is None
    with pytest.raises(ValueError):
        brief(date(2025, 7, 1), tmp_path, src)


def test_incremental_fetch_retains_old_timestamps(tmp_path):
    class Public:
        def download(self, url, params):
            assert "sohu" in url and params["start"] == "20250214"
            return json.dumps(
                [
                    {
                        "code": "cn_510300",
                        "status": 0,
                        "hq": [["2025-03-03", 0, "5", 0, 0, 0, 0, 0, "3"]],
                    }
                ]
            ), {"url": url, "retrieved_at": "2025-03-03T17:00:00+08:00"}

    stamp = "2025-02-28T18:00:00+08:00"
    old = [
        {
            "day": str(date(2024, 12, 31) + timedelta(days=i)),
            "price": "4",
            "source": "sohu-510300",
            "known_at": stamp,
        }
        for i in range(60)
    ]
    base = tmp_path / "series" / "510300"
    base.mkdir(parents=True)
    (base / "2025-02-28.json").write_text(json.dumps({"code": "510300", "rows": old}))
    result = Feed(tmp_path, Public(), limit=1).prices("510300", date(2025, 3, 3))
    assert result["rows"][0]["known_at"] == stamp
    assert result["rows"][-1]["price"] == "5"


def test_ranking_reserves_room_for_recovery_and_both_extremes():
    raw = fixture("recover")
    cut = clock(raw["paths"]["900002"]["rows"][20]["known_at"])
    for code, value in (("100001", "120"), ("100002", "115"), ("100003", "95")):
        raw["directions"][code] = {"name": code, "category": "行业"}
        path = deepcopy(raw["paths"]["510300"])
        path["code"] = code
        path["rows"][0]["price"] = "150"
        path["rows"][20]["price"] = value
        raw["paths"][code] = path
    assert [r["code"] for r in sense(raw, cut)["leaders"]] == ["100001", "900002", "100003"]


def test_expiry_cannot_create_exit_proceeds():
    raw = fixture()
    raw["funds"][0]["terms"]["until"] = "2025-07-04"
    result = run(raw)["review"]
    run1 = result["trials"][0]["runs"][0]
    assert run1["exit_blocked"] and not run1["exits"]
    assert run1["ledger"][-1]["cash"] == "8000.00"
    assert result["stats"]["breakout_dynamic"]["unavailable"] == 1
    assert result["stats"]["breakout_dynamic"]["n"] == 0


def test_future_conflict_freezes_prior_signal_instead_of_erasing_it():
    raw = fixture()
    first = trial(raw)
    raw["paths"]["900003"]["conflicts"] = ["2025-07-04"]
    current = trial(raw)
    assert first["id"] == current["id"]
    assert current["gap_on"] == "2025-07-04" and not current["runs"][0]["exits"]


def test_historical_mode_has_no_sample_portfolio(tmp_path):
    path = tmp_path / "packet.json"
    raw = fixture()
    raw["mode"] = "HISTORICAL"
    path.write_text(json.dumps(raw))
    result = brief(date(2025, 7, 1), tmp_path, path)
    assert result["display_text"].startswith("历史回放")
    assert result["observations"][0]["candidate"]["outside"] is None
    assert result["review"]["trials"][0]["runs"][0]["pricing"] is None
