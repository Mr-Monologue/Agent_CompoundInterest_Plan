import json
import sys
from datetime import timedelta
from decimal import Decimal as D

import pytest
from test_exit_replay import START, by_mode, packet, path

from investor_core.daily_client import main
from investor_core.exit_monitor import QUESTIONS, monitor, position, with_public_nav
from investor_core.exit_replay import replay


def holding(*nav, role="satellite"):
    rows = [{"date": str(START + timedelta(days=i)), "nav": p} for i, p in enumerate(nav)]
    rows[0]["buy"] = 10
    return {"code": "001532", "role": role, "source": "synthetic", "rows": rows}


def test_cash_flows_and_corporate_actions_are_not_price_moves():
    item = holding(999, 10, 12, 12, 6, 5, 5, 4)
    rows = item["rows"]
    del rows[0]["buy"]
    rows[1]["buy"] = 10
    rows[3]["buy"] = 10
    rows[4]["split"] = 2
    rows[5]["dividend"] = 1
    rows[6]["sell"] = 30
    result = position(item, START + timedelta(days=6))
    assert result["shares"] == "10" and result["value_cny"] == "50.00"
    assert result["profit_cny"] == "20.00" and result["profit_giveback_pct"] == "0.00"
    assert result["time_weighted"]["max_drawdown_pct"] == "0.00"
    assert result["time_weighted"]["peak_return_pct"] == "20.00"
    result = position(item, START + timedelta(days=7))
    assert result["profit_giveback_pct"] == "50.00"
    assert result["time_weighted"]["max_drawdown_pct"] == "20.00"
    rows[5]["reinvest"] = True
    assert position(item, START + timedelta(days=7))["shares"] == "18"


def test_closed_batch_peak_is_forgotten_and_no_positive_profit():
    item = holding(10, 30, 30, 10, 9)
    item["rows"][2]["sell"] = 10
    item["rows"][3]["buy"] = 2
    result = position(item, START + timedelta(days=4))
    assert result["profit_cny"] == "-2.00"
    assert result["profit_giveback_pct"] is None
    assert result["time_weighted"]["giveback_pct"] is None


def test_loss_and_protection_differ_by_role():
    end = START + timedelta(days=1)
    assert position(holding(100, 89), end)["current"] == []
    assert "初始亏损保护" in position(holding(100, 89, role="core"), end)["current"]
    end += timedelta(days=1)
    assert "第一档盈利保护" in position(holding(100, 115, 109), end)["current"]
    assert position(holding(100, 115, 109, role="core"), end)["current"] == []
    assert "第二档盈利保护" in position(holding(100, 125, 119), end)["current"]


def test_review_horizon_and_dated_thesis():
    item = holding(*([10] * 181))
    item["rows"][0]["benchmark"] = 100
    item["rows"][-1].update(
        benchmark=106,
        thesis_invalid=True,
        thesis_source="test",
        known_on=str(START + timedelta(days=181)),
    )
    assert position(item, START + timedelta(days=180))["current"] == []
    result = position(item, START + timedelta(days=181))
    assert set(result["current"]) == {"期限复核", "机会成本复核", "投资逻辑失效"}
    assert result["review"] == "复核全部退出"
    del item["rows"][-1]["thesis_source"]
    with pytest.raises(ValueError):
        position(item, START + timedelta(days=181))


def test_backfill_dedup_recovery_and_receipt(tmp_path):
    item = holding(100, 140, 90, 150)
    config = {"regular_weekly_budget_cny": 0, "purchase_suspended": True, "exit_positions": [item]}
    source = tmp_path / "input.json"
    source.write_text(json.dumps(config))
    end = START + timedelta(days=3)
    prior = monitor(source, START, None)
    previous = tmp_path / "prior.json"
    previous.write_text(json.dumps({"positions": prior, "as_of": str(START)}))
    current = monitor(source, end, previous)
    assert current[0]["current"] == []
    (event,) = current[0]["events"]
    assert event["new"] and event["status"] == "事后可检出"
    assert len(event["reasons"]) >= 2
    previous.write_text(json.dumps({"positions": current, "as_of": str(end)}))
    assert not monitor(source, end, previous)[0]["events"][0]["new"]
    item["receipts"] = [{"id": event["id"], "source": "test", "on": str(end)}]
    assert position(item, end)["events"][0]["status"] == "已提醒"
    assert position(item, end - timedelta(days=1))["events"][0]["status"] == "事后可检出"
    with pytest.raises(ValueError):
        monitor(source, START, previous)


