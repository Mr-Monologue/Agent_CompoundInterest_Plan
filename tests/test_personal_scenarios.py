"""Counterexamples for historical research, not financial account data."""

import json
import sys

import pytest

from investor_core.daily_client import main


def test_cross_sectional_discovery_reversal_and_incomplete_peer(tmp_path, monkeypatch, capsys):
    packet = tmp_path / "daily.json"
    packet.write_text('{"monthly_study":"panel.json"}')
    panel = {
        "basis": "reinvested_monthly_pct",
        "observed_on": "2025-02-02",
        "source": "fixture",
        "replace": "active",
        "weights_pct": {"active": "50", "fixed": "50"},
        "candidates": ["challenger", "incomplete", "challenger"],
        "returns_pct": {
            f"2024-{month:02d}": {
                "active": 0,
                "challenger": 40 if month == 1 else -2,
                "fixed": 0,
            }
            for month in range(1, 13)
        },
    }
    panel["returns_pct"]["2025-01"] = {"active": 0, "challenger": -2, "fixed": 0}
    path = tmp_path / "panel.json"

    def run(*extra):
        path.write_text(json.dumps(panel))
        args = [
            "investor-assistant",
            "--json",
            "research-brief",
            "--personal",
            str(packet),
            "--question",
            "候选对比",
            "--end",
            "2025-02-12",
            *extra,
        ]
        monkeypatch.setattr(sys, "argv", args)
        main()
        return json.loads(capsys.readouterr().out)

    result = run()
    assert "incomplete" in result["gaps"]
    (lead,) = result["discoveries"]
    assert lead["metrics"]["peak_on"] == "2024-01"
    assert lead["metrics"]["recovered_on"] is None
    assert lead["tests"]["rolling_12m_wins"] == 1 and lead["tests"]["windows"] == 2
    assert lead["tests"]["sensitive_months"] == {"2024-01": "-11.36"}
    assert lead["tests"]["cumulative_gap_pp"] == "6.37"
    assert result["original"]["drawdown_pct"] == "0.00"
    previous = tmp_path / "last.json"
    previous.write_text(json.dumps(result))
    panel["observed_on"] = "2025-02-11"
    assert run("--previous", str(previous))["discoveries"][0]["state"] == "已见"
    panel["returns_pct"]["2024-01"]["challenger"] = -2
    falling = run("--previous", str(previous))["discoveries"][0]
    assert falling["state"] == "新证据"
    assert falling["metrics"]["peak_on"] == "期初"
    assert falling["metrics"]["recovered_on"] is None
    panel["shift_pct"] = 51
    with pytest.raises(SystemExit):
        run()
    del panel["shift_pct"]
    del panel["returns_pct"]["2024-06"]
    with pytest.raises(SystemExit):
        run()


def test_two_missing_endpoints_are_not_performance(tmp_path, monkeypatch, capsys):
    from investor_core import personal_discovery

    packet = tmp_path / "daily.json"
    packet.write_text('{"snapshot":"snapshot.json"}')
    (tmp_path / "snapshot.json").write_text('{"asof":"2025-01-01","holdings":[{"code":"999001"}]}')

    def fake(code, start, end, prior):
        if code == "999002":
            raise OSError("offline")
        return {
            "code": code,
            "source": {"url": "fixture"},
            "observations": [{"date": "2025-01-03", "nav": "1"}],
        }

    monkeypatch.setattr(personal_discovery, "current_quotes", fake)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "investor-assistant",
            "--json",
            "research-brief",
            "--personal",
            str(packet),
            "--question",
            "发现风险",
            "--fund",
            "999002",
            "--compare-to",
            "999001",
            "--end",
            "2025-01-11",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert not result["discoveries"] and not result["screen"]
    assert set(result["gaps"]) == {"999001", "999002"}
    assert result["window"] == ["2025-01-03", "2025-01-10"]
