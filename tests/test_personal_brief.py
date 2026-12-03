import hashlib
import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from investor_core.personal_advice import record_advice
from investor_core.personal_brief import batch, compare_valuation, daily_summary
from investor_core.personal_diagnosis import decision_review, overlaps


def purchase(code, ref):
    return {
        "code": code,
        "external_order_number": ref,
        "platform_status": "买入成功",
        "requested_cny": "10.00",
        "fee_cny": "0.10",
        "confirmed_amount_cny": "9.90",
        "confirmed_shares": "9.90",
        "nav": "1",
        "nav_date": "2025-01-02",
    }


def test_daily_summary_uses_current_week_only_and_keeps_partial_nav():
    summary = {
        "common": {"day": "2025-01-02", "market_value": "12", "gross_cost": "10", "pnl": "2"},
        "latest": [{"code": "A", "nav": "1.50", "day": "2025-01-03"}],
        "quotes": {},
        "end": "2025-01-03",
        "valuation_comparison": {"note": "same endpoint"},
        "diagnosis": {
            "changes": [],
            "judgement": "prior judgement",
            "totals": {
                "week": ["2024-12-30", "2025-01-05"],
                "additional": "0.00",
                "applied": "10",
                "confirmed": "10",
                "held": "2",
            },
        },
    }
    text = daily_summary(summary, {})
    assert text.index("累计损益") < text.index("prior judgement") < text.index("无需追加")
    assert "2025-01-03" in text
    later = daily_summary(dict(summary, end="2025-01-06"), {})
    assert "核对新一周订单" in later and "无需追加" not in later


def test_prospective_archive_and_channel_limits(tmp_path, monkeypatch, capsys):
    from investor_core.daily_client import main

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    monday = now.date() - timedelta(days=now.weekday())
    week = [monday.isoformat(), (monday + timedelta(days=6)).isoformat()]
    observed = {"source": "sandbox quote", "checked_at": now.isoformat()}
    packet, draft = tmp_path / "packet.json", tmp_path / "decision.json"
    packet.write_text("{}")
    terms = {
        "week": week,
        "budget_cny": 100,
        "comparison_cny": 9,
        "preferred": "cash",
        "reason": "current evidence",
        "tradeoff": "missed upside",
        "reconsider_if": "buyable",
        "orders": dict(observed, week=week, occupied_cny=20, remaining_nasdaq_cny=6),
        "channels": {"016452": dict(observed, available_cny=4, min_cny=1, fee_basis=None)},
        "research": dict(observed, finding="a dated disclosure"),
        "candidates": {"cash": {"cash": 9}, "other": {"016452": 7, "cash": 2}},
        "review_on": week[1],
        "entry_rule": "first eligible NAV for today's application",
        "cash_rule": "nominal cash for both hypothetical alternatives",
    }
    draft.write_text(json.dumps(terms))
    monkeypatch.setattr(
        "sys.argv",
        [
            "investor-assistant",
            "--json",
            "research-brief",
            "--personal",
            str(packet),
            "--record-advice",
            str(draft),
        ],
    )
    main()
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["comparison_start"] == receipt["issued_at"]
    assert receipt["candidate_limits"]["cash"] == []
    assert len(receipt["candidate_limits"]["other"]) == 3
    assert record_advice(packet, draft) == receipt
    terms["channels"]["016452"].update(available_cny=9, fee_basis="0.1%", fee_source="quote")
    terms["orders"]["remaining_nasdaq_cny"] = 9
    draft.write_text(json.dumps(terms))
    updated = record_advice(packet, draft)
    assert updated["record"] != receipt["record"] and not updated["candidate_limits"]["other"]
    assert json.loads(Path(receipt["record"]).read_text("utf-8"))["terms"] == receipt["terms"]
    terms["candidates"]["other"]["cash"] = 0
    draft.write_text(json.dumps(terms))
    with pytest.raises(ValueError, match="same principal"):
        record_advice(packet, draft)
    terms["week"] = [
        (monday - timedelta(days=7)).isoformat(),
        (monday - timedelta(days=1)).isoformat(),
    ]
    draft.write_text(json.dumps(terms))
    with pytest.raises(ValueError, match="past or invalid week"):
        record_advice(packet, draft)


