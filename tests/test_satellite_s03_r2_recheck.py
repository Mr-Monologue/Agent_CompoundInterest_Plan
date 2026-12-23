"""Same evidence at the next decision must give the same execution."""

import pytest
from s03_sample import packet
from test_satellite_continuous import WEEK, cmd, submit
from test_satellite_s03_r2 import daily, trade, verify_saved


def revision(i, sell):
    raw = packet(i, "protect")
    day = raw["captured_at"][:10]
    raw["captured_at"] = raw["sources"]["fixture"]["retrieved_at"] = day + "T22:00:00+08:00"
    raw["funds"][0]["terms"].update(sell=sell, known_at=day + "T21:30:00+08:00")
    return raw


@pytest.mark.parametrize("sell", [False, True], ids=["suspend", "reopen"])
def test_same_evening_facts(tmp_path, sell):
    roots = (tmp_path / "once", tmp_path / "twice")
    for i in range(9):
        raw = packet(i, "protect")
        if i == 3:
            if sell:
                raw["funds"][0]["terms"].update(sell=False, known_at="2025-07-04T09:00:00+08:00")
            first = daily(roots[1], raw)
            raw = revision(i, sell)
        a, b = (daily(root, raw) for root in roots)
        assert a["evidence_id"] == b["evidence_id"]
        if i == 3:
            assert b["original"] == first["original"]
            assert b["projection"] == first["projection"]
            assert daily(roots[1], raw) == b
            evening = b
    for root, result in zip(roots, (a, b), strict=True):
        assert daily(root, raw) == result
        assert cmd(root, WEEK)["display_text"] == result["weekly_text"]
    verify_saved(first)
    verify_saved(evening)
    x, y = (result["comparison"]["paths"]["dynamic"] for result in (a, b))
    assert x["equity"] == y["equity"] == ("10445.25" if sell else "9898.10")
    assert x["vs_regular"] == y["vs_regular"]
    assert x["vs_regular"]["net_cny"] == ("407.29" if sell else "-139.86")
    assert a["projection"]["independent"][0]["runs"] == b["projection"]["independent"][0]["runs"]
    assert trade(b)["fees"] == ("14.29" if sell else "2.00")
    for style in ("dynamic", "staged"):
        for left, right in zip(
            a["projection"]["curves"][style], b["projection"]["curves"][style], strict=True
        ):
            for field in ("cash", "reserved", "receivable", "fees", "market", "equity"):
                assert left[field] == right[field]


@pytest.mark.parametrize("stamp,accepted", [("09:59", True), ("10:00", True), ("10:01", False)])
def test_signal_evening_suspension_then_application(tmp_path, stamp, accepted):
    root = tmp_path / "application"
    for i in range(5):
        before = submit(root, packet(i))
    after = submit(root, revision(4, False))
    assert before["projection"] == after["projection"]
    assert "申请" in trade(after)["ledger"][-1]["action"]
    raw = packet(5)
    raw["funds"][0]["terms"].update(known_at=f"2025-07-08T{stamp}:00+08:00")
    submitted = submit(root, raw)
    assert bool(trade(submitted)["exits"]) is accepted
    assert trade(submitted)["exit_blocked"] is not accepted
    verify_saved(before)


def test_after_pricing_does_not_rewrite_settlement(tmp_path):
    root = tmp_path / "settlement"
    for i in range(6):
        first = submit(root, packet(i))
    after = revision(5, False)
    after["funds"][0]["terms"].update(sell_fee="0.25", settle=9)
    revised = submit(root, after)
    assert revised["original"] == first["original"]
    assert revised["projection"] == first["projection"]
    for i in (6, 7, 8):
        result = submit(root, packet(i))
    order = trade(result)["exits"][0]
    assert order["available"] == "2025-07-10" and order["fee"] == "12.29"
    assert result["comparison"]["paths"]["dynamic"]["cash"] == "10445.25"
    assert trade(result)["ledger"][:6] == trade(first)["ledger"]
    verify_saved(first)


def test_stale_recapture_after_evening_update(tmp_path):
    root = tmp_path / "versions"
    for i in range(4):
        submit(root, packet(i))
    update = submit(root, revision(3, False))
    raw = packet(3)
    raw["captured_at"] = raw["sources"]["fixture"]["retrieved_at"] = "2025-07-04T23:00:00+08:00"
    submit(root, raw)
    for i in range(4, 9):
        result = submit(root, packet(i))
    assert not trade(result)["exits"]
    assert trade(result)["blocked_orders"][0]["terms"]["known_at"] == "2025-07-04T21:30:00+08:00"
    verify_saved(update)
