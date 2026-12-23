"""S03-R2 independent counterexamples, with fresh daily/weekly processes."""

import json
from pathlib import Path

from s03_sample import packet
from test_satellite_continuous import DAILY, WEEK, cmd, submit


def daily(root, raw):
    source = root.parent / "input.json"
    source.write_text(json.dumps(raw), encoding="utf-8")
    return cmd(root, DAILY, source)


def trade(result):
    return result["projection"]["independent"][0]["runs"][0]


def verify_saved(result):
    assert json.loads(Path(result["record"]).read_text(encoding="utf-8")) == result


def gap_packet(i, restored=False):
    raw = packet(i, "protect")
    if i >= 2:
        raw["paths"]["900003"]["rows"][22]["price"] = "100"
        if restored:
            stamp = "2025-07-10T22:00:00+08:00"
            raw["captured_at"] = raw["sources"]["fixture"]["retrieved_at"] = stamp
            for path in raw["paths"].values():
                path["rows"][21]["known_at"] = stamp
        else:
            for path in raw["paths"].values():
                path["rows"].pop(21)
    return raw


def test_all_sources_missing_session(tmp_path):
    root = tmp_path / "late"
    for i in (0, 2, 3, 4, 5, 6, 7):
        old = daily(root, gap_packet(i))
    raw = gap_packet(7, restored=True)
    new = daily(root, raw)
    verify_saved(old)
    assert old["original"] == new["original"]
    assert daily(root, raw) == new
    assert cmd(root, WEEK)["display_text"] == new["weekly_text"]
    assert old["calendar_gaps"] == ["2025-07-02"], (
        old["comparison"]["paths"]["dynamic"]["cash"],
        new["comparison"]["paths"]["dynamic"]["cash"],
    )
    assert "待核实" in old["display_text"] and "待核实" in old["weekly_text"]
    assert not trade(old)["exits"] and trade(old)["pricing"] is None
    assert old["comparison"]["paths"]["dynamic"]["vs_regular"] is None
    assert old["projection"]["curves"]["dynamic"][-1]["cash"] == "8000.00"
    assert new["missed"] == ["2025-07-02"] and not new["calendar_gaps"]
    assert trade(new)["pricing"] == "2025-07-02" and not trade(new)["exits"]
    assert new["comparison"]["paths"]["dynamic"]["equity"] == "10097.90"
    assert new["projection"]["independent"][0]["id"] == old["projection"]["independent"][0]["id"]


def terms_packet(i, mode):
    raw = packet(i, "protect")
    terms = raw["funds"][0]["terms"]
    if i == 3 or (i > 3 and mode == "paused"):
        terms.update(sell=False, known_at="2025-07-04T09:00:00+08:00")
    elif i >= 4 and mode == "open":
        terms.update(known_at="2025-07-07T09:00:00+08:00")
    return raw


def test_stale_channel_cannot_release_cash(tmp_path):
    root = tmp_path / "stale"
    for i in range(9):
        raw = terms_packet(i, "stale")
        stale = daily(root, raw)
        paused = submit(tmp_path / "paused", terms_packet(i, "paused"))
        opened = submit(tmp_path / "open", terms_packet(i, "open"))
        if i == 3:
            old = stale
    verify_saved(old)
    assert daily(root, raw) == stale
    assert cmd(root, WEEK)["display_text"] == stale["weekly_text"]
    actual = stale["comparison"]["paths"]["dynamic"]
    assert actual["equity"] == paused["comparison"]["paths"]["dynamic"]["equity"] == "9898.10"
    assert actual["vs_regular"]["net_cny"] == "-139.86"
    assert "受阻" in stale["weekly_text"] and "-139.86" in stale["display_text"]
    assert trade(stale)["ledger"] == trade(paused)["ledger"]
    assert trade(stale)["blocked_orders"][0]["terms"]["sell"] is False
    assert not trade(stale)["exits"] and trade(stale)["fees"] == "2.00"
    for row in stale["projection"]["curves"]["dynamic"]:
        assert row["cash"] == "8000.00" and row["receivable"] == "0.00"
    assert trade(opened)["exits"][0]["available"] == "2025-07-10"
    assert opened["comparison"]["paths"]["dynamic"]["equity"] == "10445.25"