def series(**values):
    return {"observations": [{"date": day, "nav": nav} for day, nav in values.items()]}


def test_last_individual_and_last_shared_dates():
    first, second = purchase("A", "a"), purchase("B", "b")
    quotes = {
        "A": series(**{"2025-01-02": "1", "2025-01-03": "1.1", "2025-01-05": "9"}),
        "B": series(**{"2025-01-02": "1", "2025-01-04": "1.2"}),
    }
    end = date(2025, 1, 4)
    result = batch([first, second, deepcopy(first)], quotes, [], end)
    assert [row["day"] for row in result["latest"]] == ["2025-01-03", "2025-01-04"]
    assert result["common"] == {
        "day": "2025-01-02",
        "market_value": "19.80",
        "gross_cost": "20.00",
        "fee": "0.20",
        "pnl": "-0.20",
        "return_pct": "-1.00",
        "net_cash": "0.00",
    }
    assert batch([first, second], quotes, [], end) == result
    del quotes["B"]
    result = batch([first, second], quotes, [], end)
    assert result["common"] is None and result["latest"][1] is None
    quotes["B"] = series(**{"2025-01-04": "1.2"})
    assert batch([first, second], quotes, [], end)["common"] is None


def test_attributable_cash_and_units_count_once():
    order = purchase("A", "a")
    quotes = {"A": series(**{"2025-01-02": "1", "2025-01-03": "1.2", "2025-01-04": "1.1"})}
    dividend = {
        "event_id": "1",
        "kind": "cash_dividend",
        "order_reference": "a",
        "verified": True,
        "source": "test receipt",
        "date": "2025-01-03",
        "net_cash": "0.30",
        "shares": "0",
    }
    reinvest = dict(dividend, event_id="2", kind="reinvested_dividend", shares="0.1", net_cash="0")
    sell = dict(
        dividend, event_id="3", kind="redemption", date="2025-01-04", net_cash="2.10", shares="2"
    )
    events = [
        sell,
        reinvest,
        dividend,
        dict(dividend),
        dict(dividend, event_id="4", verified=False),
        dict(dividend, event_id="5", order_reference="other"),
        dict(dividend, event_id="6", source=""),
    ]
    assert batch([order], quotes, events, date(2025, 1, 2))["common"]["net_cash"] == "0.00"
    result = batch([order], quotes, events, date(2025, 1, 4))
    assert result["latest"][0]["shares"] == "8.00"
    assert result["common"]["market_value"] == "8.80"
    assert result["common"]["net_cash"] == "2.40" and result["common"]["pnl"] == "1.20"
    assert batch([order], quotes, events, date(2025, 1, 4)) == result
    with pytest.raises(ValueError, match="conflicting"):
        batch([order], quotes, [*events, dict(dividend, net_cash="0.80")], date(2025, 1, 4))
    with pytest.raises(ValueError, match="quantity"):
        batch([order], quotes, [dict(sell, shares="12")], date(2025, 1, 4))


def test_cumulative_change_and_purchase_fee_have_separate_bases():
    earlier = {"common": {"day": "2025-01-02", "pnl": "-0.13", "fee": "0.14"}}
    current = {"common": dict(earlier["common"], day="2025-01-03", pnl="0.00")}
    delta = compare_valuation(current, earlier, True)
    assert delta["pnl_change"] == "0.13" and delta["before_purchase_fee"] == "0.14"
    repeat = compare_valuation(current, current, True)
    assert repeat["pnl_change"] == "0.00" and "没有更新" in repeat["note"]
    corrected = {"common": dict(current["common"], pnl="-0.01")}
    assert "修订" in compare_valuation(corrected, current, True)["note"]
    assert compare_valuation(earlier, current, True)["pnl_change"] is None
    assert compare_valuation(current, earlier, False)["pnl_change"] is None
    assert compare_valuation({"common": None}, earlier, True)["pnl_change"] is None


