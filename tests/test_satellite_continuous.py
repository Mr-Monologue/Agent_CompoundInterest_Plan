"""S03 scenario checks against independent amounts and real command processes."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest
from s03_sample import packet
from test_weekly_reports import terminal_plan

from investor_core.satellite_journal import DAILY, WEEK, run
from investor_core.satellite_radar import clock


def submit(root, raw):
    src = root.parent / "quotes.json"
    src.write_text(json.dumps(raw))
    out = run(root, clock(raw["captured_at"]).date(), src)
    assert json.loads(Path(out["record"]).read_text(encoding="utf-8")) == out
    return out


def cmd(root, question, src=None):
    args = [
        sys.executable,
        "-c",
        "from investor_core.daily_client import main;main()",
        "--json",
        "research-brief",
        "--question",
        question.replace(",", "\uff0c") + "\uff1f",
        "--research-state-dir",
        str(root),
    ]
    if src:
        args.extend(["--quotes", str(src)])
    return json.loads(
        subprocess.check_output(args, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"})
    )


def test_reopen_weekly_and_core_isolation(tmp_path, monkeypatch):
    settings, *_ = terminal_plan(tmp_path / "active.db")
    monkeypatch.setenv("INVESTOR_DB_PATH", str(settings.db_path))

    def dump():
        with sqlite3.connect(settings.db_path) as db:
            return list(db.iterdump())

    before = dump()
    src = tmp_path / "sample.json"
    root = tmp_path / "state"
    src.write_text(json.dumps(packet(0)))
    first = cmd(root, DAILY, src)
    assert first["projection"]["curves"]["dynamic"][0]["reserved"] == "2000.00"
    src.write_text(json.dumps(packet(1)))
    second = cmd(root, DAILY, src)
    assert second["previous"] == first["record"] and first["account_id"] == second["account_id"]
    assert second["last_review"]["source"] == first["evidence_id"]
    assert second == cmd(root, DAILY, src)
    assert cmd(root, WEEK)["display_text"] == second["weekly_text"]
    assert len(list((root / "records").glob("*.json"))) == 2
    assert before == dump()


def test_loss_restart_mixed_and_older(tmp_path):
    root = tmp_path / "state"
    submit(root, packet(2))
    with pytest.raises(ValueError, match="乱序"):
        submit(root, packet(1))
    with pytest.raises(ValueError, match="混用"):
        submit(root, dict(packet(3), mode="PUBLIC"))
    shutil.rmtree(root)
    with pytest.raises(ValueError, match="断档"):
        submit(root, packet(4))


def test_rolling_week_cash_and_regular(tmp_path):
    for i in range(10):
        r = submit(tmp_path / "a", packet(i))
        if i == 8:
            assert r["weekly_comparison"]["paths"]["dynamic"]["opening"] == "10797.20"
    p = r["projection"]
    for rows in p["curves"].values():
        for row in rows:
            assert D(row["cash"]) >= 0
            assert sum(D(row[k]) for k in ("cash", "receivable", "reserved", "market")) == D(
                row["equity"]
            )
    assert p["curves"]["dynamic"][5]["cash"] == "8000.00"
    assert p["curves"]["dynamic"][5]["receivable"] == "2445.25"
    assert p["curves"]["dynamic"][7]["cash"] == "10445.25"
    assert p["curves"]["staged"][8]["equity"] == "10266.33"
    assert p["curves"]["staged"][-1]["cash"] == "10266.33"
    comp = r["comparison"]["paths"]
    assert comp["regular"]["equity"] == "10037.96"
    assert comp["regular"]["fees"] == "2.00"
    assert comp["dynamic"]["vs_regular"]["net_cny"] == "407.29"
    assert comp["dynamic"]["vs_cash"]["net_cny"] == "445.25"
    assert comp["staged"]["vs_cash"]["net_cny"] == "266.33"
    assert r["weekly_cases"][0]["day"] == "2025-07-01"
    assert r["weekly_comparison"]["paths"]["dynamic"]["opening"] == "10445.25"
    assert "盈利退出" in r["weekly_text"]


@pytest.mark.parametrize("ordered", [True, False])
def test_competition_not_cumulative(tmp_path, ordered):
    raw = packet(0, count=6, priority=ordered)
    rec = submit(tmp_path / "a", raw)
    p = rec["projection"]
    assert len(p["independent"]) == 6
    assert p["curves"]["dynamic"][0]["reserved"] == ("10000.00" if ordered else "0.00")
    assert ("资金不足" if ordered else "分配未定") in rec["display_text"]
    later = packet(1, count=6, priority=True)
    later["shadow_plan"]["priority"].reverse()
    rec = submit(tmp_path / "a", later)
    assert rec["comparison"]["paths"]["dynamic"]["equity"] == ("9990.00" if ordered else "10000.00")


def test_reinvest_only_after_release(tmp_path):
    for i in range(8):
        raw = packet(i, count=6)
        for j in range(6, i + 1):
            raw["paths"]["900002"]["rows"][20 + j]["price"] = str(150 + j)
        rec = submit(tmp_path / "a", raw)
    p = rec["projection"]
    cash = p["curves"]["dynamic"]
    assert cash[6]["reserved"] == "0.00" and cash[6]["receivable"] == "12226.25"
    assert cash[7]["reserved"] == "12000.00" and cash[7]["cash"] == "226.25"
    assert p["curves"]["staged"][7]["reserved"] == "2000.00"


def test_missing_day_and_no_retroactive_order(tmp_path):
    root = tmp_path / "book"
    submit(root, packet(0))
    rec = submit(root, packet(6))
    assert rec["missed"] == ["2025-07-02", "2025-07-03", "2025-07-04", "2025-07-07", "2025-07-08"]
    trade = rec["projection"]["independent"][0]["runs"][0]
    assert not trade["exits"] and "申请" in trade["ledger"][-1]["action"]
    raw = packet(7)
    raw["paths"]["900002"]["rows"][25]["price"] = "300"
    rec = submit(root, raw)
    assert len(rec["projection"]["independent"]) == 1
    assert rec["projection"]["independent"][0]["runs"][0]["exits"][0]["signal"] == "2025-07-09"


def test_revision_keeps_fill_and_identity(tmp_path):
    root = tmp_path / "a"
    start = submit(root, packet(0))
    first = submit(root, packet(1))
    raw = packet(1)
    raw["paths"]["900003"]["rows"][-1]["price"] = "110"
    revised = submit(root, raw)
    assert revised["change"] == "资料订正"
    assert revised["original"] == first["original"]
    assert revised["comparison"]["paths"]["dynamic"]["equity"] == "10197.80"
    assert first["comparison"]["paths"]["dynamic"]["equity"] == "9998.00"
    assert start["original"]["signals"] == [t["id"] for t in revised["projection"]["independent"]]
    assert json.loads(Path(first["record"]).read_text(encoding="utf-8")) == first


def test_channel_no_retroactivity_and_held(tmp_path):
    raw = packet(0)
    raw["funds"][0]["terms"]["buy_fee"] = None
    first = submit(tmp_path / "a", raw)
    assert first["projection"]["independent"][0]["blocked"]
    later = submit(tmp_path / "a", packet(1))
    assert later["comparison"]["paths"]["dynamic"]["cash"] == "10000.00"
    raw = packet(0)
    raw["sample"]["held"].append("900003")
    assert not submit(tmp_path / "b", raw)["projection"]["independent"]
    raw = packet(0)
    raw["funds"][0]["terms"]["known_at"] = "2025-07-01T19:00:00+08:00"
    assert submit(tmp_path / "c", raw)["comparison"]["paths"]["dynamic"]["reserved"] == "0.00"


def test_week_flat_no_baseline(tmp_path):
    raw = packet(0, "flat")
    del raw["shadow_plan"]
    rec = submit(tmp_path / "x", raw)
    assert "不判胜负" in rec["weekly_text"]
    assert rec["comparison"]["paths"]["dynamic"]["vs_regular"] is None
    assert rec["comparison"]["paths"]["dynamic"]["vs_cash"]["net_cny"] == "0.00"


def test_limits_and_maturity(tmp_path):
    root = tmp_path / "a"
    for i in (0, 1, 2, 4, 5, 6, 7, 25, 29, 60, 61, 62):
        raw = packet(i)
        raw["funds"][0]["terms"]["min_redeem_units"] = "10"
        rec = submit(root, raw)
    t = rec["projection"]["independent"][0]
    assert t["control_end"] == "2025-09-23"
    assert t["runs"][0]["exits"][0]["review_on"] == "2025-08-05"
    assert t["runs"][0]["horizon_end"] == "2025-09-24"
    assert t["runs"][1]["blocked_orders"][0]["day"] == "2025-07-08"
    assert rec["projection"]["stats"]["breakout_staged"]["unavailable"] == 1
    raw["paths"]["900003"]["rows"][80]["price"] = "140"
    corrected = submit(root, raw)
    assert corrected["projection"]["independent"][0]["price_only_cny"] == "800.00"
    assert t["price_only_cny"] == "700.00"


def test_same_day_revision_cannot_backfill_buy(tmp_path):
    root = tmp_path / "book"
    raw = packet(0, "blocked")
    first = submit(root, raw)
    later = packet(0)
    later["captured_at"] = "2025-07-01T21:00:00+08:00"
    revised = submit(root, later)
    assert revised["change"] == "判断变化" and revised["original"] == first["original"]
    assert revised["comparison"]["paths"]["dynamic"]["reserved"] == "0.00"
    assert revised["projection"]["stats"]["breakout_dynamic"]["unavailable"] == 1
    assert "受阻" in revised["weekly_text"]


def test_visible_only_no_invented_days(tmp_path):
    root = tmp_path / "book"
    raw = packet(0)
    raw["paths"]["900002"]["currency"] = "USD"
    first = submit(root, raw)
    assert not first["projection"]["independent"] and first["brief"]["market"]["coverage"] == [1, 2]
    late = packet(1)
    late["paths"]["510300"]["rows"][-1]["known_at"] = "2025-07-02T22:00:00+08:00"
    assert not submit(root, late)["original"]
    late["captured_at"] = "2025-07-02T22:01:00+08:00"
    assert submit(root, late)["original"]
    bad = packet(2)
    bad["paths"]["510300"]["conflicts"] = ["2025-07-03"]
    conflict = submit(root, bad)
    assert "冲突" in conflict["status"] and not conflict["original"]
    bad["paths"] = {}
    bad["gaps"] = {"feed": "offline"}
    rec = submit(root, bad)
    assert "断网" in rec["status"] and not rec["original"]
    holiday = packet(3)
    holiday["captured_at"] = "2025-07-05T20:00:00+08:00"
    assert submit(root, holiday)["status"] == "休市"
    holiday["captured_at"] = "2025-07-11T20:00:00+08:00"
    assert "过期" in submit(root, holiday)["status"]


def test_no_backfilled_exit_and_unknown_prices(tmp_path):
    root = tmp_path / "book"
    for i in range(5):
        raw = packet(i)
        if i == 4:
            raw["paths"]["900003"]["rows"].pop()
        rec = submit(root, raw)
    assert rec["comparison"]["paths"]["dynamic"]["vs_regular"] is None
    assert rec["projection"]["stats"]["breakout_dynamic"]["missing"] == 1
    rec = submit(root, packet(5))
    trade = rec["projection"]["independent"][0]["runs"][0]
    assert not trade["exits"] and "申请" in trade["ledger"][-1]["action"]


def test_public_and_historical_separation(tmp_path):
    raw = packet(0)
    raw["mode"] = "PUBLIC"
    first = submit(tmp_path / "public", raw)
    assert first["mode"] == "PUBLIC_REPLAY" and first["forward"]["verified_days"] == 0
    assert first["original"]["orders"][0]["blocked"]
    assert first["comparison"]["paths"]["dynamic"]["reserved"] == "0.00"
    raw["mode"] = "HISTORICAL"
    raw["basis"] = "ETF_PRICE_ONLY"
    rec = submit(tmp_path / "history", raw)
    assert rec["mode"] == "HISTORICAL" and rec["projection"]["independent"][0]["blocked"]
    assert not rec["forward"]["on_time_public_days"]


def test_current_channel_and_r2_sibling_selection(tmp_path):
    root = tmp_path / "a"
    first = packet(0, count=2)
    first["funds"][1]["family"] = first["funds"][0]["family"]
    first["funds"][0]["terms"].update(cutoff="09:00", until="2025-07-02")
    rec = submit(root, first)
    assert [s["code"] for s in rec["original"]["orders"]] == ["900004"]
    later = packet(1, count=2)
    later["funds"][1]["terms"]["buy_fee"] = None
    rec = submit(root, later)
    assert rec["projection"]["independent"][0]["blocked"]
    assert rec["comparison"]["paths"]["dynamic"]["cash"] == "10000.00"


def test_exit_fee_missing_and_review_restatement(tmp_path):
    for i in range(6):
        raw = packet(i)
        if i == 5:
            raw["funds"][0]["terms"]["sell_fee"] = None
        blocked = submit(tmp_path / "a", raw)
        first = submit(tmp_path / "b", packet(i))
    trade = blocked["projection"]["independent"][0]["runs"][0]
    assert not trade["exits"] and trade["fees"] == "2.00" and trade["exit_blocked"]
    assert "受阻" in blocked["weekly_text"]
    assert first["projection"]["independent"][0]["runs"][0]["exits"][0]["wrong_20"] is None
    old = submit(tmp_path / "b", packet(25))
    assert "退出过早" in old["weekly_text"]
    raw = packet(26)
    raw["paths"]["900003"]["rows"][45]["price"] = "100"
    rev = submit(tmp_path / "b", raw)
    order = rev["projection"]["independent"][0]["runs"][0]["exits"][0]
    assert order["review_on"] == "2025-08-05" and not order["wrong_20"]
    assert old["projection"]["independent"][0]["runs"][0]["exits"][0]["wrong_20"]


def test_no_replay_on_channel_recapture(tmp_path):
    root = tmp_path / "book"
    submit(root, packet(0))
    raw = packet(1)
    raw["funds"][0]["terms"]["known_at"] = "2025-07-02T09:00:00+08:00"
    rec = submit(root, raw)
    assert rec["comparison"]["paths"]["dynamic"]["market"] == "1998.00"


def test_loss_and_no_bonus_principal(tmp_path):
    for i in range(4):
        rec = submit(tmp_path / "a", packet(i, "loss"))
    assert "入场错误" in rec["weekly_text"]
    assert rec["comparison"]["paths"]["dynamic"]["vs_cash"]["net_cny"] == "-608.39"
    assert rec["comparison"]["paths"]["cash"]["equity"] == "10000.00"


def test_refresh_does_not_reissue_or_change_a_frozen_order(tmp_path):
    root = tmp_path / "book"
    rec = submit(root, packet(0))
    refreshed = packet(0)
    refreshed["captured_at"] = "2025-07-01T21:00:00+08:00"
    for p in refreshed["paths"].values():
        for r in p["rows"]:
            r["known_at"] = refreshed["captured_at"]
    assert submit(root, refreshed) == rec


def test_no_quote_needed_to_receive_fixed_sale(tmp_path):
    root = tmp_path / "a"
    for i in range(8):
        raw = packet(i)
        if i > 5:
            raw["paths"]["900003"]["rows"] = raw["paths"]["900003"]["rows"][:26]
        r = submit(root, raw)
    m = r["comparison"]["paths"]
    assert m["dynamic"]["cash"] == "10445.25"
    assert m["dynamic"]["receivable"] == "0.00"
    assert m["staged"]["vs_cash"] is None


def test_incomplete_write_resumes_without_duplicate(tmp_path, monkeypatch):
    from investor_core import satellite_journal

    root = tmp_path / "book"
    first = submit(root, packet(0))
    with monkeypatch.context() as local:

        def fail(*args):
            raise OSError("interrupted")

        local.setattr(satellite_journal, "publish", fail)
        with pytest.raises(OSError):
            submit(root, packet(1))
    recovered = submit(root, packet(1))
    assert recovered["previous"] == first["record"]
    assert recovered["sequence"] == 2 and recovered["account_id"] == first["account_id"]
    assert len(recovered["projection"]["independent"]) == 1


def test_independent_only_no_unapproved_ranking_and_no_unknown_fee(tmp_path):
    raw = packet(0, count=6, priority=False)
    rec = submit(tmp_path / "a", raw)
    assert rec["projection"]["funded"]["dynamic"]["admitted"] == 0
    assert len(rec["projection"]["independent"]) == 6
    raw = packet(0)
    raw["original"]["terms"]["buy_fee"] = None
    assert submit(tmp_path / "b", raw)["comparison"]["paths"]["dynamic"]["vs_regular"] is None


def test_intraday_cannot_see_historical_or_future_directory(tmp_path):
    raw = packet(0)
    raw["directory"]["known_at"] = "2025-07-01T19:00:00+08:00"
    early = submit(tmp_path / "account", raw)
    raw["captured_at"] = "2025-07-01T20:00:00+08:00"
    later = submit(tmp_path / "account", raw)
    assert early["original"] == later["original"] and not later["projection"]["independent"]
    assert (
        later["revision"]["orders"]
        and later["comparison"]["paths"]["dynamic"]["cash"] == "10000.00"
    )


def test_no_history_for_first_late_packet(tmp_path):
    r = submit(tmp_path / "late", packet(61))
    assert not r["projection"]["independent"]
    assert len(r["projection"]["curves"]["cash"]) == 1
    assert r["last_review"]["day"] is None
