"""Regressions for public restrictions, timing and incomplete common endpoints."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from investor_core.personal_advice import record_advice, sales_blocks, version_key
from investor_core.personal_brief import load
from investor_core.personal_daily import application_snapshot, remaining
from investor_core.personal_weekly import alternatives, impact


def test_multi_market_impact_does_not_backfill_or_mix_end_dates():
    held = [{"code": "a", "value_cny": "75"}, {"code": "b", "value_cny": "25"}]
    first = {"date": "2026-12-11", "nav": 1}
    late = {"date": "2026-12-17", "nav": "1.2"}
    fri = {"date": "2026-12-18", "nav": "0.9"}
    raw = {
        "nav": {"a": {"observations": [first, late, fri]}, "b": {"observations": [first, late]}},
        "div": {
            "a": {"events": [{"ex_date": fri["date"], "cash_per_unit": "0.1"}]},
            "b": {"events": []},
        },
    }
    report = impact(held, raw, fri["date"])
    assert report["week"]["missing"] == ["b"]
    assert report["week"]["covered_return_pct"] == "0.00"
    assert report["week"]["coverage_pct"] == "75.00"
    assert report["common"]["through"] == late["date"]
    assert report["common"]["covered_return_pct"] == "20.00"
    del raw["div"]["b"]
    assert impact(held, raw, fri["date"])["common"] is None


@pytest.mark.parametrize("state", ["暂停申购", None, "封闭期", "冲突"])
def test_never_move_a_blocked_leg_to_equity_or_revive_old_advice(state):
    week = {"week": ["2026-12-14", "2026-12-20"], "remaining": "200.00", "conflict": False}
    advice = {
        "version": "a",
        "week": week["week"],
        "comparison_cny": 200,
        "allocations": {"old": {"000032": 40, "022463": 90, "cash": 70}},
        "preferred": "old",
        "decisions": {},
        "actual": {"orders": []},
    }
    result = {"application_week": week, "advice_execution": [advice]}
    facts = {"status": {"000032": state, "022463": "开放申购"}}
    if state == "冲突":
        facts.update(status={"000032": "开放申购", "022463": "开放申购"}, conflicts=["000032"])
    choices = alternatives(result, facts)
    assert choices["conditional"] == {"022463": 90, "cash": "110.00"}
    assert choices["cash_only"] == {"cash": "200.00"}
    assert "000032" in choices["excluded"]
    week["remaining"] = "150.00"
    assert not alternatives(result, facts)
    week["remaining"] = "200.00"
    advice["decisions"]["example"] = {}
    assert not alternatives(result, facts)


def test_limited_sales_do_not_imply_personal_availability():
    terms = {"申购起点": "10.00元", "日累计申购限额": "0.001万元"}
    facts = {"status": {"111111": "限大额"}, "terms": {"111111": terms}}
    assert sales_blocks(facts, {"111111": 9})
    assert not sales_blocks(facts, {"111111": 10})
    assert sales_blocks(facts, {"111111": 11})
    terms["日累计申购限额"] = None
    assert sales_blocks(facts, {"111111": 10})


def test_weekend_platform_submission_is_charged_once(tmp_path):
    order = {
        "external_order_number": "sample",
        "code": "111111",
        "requested_cny": "90",
        "platform_status": "已确认",
        "submitted_at": "2026-12-20T15:59:00+00:00",
    }
    for monday, expected in [(date(2026, 12, 14), "110.00"), (date(2026, 12, 21), "200.00")]:
        packet = {"regular_weekly_budget_cny": 200, "application_weeks": {str(monday): "week.json"}}
        facts = {
            "week": [str(monday), str(monday + timedelta(days=6))],
            "scheduled_cny": 0,
            "checked_at": "2026-12-22T09:00:00+08:00",
            "complete": True,
            "source": "receipt",
            "orders": [order, order],
        }
        if monday.day == 14:
            facts["checked_at"] = "2026-12-20T23:59:59+08:00"
        write(tmp_path / "week.json", facts)
        row = application_snapshot(tmp_path, packet, monday + timedelta(days=6), {})
        remaining(row, {}, [])
        assert row["remaining"] == expected and row["carry"] == "0.00"


def write(path, obj):
    import json

    path.write_text(json.dumps(obj), encoding="utf-8")
    return path


def test_record_rejects_suspended_product_even_when_old_personal_quote_exists(tmp_path):
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    monday = now.date() - timedelta(days=now.weekday())
    week = [str(monday), str(monday + timedelta(days=6))]
    check = {"checked_at": now.isoformat(), "source": "fixture"}
    obs = {
        "window": [week[0], str(now.date())],
        "paths": {},
        "facts": {"status": {"000032": "暂停申购"}},
    }
    packet = write(tmp_path / "daily.json", {"discovery": "opportunity.json"})
    terms = {
        "week": week,
        "review_on": week[1],
        "comparison_cny": 100,
        "budget_cny": 100,
        "orders": dict(check, week=week, occupied_cny=0),
        "research": dict(check, finding="test", observation=obs, observation_id=version_key(obs)),
        "channels": {"000032": dict(check, available_cny=100, min_cny=1, fee_basis=None)},
        "preferred": "old",
        "reason": "test",
        "tradeoff": "test",
        "reconsider_if": "test",
        "entry_rule": "test",
        "cash_rule": "test",
        "candidates": {"old": {"000032": 40, "cash": 60}, "hold": {"cash": 100}},
    }
    with pytest.raises(ValueError, match="暂停申购"):
        record_advice(packet, write(tmp_path / "proposal.json", terms))
    assert not (tmp_path / "advice-history").exists()
    assert load(packet) == {"discovery": "opportunity.json"}