def test_review_uses_original_advice_and_separates_channel_choice(tmp_path):
    advice = tmp_path / "then.md"
    advice.write_bytes(b"original reason. Original alternative. Available only conditionally.")
    week = ["2025-05-05", "2025-05-11"]
    snapshot = {"week": week, "asof": "2025-05-05"}
    spec = {
        "week": week,
        "file": advice.name,
        "sha256": hashlib.sha256(advice.read_bytes()).hexdigest(),
        "recorded_on": "2025-05-07",
        "excerpts": {
            k: {
                "reason": "original reason",
                "alternative": alternative,
                "comparison_limit": "No contemporaneous fee quote.",
            }
            for k, alternative in (
                ("002340_manual", "Original alternative"),
                ("nasdaq_shared", "Available only conditionally"),
            )
        },
    }
    records = {
        "week": week,
        "recorded_on": "2025-05-06",
        "updated_on": "2025-05-07",
        "held_cny": {"002340_manual": 4, "nasdaq_shared": 5},
        "user_decision": {
            "reason_002340": "adopted",
            "reason_nasdaq": "declined",
            "source": "dated statement",
        },
    }
    order = dict(purchase("016452", "example"), platform_status="交易进行中")
    first, second = decision_review(tmp_path, spec, snapshot, records, [order], date(2025, 5, 7))
    assert first["decision"] == "adopted" and first["applied_cny"] == "0.00"
    assert second["decision"] == "declined" and second["confirmed_cny"] == "0.00"
    assert second["applied_cny"] == "10.00" and second["relative_pnl_cny"] is None
    with pytest.raises(ValueError, match="period"):
        decision_review(tmp_path, spec, snapshot, records, [], date(2025, 5, 6))
    spec["excerpts"]["nasdaq_shared"]["reason"] = "selected afterwards"
    with pytest.raises(ValueError, match="excerpt"):
        decision_review(tmp_path, spec, snapshot, records, [], date(2025, 5, 7))
    advice.write_bytes(b"later replacement")
    with pytest.raises(ValueError, match="checksum"):
        decision_review(tmp_path, spec, snapshot, records, [], date(2025, 5, 7))


def test_conflicting_receipt_or_matching_nav_fails():
    order = purchase("A", "a")
    with pytest.raises(ValueError, match="Missing or conflicting"):
        batch([order, dict(order, fee_cny="2")], {}, [], date(2025, 1, 3))
    with pytest.raises(ValueError, match="disagrees"):
        batch([order], {"A": series(**{"2025-01-02": "2"})}, [], date(2025, 1, 3))


def test_overlap_requires_same_period_and_security_and_preserves_underlying():
    item = {"code": "600001", "name": "样例", "pct_nav": "2.00"}
    fund = {"period": "2025-03-31", "position_source": "ETF", "positions": [item]}
    results = overlaps(
        {
            "A": fund,
            "B": dict(fund, position_source="B"),
            "C": dict(fund, period="2024-12-31"),
            "D": dict(fund, positions=[dict(item, code="00001")]),
        }
    )
    assert len(results) == 1
    assert list(results[0]["holders"]) == ["A", "B"]
    assert results[0]["holders"]["A"]["via"] == "ETF"


def test_manager_table_keeps_unit_nav_and_query_stamp(monkeypatch):
    from investor_core.personal_brief import collect
    from investor_core.research_brief import PublicResearch

    table = """<table><tr><th>日期</th><th>单位净值</th><th>累计净值</th></tr>
    <tr><td>2025-01-03</td><td>1.10</td><td>1.90</td></tr>
    <tr><td>2025-01-05</td><td>2.00</td><td>3.00</td></tr></table>"""
    source = {"url": "https://example.test/nav", "retrieved_at": "2025-01-04"}
    monkeypatch.setattr(PublicResearch, "download", lambda self, url: (table, source))
    result = collect("022463", date(2025, 1, 2), date(2025, 1, 4))
    assert result["observations"] == [{"date": "2025-01-03", "nav": "1.10"}]
    assert result["source"] == source
    monkeypatch.setattr(PublicResearch, "download", lambda self, url: ("", {}))
    monkeypatch.setattr(PublicResearch, "fund", lambda *args: {"sources": [source]})
    assert collect("022463", date(2025, 1, 2), date(2025, 1, 4))["source"] == source


