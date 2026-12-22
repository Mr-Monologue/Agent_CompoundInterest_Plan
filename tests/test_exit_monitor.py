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
    rows[0].update(buy=10, fee=0)
    return {"code": "001532", "role": role, "source": "synthetic", "rows": rows}


def test_cash_flows_and_corporate_actions_are_not_price_moves():
    item = holding(999, 10, 12, 12, 6, 5, 5, 4)
    rows = item["rows"]
    del rows[0]["buy"]
    rows[1].update(buy=10, fee=0)
    rows[3].update(buy=10, fee=0)
    rows[4]["split"] = 2
    rows[5]["dividend"] = 1
    rows[6].update(sell=30, fee=0)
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
    item["rows"][2].update(sell=10, fee=0)
    item["rows"][3].update(buy=2, fee=0)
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


def test_backfill_across_sale_and_reentry(tmp_path):
    item = holding(100, 140, 90, 90, 80, 81)
    rows = item["rows"]
    rows[0]["fee"] = 0
    rows[3].update(sell=10, fee=0)
    rows[4].update(buy=2, fee=0, date="2025-01-02")
    rows[5]["date"] = "2025-01-03"
    source = tmp_path / "p.json"
    source.write_text(json.dumps({"exit_positions": [item]}))
    prev = tmp_path / "previous.json"

    def check(day, prior):
        prev.write_text(json.dumps({"positions": [prior] if prior else []}))
        return monitor(source, START.fromisoformat(day), prev)[0]

    first = check("2024-01-02", {})
    reopened = check("2025-01-03", first)
    (event,) = reopened["events"]
    assert event["new"] and event["date"] == "2024-01-03"
    assert reopened["current"] == [] and reopened["time_weighted"]["peak_return_pct"] == "1.25"
    closed = check("2024-01-04", first)
    assert closed["status"] == "CLOSED" and closed["events"] == [event]
    again = check("2025-01-03", closed)
    assert again["events"] == [{**event, "new": False}]
    assert check("2025-01-03", again)["events"] == again["events"]


@pytest.mark.parametrize("day,side", [(0, "buy"), (1, "buy"), (1, "sell")])
@pytest.mark.parametrize("missing", ["omitted", None])
def test_unknown_trade_fee_blocks_personal_results_only(day, side, missing, tmp_path):
    from investor_core.exit_monitor import daily

    item = holding(100, 100, 70)
    item["rows"][0]["fee"] = 0
    row = item["rows"][day]
    row.update({side: 2, "fee": 0})
    end = START + timedelta(days=2)
    known = position(item, end)
    assert known["profit_cny"] is not None and known["current"]
    if missing == "omitted":
        del row["fee"]
    else:
        row["fee"] = missing
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"exit_positions": [item]}))
    q = tmp_path / "q.json"
    q.write_text(json.dumps(packet()))
    report = daily(0, end, START, p, q, None)
    assert report["product_replay"]["points"] == 3
    unknown = report["positions"][0]
    assert unknown["status"] == "UNKNOWN" and "费用" in unknown["reason"]
    assert unknown.get("profit_cny") is None and unknown.get("time_weighted") is None
    assert not unknown.get("events") and not unknown.get("current")
    assert "复核全部退出" not in report["display_text"]


@pytest.mark.parametrize("offset,counts", [(0, (0, 1, 0)), (110, (0, 0, 1)), (91, (1, 0, 0))])
def test_review_counts_are_distinct_in_both_views(offset, counts):
    from investor_core.exit_monitor import _product_answer
    from investor_core.exit_replay import render

    data = path(100, 140, 120, 120)
    if offset:
        data[START + timedelta(days=3 + offset)] = D(100)
    report = replay(data)
    row = by_mode(report)["dynamic"]
    assert row["wrong_exits_90d"] == (0 if counts[0] else None)
    assert tuple(row[k + "_exits_90d"] for k in ("evaluated", "pending", "missing")) == counts
    for text in (render(report), "\n".join(_product_answer(report, 3))):
        for label, n in zip(("已评价", "未到期", "缺数"), counts, strict=True):
            assert f"{label} {n} 次" in text
        assert ("错误退出 0 次" if counts[0] else "错误退出未判定") in text