def test_confirmed_closure_keeps_locked_chain_on_conflicting_calendar(tmp_path):
    root = tmp_path / "holiday"
    for i in (0, 2, 3, 4, 5, 6, 7):
        raw = gap_packet(i)
        raw["holidays"] = ["2025-07-02"]
        closed = submit(root, raw)
    assert not closed["calendar_gaps"]
    assert trade(closed)["pricing"] == "2025-07-03"
    assert trade(closed)["exits"][0]["available"] == "2025-07-10"
    assert closed["comparison"]["paths"]["dynamic"]["cash"] == "10445.25"
    correction = gap_packet(7, True)
    latest = submit(root, correction)
    assert latest["calendar_conflicts"] == ["2025-07-02"]
    assert "保留原交易链" in latest["weekly_text"]
    assert trade(latest)["ledger"] == trade(closed)["ledger"]
    assert trade(latest)["exits"] == trade(closed)["exits"]
    assert latest["comparison"]["paths"]["dynamic"]["spendable"] == "0.00"
    verify_saved(closed)


def test_resumed_session_only_new_decisions_and_fixed_endpoints(tmp_path):
    root = tmp_path / "resume"
    for i in (0, 2, 3, 4, 5, 6, 7):
        submit(root, gap_packet(i))
    submit(root, gap_packet(7, True))
    for i in (8, 9, 11, 29, 60, 61, 62):
        raw = packet(i)
        raw["paths"]["900003"]["rows"][22]["price"] = "100"
        r = submit(root, raw)
    assert r["projection"]["independent"][0]["control_end"] == "2025-09-23"
    assert trade(r)["horizon_end"] == "2025-09-24"
    order = trade(r)["exits"][0]
    assert order["signal"] == "2025-07-11" and order["pricing"] == "2025-07-14"
    assert order["available"] == "2025-07-16" and order["fixed_review_day"] == "2025-08-11"


def test_no_reinvestment_across_unproven_closure(tmp_path):
    root = tmp_path / "allocation"
    for i in (0, 1, 2, 3, 4, 5, 7, 8):
        raw = packet(i, count=6)
        if i >= 7:
            raw["paths"]["900002"]["rows"][-1]["price"] = str(150 + i)
            for path in raw["paths"].values():
                path["rows"].pop(26)
        result = submit(root, raw)
    assert result["calendar_gaps"] == ["2025-07-09"]
    row = result["projection"]["curves"]["dynamic"][-1]
    assert row["cash"] == row["reserved"] == "0.00" and row["receivable"] == "12226.25"
    assert trade(result)["exits"][0]["available"] is None
    raw = packet(9, count=6)
    raw["paths"]["900002"]["rows"][-1]["price"] = "165"
    resumed = submit(root, raw)
    assert trade(resumed)["exits"][0]["available"] == "2025-07-10"
    rows = resumed["projection"]["curves"]["dynamic"]
    assert rows[7]["reserved"] == "0.00" and rows[9]["reserved"] == "12000.00"


def test_application_time_controls_delay(tmp_path):
    for stamp, pricing in (("09:59", "2025-07-09"), ("10:01", "2025-07-08")):
        for i in range(9):
            raw = packet(i)
            if i == 5:
                raw["funds"][0]["terms"].update(
                    known_at=f"2025-07-08T{stamp}:00+08:00", cutoff="09:00"
                )
            r = submit(tmp_path / stamp.replace(":", ""), raw)
        order = trade(r)["exits"][0]
        assert order["pricing"] == pricing


def test_reopening_must_be_known_by_application(tmp_path):
    for stamp in ("09:59", "10:01"):
        for i in range(9):
            raw = terms_packet(i, "stale")
            if i == 5:
                raw["funds"][0]["terms"].update(known_at=f"2025-07-08T{stamp}:00+08:00")
            r = submit(tmp_path / stamp.replace(":", ""), raw)
        if stamp == "09:59":
            assert trade(r)["exits"][0]["pricing"] == "2025-07-08"
        else:
            assert not trade(r)["exits"] and trade(r)["exit_blocked"]