def test_brief_compares_evidence_and_budget_without_double_count(tmp_path):
    from investor_core.personal_diagnosis import diagnose

    report = tmp_path / "report.txt"
    report.write_bytes(b"test disclosure")
    source = {
        "file": report.name,
        "period": "2025-01-01",
        "url": "https://example.test/q",
        "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
    }
    fund = {
        "period": source["period"],
        "sources": [source],
        "position_source": "A",
        "positions": [],
        "action": "持有",
        "evidence": "已披露",
        "cost": "机会成本",
        "trigger": "新季报",
    }
    research = {
        "compiled_on": "2025-01-02",
        "funds": {"A": fund},
        "scope": "单张持仓图",
        "geography": "未知",
        "next_nav": "核净值",
        "next_holdings": "核持仓",
    }
    snapshot = {
        "asof": "2025-01-02",
        "holdings": [
            {
                "code": "A",
                "weight_pct": "20",
                "value_cny": "5",
                "group": "主动混合",
                "role": "卫星",
                "name": "样例",
            }
        ],
    }
    packet = {"snapshot": "snapshot.json", "diagnosis": "thesis.json", "baseline_note": "首次研究"}
    (tmp_path / packet["snapshot"]).write_text(json.dumps(snapshot), encoding="utf8")
    thesis = tmp_path / packet["diagnosis"]
    thesis.write_text(json.dumps(research), encoding="utf8")
    order = dict(
        purchase("A", "a"), submitted_at="2024-12-30", posted_status="平台已确认、尚未生产入账"
    )
    records = {
        "orders": [order, dict(order)],
        "updated_on": "2025-01-02",
        "held_cny": {"002340_manual": 1, "nasdaq_shared": 1},
        "budget_cny": 12,
        "additional_planned_cny": 0,
        "carry_forward_cny": 0,
        "corrections": [],
        "week": ["2024-12-30", "2025-01-05"],
    }
    end = date(2025, 1, 3)
    result = {"end": end.isoformat(), "latest": [], "common": None}
    original = diagnose(tmp_path, packet, records, end, result)
    assert original["totals"]["confirmed"] == original["totals"]["applied"] == "10.00"
    previous = dict(result, diagnosis=original)
    assert diagnose(tmp_path, packet, records, end, result, previous)["changes"] == []
    newer_nav = dict(result, common={"day": end.isoformat(), "pnl": "1.00"})
    unchanged = diagnose(tmp_path, packet, records, end, newer_nav, previous)
    assert unchanged["changes"] == [] and unchanged["next_check"] == research["next_holdings"]

    fund["action"] = "暂缓新增"
    thesis.write_text(json.dumps(research), encoding="utf8")
    changed = diagnose(tmp_path, packet, records, end, result, previous)
    assert len(changed["changes"]) == 1 and changed["funds"]["A"]["action"] == "暂缓新增"
    report.write_bytes(b"changed")
    with pytest.raises(ValueError, match="evidence mismatch"):
        diagnose(tmp_path, packet, records, end, result, previous)


def test_personal_packet_lookup_is_scoped_to_nearest_project(tmp_path, monkeypatch):
    from investor_core.daily_client import personal_packet_path

    root = tmp_path / "project"
    (root / "docs").mkdir(parents=True)
    (root / "docs/LAUNCH_CHECKLIST.md").touch()
    packet = root / ".recovery/personal/daily.json"
    packet.parent.mkdir(parents=True)
    packet.touch()
    monkeypatch.delenv("VALUE_DCA_PERSONAL_PACKET", raising=False)
    monkeypatch.chdir(root / "docs")
    assert personal_packet_path(True) == packet
    alt = tmp_path / "private.json"
    alt.touch()
    monkeypatch.setenv("VALUE_DCA_PERSONAL_PACKET", str(alt))
    assert personal_packet_path(True) == alt
    assert personal_packet_path(packet) == packet
    alt.unlink()
    with pytest.raises(ValueError, match="does not exist"):
        personal_packet_path(True)
    monkeypatch.delenv("VALUE_DCA_PERSONAL_PACKET")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="No private packet"):
        personal_packet_path(True)
