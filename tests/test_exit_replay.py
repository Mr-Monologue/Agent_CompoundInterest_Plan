import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import httpx
import pytest

from investor_core.daily_client import main
from investor_core.exit_replay import DIV, NAV, collect, history, render, replay
from investor_core.personal_brief import Json
from investor_core.research_brief import PublicResearch

START = date(2024, 1, 1)


def path(*prices: int) -> dict[date, D]:
    return {START + timedelta(days=i): D(v) for i, v in enumerate(prices)}


def by_mode(report: Json) -> Json:
    return {r["mode"]: r for r in report["scenarios"]}


def test_trigger_is_prefix_stable_and_execution_can_gap() -> None:
    short = by_mode(replay(path(100, 120, 150, 138)))
    assert short["dynamic"]["status"] == "PENDING"
    assert short["dynamic"]["signal"]["floor_cny"] == "13800.00"
    assert short["protect"]["status"] == "ARMED"
    assert short["protect"]["floor_cny"] == "13000.00"
    full = by_mode(replay(path(100, 120, 150, 138, 90, 190, 200, 210), fee=D(".01")))
    row = full["dynamic"]
    assert row["signal"] == short["dynamic"]["signal"]
    assert row["exit_date"] == "2024-01-05"
    assert row["end_cny"] == "8910.00"
    assert row["peak_profit_retained_pct"] == "-21.80"
    assert row["max_drawdown_pct"] == "40.60"
    assert full["protect"]["exit_date"] == "2024-01-08"
    assert full["hold"]["end_cny"] == "21000.00"
    assert full["fixed"]["exit_date"] == "2024-01-03"
    assert full["combined"]["signal"]["reasons"] == ["dynamic"]
    assert all(r["status"] == "PENDING" for r in row["review"])


def test_protection_can_trigger_first_and_no_loss_triggers_before_arm() -> None:
    result = by_mode(replay(path(100, 95, 119, 70, 120, 112, 115, 115)))
    assert result["protect"]["signal"]["date"] == "2024-01-06"
    assert result["combined"]["signal"]["reasons"] == ["protect"]
    assert result["dynamic"]["signal"] is None
    assert result["combined"]["end_cny"] == "11500.00"
    assert by_mode(replay(path(100, 110, 85)))["combined"]["status"] == "HOLD"


def test_reference_and_common_endpoints() -> None:
    values = path(100, 130, 80, 160, *([110] * 28), *([150] * 60))
    report = replay(values, reference=date(2024, 1, 2))
    row = by_mode(report)["reference"]
    assert row["review"][0] == {
        "days": 30,
        "date": "2024-02-01",
        "status": "OBSERVED",
        "vs_hold_cny": "2000.00",
        "avoided_loss_cny": "5000.00",
        "missed_gain_cny": "3000.00",
    }
    assert row["review"][1]["vs_hold_cny"] == "-2000.00"
    assert row["review"][2]["status"] == "PENDING"
    assert "窗口未满" in render(report)
    with pytest.raises(ValueError):
        replay(values, reference=START)


@pytest.mark.parametrize(
    "key,value",
    [("capital", "0"), ("arm", "NaN"), ("trail", "1"), ("fee", "-0.1"), ("retain", "Infinity")],
)
def test_reject_invalid(key: str, value: str) -> None:
    with pytest.raises(ValueError):
        replay(path(100, 120), **{key: D(value)})


def packet() -> Json:
    data = [
        {
            "x": int(datetime(2024, 1, d, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000),
            "y": v,
        }
        for d, v in [(1, 1), (2, 0.9), (3, 0.99)]
    ]
    pages = {
        NAV: 'var fS_code="001532";var Data_netWorthTrend=' + json.dumps(data) + ";",
        DIV: """<title>基金(001532)</title><table class="cfxq"><tr>
        <th>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th>分红发放日</th>
        </tr><tr><td>2024</td><td>2024-01-01</td><td>2024-01-02</td>
        <td>每10份派现金1元</td><td>2024-01-03</td></tr></table>暂无拆分信息""",
    }
    return collect(
        PublicResearch(
            httpx.MockTransport(lambda req: httpx.Response(200, text=pages[str(req.url)]))
        )
    )


def test_adjust_and_validate_evidence() -> None:
    raw = packet()
    end = date(2024, 1, 3)
    data = history(raw, START, end)
    assert by_mode(replay(data))["hold"]["end_cny"] == "11000.00"
    with pytest.raises(ValueError, match="起止日"):
        history(raw, START, date(2024, 1, 4))
    raw["div"]["text"] = ""
    with pytest.raises(ValueError, match="摘要"):
        history(raw, START, end)


def test_offline_command(tmp_path, monkeypatch, capsys) -> None:
    snapshot = tmp_path / "data.json"
    snapshot.write_text(json.dumps(packet()))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "investor-assistant",
            "--json",
            "exit-replay",
            "--snapshot",
            str(snapshot),
            "--start",
            "2024-01-01",
            "--end",
            "2024-01-03",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["simulation_only"] and result["code"] == "001532"
    assert len(result["sources"]) == 2


def test_floor_tightens_and_both_reasons_are_preserved() -> None:
    armed = by_mode(replay(path(100, 120, 180, 170)))
    assert armed["dynamic"]["floor_cny"] == "16800.00"
    both = by_mode(replay(path(100, 120, 180, 110, 115)))["combined"]
    assert both["signal"]["reasons"] == ["dynamic", "protect"]
    assert both["exit_date"] == "2024-01-05"


def test_exact_share_and_source_required() -> None:
    raw = packet()
    raw["code"] = "001533"
    with pytest.raises(ValueError, match="001532"):
        history(raw, START, date(2024, 1, 3))
    raw = packet()
    raw["nav"]["source"]["url"] = DIV
    with pytest.raises(ValueError, match="来源"):
        history(raw, START, date(2024, 1, 3))


def test_no_inference_for_missing_review_endpoint() -> None:
    values = path(100, 130, 120)
    values[START + timedelta(days=50)] = D(160)
    review = by_mode(replay(values, reference=date(2024, 1, 2)))["reference"]["review"]
    assert review[0] == {"days": 30, "status": "UNKNOWN"}
    assert review[1] == {"days": 90, "status": "PENDING"}
