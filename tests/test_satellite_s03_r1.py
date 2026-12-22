"""S03-R1 independent review counterexamples, with isolated journal roots."""

import json
from pathlib import Path

import pytest
from s03_sample import packet
from test_satellite_continuous import WEEK, cmd, submit


def run_of(result, style=0):
    return result["projection"]["independent"][0]["runs"][style]


def test_late_calendar(tmp_path):
    for i in (0, 2, 3, 4, 5, 6, 7, 8, 60, 61, 62):
        raw = packet(i)
        baseline = submit(tmp_path / "full", raw)
        if i == 2:
            raw["paths"]["510300"]["rows"].pop(21)
        result = submit(tmp_path / "late", raw)
        if i == 2:
            old = result
        if i == 8:
            for name, path in result["comparison"]["paths"].items():
                expected = baseline["comparison"]["paths"][name]
                assert path["equity"] == expected["equity"]
                assert path.get("vs_regular") == expected.get("vs_regular")
            assert run_of(result)["ledger"] == run_of(baseline)["ledger"]
            assert run_of(result)["account_end"] == "10445.25"
            assert (
                result["projection"]["independent"][0]["id"]
                == old["projection"]["independent"][0]["id"]
            )
            assert result["comparison"]["paths"]["dynamic"]["vs_regular"]["net_cny"] == "407.29"
    assert old["comparison"]["paths"]["dynamic"]["vs_regular"] is None
    assert "冲突" in old["display_text"]
    assert json.loads(Path(old["record"]).read_text(encoding="utf-8")) == old
    assert result["missed"] == baseline["missed"] and "2025-07-02" in result["missed"]
    assert result["projection"]["independent"][0]["control_end"] == "2025-09-23"
    assert run_of(result)["horizon_end"] == "2025-09-24"
    assert run_of(result)["exits"] == run_of(baseline)["exits"]


def test_exit_cutoff(tmp_path):
    for i in range(9):
        raw = packet(i)
        if i >= 4:
            raw["funds"][0]["terms"].update(cutoff="09:00", known_at="2025-07-07T09:00:00+08:00")
        r = submit(tmp_path / "exit", raw)
    assert r["comparison"]["paths"]["dynamic"]["equity"] == "10186.81"
    for style in (0, 1):
        sale = run_of(r, style)["exits"][0]
        assert sale["pricing"] == "2025-07-09" and sale["available"] == "2025-07-11"
    rows = r["projection"]["curves"]["dynamic"]
    assert rows[7]["cash"] == "8000.00" and rows[8]["cash"] == "10186.81"


def test_known_correction(tmp_path):
    for i in range(6):
        raw = packet(i)
        if i >= 4:
            raw["paths"]["900003"]["rows"][23].update(
                price="120", known_at="2025-07-07T16:30:00+08:00"
            )
        r = submit(tmp_path / "before", raw)
    assert not run_of(r)["exits"]
    assert "申请" not in run_of(r)["ledger"][4]["action"]
    assert (
        run_of(r)["ledger"][3]["equity"]
        == r["projection"]["curves"]["dynamic"][3]["equity"]
        == "10397.60"
    )


def test_correction_after_decision(tmp_path):
    root = tmp_path / "after"
    for i in range(5):
        raw = packet(i)
        if i >= 3:
            raw["paths"]["900003"]["rows"].pop(23)
        old = submit(root, raw)
    raw = packet(4)
    raw["captured_at"] = raw["paths"]["900003"]["rows"][23]["known_at"] = (
        "2025-07-07T22:00:00+08:00"
    )
    revised = submit(root, raw)
    assert revised["original"] == old["original"]
    assert "申请" not in run_of(revised)["ledger"][-1]["action"]
    later = submit(root, packet(5))
    assert not run_of(later)["exits"] and "申请" in run_of(later)["ledger"][-1]["action"]


@pytest.mark.parametrize("code", ["900003", "000001"])
def test_price_only_and_recovery(tmp_path, code):
    root = tmp_path / "basis"
    for i in (*range(9), 61):
        raw = packet(i, "double")
        raw["funds"][0]["venue"] = "ETF"
        raw["funds"][0]["terms"].update(pricing="EXCHANGE_CLOSE", premium="0.002")
        raw["paths"][code]["basis"] = "ETF_PRICE_ONLY" if i else "TOTAL_RETURN"
        r = submit(root, raw)
    p = r["comparison"]["paths"]
    assert p["dynamic"]["vs_regular"] is None
    assert "口径" in r["display_text"] and "口径" in r["weekly_text"]
    if code == "900003":
        assert p["dynamic"]["equity"] is None and run_of(r)["net_cny"] is None
        assert r["projection"]["independent"][0]["price_only_cny"] is not None
        for stat in (r["projection"]["stats"], r["projection"]["funded"]["dynamic"]["by_entry"]):
            assert stat["breakout_dynamic"]["n"] == 0
            assert stat["breakout_dynamic"]["double_pct"] is None
    else:
        assert p["regular"]["equity"] is None and p["dynamic"]["equity"] == "12174.82"
    assert submit(root, raw) == r
    assert cmd(root, WEEK)["display_text"] == r["weekly_text"]
    raw["paths"][code]["basis"] = "TOTAL_RETURN"
    restored = submit(root, raw)
    assert restored["comparison"]["paths"]["dynamic"]["vs_regular"] is not None
    assert submit(root, raw) == restored
    assert json.loads(Path(r["record"]).read_text(encoding="utf-8")) == r