@pytest.mark.parametrize("field,value", [("nav", 0), ("sell", 11), ("split", 0), ("fee", -1)])
def test_bad_position_cannot_hide_a_second_fund(tmp_path, field, value):
    invalid = holding(10, 10)
    invalid["rows"][1][field] = value
    valid = holding(10, 8)
    valid["code"] = "999999"
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"exit_positions": [invalid, valid]}))
    assert [p["status"] for p in monitor(p, START + timedelta(days=1), None)] == [
        "UNKNOWN",
        "OBSERVED",
    ]


def test_public_nav_merge_and_missing_receipt_date():
    item = holding(1)
    del item["rows"][0]["nav"]
    end = START + timedelta(days=2)
    with pytest.raises(ValueError, match="分红"):
        with_public_nav(item, end, packet())
    item["reinvest"] = True
    merged = with_public_nav(item, end, packet())
    assert position(merged, end)["profit_cny"] == "1.00"
    item["rows"].append({"date": "2024-01-04", "sell": 2})
    with pytest.raises(ValueError, match="净值"):
        with_public_nav(item, end + timedelta(days=1), packet())


def test_staged_crossing_cannot_sell_twice_and_uses_prior_signal():
    full = by_mode(replay(path(100, 130, 95, 80, 120), fee=D(".01")))["staged"]
    (order,) = full["orders"]
    assert order["fraction"] == "1" and order["net_cny"] == "7920.00"
    first = by_mode(replay(path(100, 130, 115, 108)))["staged"]
    assert first["status"] == "PARTIAL" and first["remaining_fraction"] == "0.5"
    second = by_mode(replay(path(100, 130, 115, 108, 100, 95, 105, 110)))["staged"]
    assert len(second["orders"]) == 2 and second["remaining_fraction"] == "0.0"
    assert second["orders"][0]["signal"] == first["orders"][0]["signal"]
    assert second["end_cny"] == "10900.00"


def test_trend_exit_and_wrong_exit_window():
    data = path(*([100] * 19), 98, 97, 99, *([130] * 90))
    row = by_mode(replay(data, fee=D(".01")))["trend"]
    assert row["signal"]["date"] == "2024-01-21"
    assert row["exit_date"] == "2024-01-22" and row["exit_fee_cny"] == "99.00"
    assert row["wrong_exits_90d"] == 1 and row["missed_rebound_90d_cny"] == "3100.00"
    assert row["unrated_exits_90d"] == 0
    prefix = by_mode(replay(dict(list(data.items())[:22])))["trend"]
    assert prefix["signal"] == row["signal"] and prefix["unrated_exits_90d"] == 1


@pytest.mark.parametrize("question", QUESTIONS)
def test_daily_questions_without_core_or_budget(tmp_path, monkeypatch, capsys, question):
    q = tmp_path / "q.json"
    q.write_text(json.dumps(packet()))
    personal = tmp_path / "p.json"
    personal.write_text(json.dumps({"exit_positions": [holding(100, 140, 100)]}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "investor-assistant",
            "--json",
            "research-brief",
            "--personal",
            str(personal),
            "--quotes",
            str(q),
            "--question",
            question.replace(",", "\uff0c") + "\uff1f",
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-03",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["personal_effect"] == "UNVERIFIED"
    assert result["product_replay"]["points"] == 3
    assert result["positions"][0]["profit_giveback_pct"] == "100.00"
    assert "影子研究" in result["display_text"]


def test_alert_evidence_survives_a_temporary_gap(tmp_path):
    item = holding(100, 150, 100)
    p = tmp_path / "entries.json"
    previous = tmp_path / "previous.json"
    end = START + timedelta(days=2)
    previous.write_text(json.dumps({"positions": [position(item, end)]}))
    p.write_text(json.dumps({"exit_positions": [{**item, "rows": []}]}))
    gap = monitor(p, end, previous)
    assert gap[0]["status"] == "UNKNOWN"
    previous.write_text(json.dumps({"positions": gap}))
    p.write_text(json.dumps({"exit_positions": [item]}))
    assert not monitor(p, end, previous)[0]["events"][0]["new"]


def test_unchanged_nav_does_not_create_a_missed_rebound_from_fees():
    row = by_mode(replay(path(100, *([125] * 95)), fee=D(".01")))["fixed"]
    assert row["wrong_exits_90d"] == 1
    assert row["missed_rebound_90d_cny"] == "0.00"