def test_reentry_with_only_new_batch_retains_closed_history():
    item = holding(100, 140, 90, 90)
    item["rows"][3].update(sell=10, fee=0)
    end = START + timedelta(days=3)
    closed = position(item, end)
    fresh = holding(50, 51)
    for i, row in enumerate(fresh["rows"], 1):
        row["date"] = str(end + timedelta(days=i))
    current = position(fresh, end + timedelta(days=2), closed)
    assert current["events"] == [{**closed["events"][0], "new": False}]
    assert current["time_weighted"]["peak_return_pct"] == "2.00"
    assert position(fresh, end + timedelta(days=2), current)["events"] == current["events"]


def reentry_history():
    item = holding(100, 140, 90, 90, 80, 100, 130, 90)
    item["rows"][3].update(sell=10, fee=0)
    item["rows"][5].update(buy=3, fee=0)
    return item


def test_batch_event_id_is_independent_of_closed_and_idle_rows():
    item = reentry_history()
    end = START + timedelta(days=7)
    first, second = position(item, end)["events"]
    assert first["id"] != second["id"]
    for offset in (4, 5):
        short = {**item, "rows": item["rows"][offset:]}
        assert position(short, end)["events"][0]["id"] == second["id"]
    item["rows"][1]["nav"] = 160
    assert position(item, end)["events"][-1]["id"] == second["id"]
    item["rows"][5]["buy"] = 4
    assert position(item, end)["events"][-1]["id"] != second["id"]


def test_receipt_and_seen_follow_batch_across_windows(tmp_path):
    item = reentry_history()
    end = START + timedelta(days=7)
    source, prior = tmp_path / "p.json", tmp_path / "prev.json"

    def check(rows, through, previous):
        source.write_text(json.dumps({"exit_positions": [{**item, "rows": rows}]}))
        prior.write_text(json.dumps({"positions": [previous]}))
        return monitor(source, through, prior)[0]

    rows = item["rows"]
    early = position(item, end - timedelta(days=1))
    caught = check(rows[5:], end, early)
    old, risk = caught["events"]
    assert not old["new"] and risk["new"]
    repeated = check(rows, end, caught)
    assert not any(e["new"] for e in repeated["events"])
    item["receipts"] = [{"id": risk["id"], "on": str(end), "source": "receipt"}]
    for window in (rows, rows[5:], rows):
        repeated = check(window, end, repeated)
        old, event = repeated["events"]
        assert old["status"] == "事后可检出"
        assert event["id"] == risk["id"] and event["status"] == "已提醒"
        assert not event["new"]


def test_pre_fix_receipt_migrates_with_complete_history():
    import hashlib

    item = reentry_history()
    end = START + timedelta(days=7)
    legacy = hashlib.sha256(b"001532:satellite")
    for row in item["rows"]:
        legacy.update(json.dumps(row, sort_keys=True).encode())
    key = legacy.hexdigest()
    item["receipts"] = [{"id": key, "on": str(end), "source": "old receipt"}]
    full = position(item, end)
    assert full["events"][-1]["status"] == "已提醒"
    short = {**item, "rows": item["rows"][5:]}
    migrated = position(short, end, full)
    assert migrated["events"][-1]["status"] == "已提醒"
    assert not migrated["events"][-1]["new"]
    assert not position({**item, "receipts": []}, end, {"seen": [key]})["events"][-1]["new"]
    short["rows"][1]["nav"] = 135
    assert position(short, end, migrated)["events"][-1]["status"] == "事后可检出"


def test_receipt_for_closed_batch_arrives_after_window_shrinks():
    item = reentry_history()
    end = START + timedelta(days=7)
    previous = position(item, end)
    old, current = previous["events"]
    item["rows"] = item["rows"][5:]
    item["receipts"] = [{"id": old["id"], "on": str(end), "source": "old receipt"}]
    archived, repeated = position(item, end, previous)["events"]
    assert archived == {**old, "new": False, "status": "已提醒"}
    assert repeated == {**current, "new": False}