def test_confirmed_holiday_not_missing(tmp_path):
    root = tmp_path / "closed"
    submit(root, packet(0))
    raw = packet(2)
    raw["paths"]["510300"]["rows"].pop(21)
    raw["holidays"] = ["2025-07-02"]
    rec = submit(root, raw)
    assert not rec["calendar_gaps"] and not rec["missed"]
    assert run_of(rec)["pricing"] == "2025-07-03"


def test_application_locks_fee_confirmation_and_settlement(tmp_path):
    for i in range(10):
        raw = packet(i)
        if i >= 5:
            raw["funds"][0]["terms"].update(
                known_at="2025-07-08T09:30:00+08:00",
                cutoff="09:00",
                confirm=2,
            )
        if i >= 6:
            raw["funds"][0]["terms"].update(
                known_at="2025-07-09T09:00:00+08:00",
                confirm=0,
                settle=0,
                sell_fee="0",
            )
        r = submit(tmp_path / "clock", raw)
    order = run_of(r)["exits"][0]
    assert order["application"] == "2025-07-08"
    assert order["pricing"] == "2025-07-09" and order["confirmation"] == "2025-07-11"
    assert order["available"] == "2025-07-14" and order["net"] == "2186.81"
    assert r["projection"]["curves"]["dynamic"][8]["cash"] == "8000.00"


def test_expired_delayed_redemption(tmp_path):
    for i in range(7):
        raw = packet(i)
        if i in (4, 5):
            raw["funds"][0]["terms"].update(
                known_at="2025-07-07T09:00:00+08:00",
                cutoff="09:00",
                until="2025-07-08",
            )
        r = submit(tmp_path / "blocked", raw)
    assert not run_of(r)["exits"] and run_of(r)["fees"] == "2.00"
    assert run_of(r)["blocked_orders"][0]["day"] == "2025-07-09"
    assert r["comparison"]["paths"]["dynamic"]["receivable"] == "0.00"


def test_deadline_uses_updated_lag(tmp_path):
    for i in (0, 1, 2, 58, 59, 60, 61):
        raw = packet(i, "double")
        if i >= 58:
            raw["funds"][0]["terms"].update(
                cutoff="09:00", known_at=raw["captured_at"][:10] + "T09:00:00+08:00"
            )
        rec = submit(tmp_path / "horizon", raw)
    order = run_of(rec)["exits"][0]
    assert order["reason"] == "期限" and order["signal"] == "2025-09-22"
    assert order["pricing"] == "2025-09-24"


def test_corrected_peak_does_not_cancel_existing_sale(tmp_path):
    root = tmp_path / "kept"
    for i in range(5):
        old = submit(root, packet(i))
    for i in (4, 5):
        raw = packet(i)
        raw["paths"]["900003"]["rows"][23].update(price="120", known_at="2025-07-07T18:01:00+08:00")
        if i == 4:
            raw["captured_at"] = "2025-07-07T19:00:00+08:00"
        r = submit(root, raw)
        assert run_of(r)["ledger"][4]["action"] == run_of(old)["ledger"][4]["action"]
    assert run_of(r)["exits"][0]["signal"] == "2025-07-07"


def test_price_only_after_purchase_preserves_fill_and_does_not_create_exit(tmp_path):
    root = tmp_path / "held"
    for i in range(4):
        first = submit(root, packet(i))
    raw = packet(4)
    raw["paths"]["900003"]["basis"] = "ETF_PRICE_ONLY"
    partial = submit(root, raw)
    assert run_of(partial)["ledger"][1] == run_of(first)["ledger"][1]
    assert partial["comparison"]["paths"]["dynamic"]["equity"] is None
    restored = submit(root, packet(4))
    assert restored["comparison"]["paths"]["dynamic"]["equity"] == "10517.48"
    assert "申请" not in run_of(restored)["ledger"][-1]["action"]
    assert not run_of(submit(root, packet(5)))["exits"]


def test_late_session_during_settlement_and_review(tmp_path):
    root = tmp_path / "calendar"
    for i in range(6):
        submit(root, packet(i))
    raw = packet(61)
    raw["paths"]["510300"]["rows"].pop(26)
    partial = submit(root, raw)
    trade = run_of(partial)
    assert trade["exits"][0]["available"] is None
    assert trade["exits"][0]["fixed_review_day"] is None
    assert not trade["horizon_complete"]
    assert partial["comparison"]["paths"]["dynamic"]["equity"] is None
    restored = submit(root, packet(62))
    order = run_of(restored)["exits"][0]
    assert order["available"] == "2025-07-10" and order["fixed_review_day"] == "2025-08-05"
    assert run_of(restored)["horizon_end"] == "2025-09-24"
