"""S04-R1. Isolated journals, no live provider, no external writes."""

import json
import sys
from datetime import datetime
from decimal import Decimal as D

import pytest
from test_satellite_s04_data import DAY, STAMP, allowed
from test_satellite_s04_store import journal, repeat

from investor_core import daily_client, satellite_journal, shadow_daily
from investor_core.personal_advice import save_once, version_key
from investor_core.satellite_radar import clock
from investor_core.shadow_forward import admit
from investor_core.shadow_store import Local, checkout, index, pack, seed


@pytest.fixture
def advance(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    instant = clock(STAMP)
    monkeypatch.setattr(satellite_journal, "datetime", Clock)

    def step(root, raw, personal=False):
        nonlocal instant
        instant = clock(raw["captured_at"])
        if not root.exists():
            initial = save_once(
                root / "initial.json",
                dict(
                    account="fixture",
                    mode="PUBLIC",
                    policy=satellite_journal.lock_policy(raw, instant),
                    opened_at=STAMP,
                ),
            )
            save_once(index(root) / "pending", dict(initial=version_key(initial)))
            monkeypatch.setattr(satellite_journal, "live", lambda *args: raw)
            if personal:
                monkeypatch.setattr(
                    satellite_journal,
                    "context",
                    lambda *args: {
                        "held": ["000001"],
                        "holdings": [{"code": "000001", "value_cny": "1234"}],
                    },
                )
            return satellite_journal.run(root, DAY, personal=root if personal else None)
        return satellite_journal.run(
            root, instant.date(), approved_packet=raw, portable=True, restored_account="fixture"
        )

    return step


def dividend_packet(i, rolling, events):
    raw = allowed(i)
    raw["shadow_plan"]["regular"]["dates"] = ["2025-07-02"]
    for code, path in raw["paths"].items():
        if code == "900002":
            path["rows"][20]["price"] = "100"
        if code in ("000001", "900003"):
            path["basis"] = "UNIT_NAV"
            nav = 100
            for j, row in enumerate(path["rows"], -20):
                cash = events.get(j, 0)
                nav -= cash
                row.update(price=str(nav), distribution=str(cash))
        if rolling:
            path["rows"] = path["rows"][-21:]
    return raw


@pytest.mark.parametrize("events", [{3: 10}, {3: 10, 6: 9}])
def test_dividend_windows_and_correction(tmp_path, advance, events):
    histories = []
    for rolling in (False, True):
        root = tmp_path / str(rolling)
        for i in range(28):
            result = advance(root, dividend_packet(i, rolling, events))
            if i == 20:
                first = result["forward"]["four_weeks"]["comparison"]
                assert first["end"] == "2025-07-29"
                assert first["paths"]["regular"]["equity"] == "9999.00"
        paths = result["comparison"]["paths"]
        assert paths["regular"]["equity"] == "9999.00"
        assert result["forward"]["four_weeks"]["comparison"] == first
        for style in ("dynamic", "staged"):
            assert paths[style]["equity"] == "9998.00"
        histories.append(result["projection"]["curves"])
        correction = dividend_packet(27, False, events)
        for code in ("000001", "900003"):
            correction["paths"][code]["rows"][23].update(
                distribution="11", known_at=correction["captured_at"]
            )
        revised = advance(root, correction)
        assert (
            revised["forward"]["four_weeks"]["comparison"]["paths"]["regular"]["equity"]
            == "10008.99"
        )
        assert revised["comparison"]["paths"]["dynamic"]["equity"] == "10017.98"
        assert revised["previous"] == result["record"]
        assert advance(root, correction) == revised
    assert histories[0] == histories[1]


@pytest.mark.parametrize("kind", ["personal", "cache", "snapshot", "record", "report", "public"])
def test_seed_entry_privacy(tmp_path, monkeypatch, advance, kind):
    root = tmp_path / "journal"
    nested = {"nested": [{"holdings": [{"value_cny": "1234"}]}]}
    raw = allowed(0)
    if kind == "snapshot":
        raw["metadata"] = nested
    if kind == "record":
        publish = satellite_journal.publish

        def annotate(book, state, result):
            state["meta"] = nested
            publish(book, state, result)

        monkeypatch.setattr(satellite_journal, "publish", annotate)
    if kind == "report":
        report = satellite_journal.report

        def annotate_report(result, state):
            report(result, state)
            result["meta"] = nested

        monkeypatch.setattr(satellite_journal, "report", annotate_report)
    advance(root, raw, personal=kind == "personal")
    if kind == "cache":
        save_once(
            root / "cache" / "extra.json",
            {"source": {"url": "https://quotes.sina.cn/example"}, "raw": json.dumps(nested)},
        )
    if kind != "personal":
        advance(root, allowed(1))
    assert pack(root)
    writes = []

    class Mock:
        def read(self):
            return (writes[-1], '"1"') if writes else None

        def put(self, body, expected):
            writes.append(body)

    monkeypatch.setattr(shadow_daily, "PrivateObject", lambda url: Mock())
    for key in ("CI", "GITHUB_ACTIONS", "INVESTOR_SHADOW_SESSION"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("INVESTOR_SHADOW_STORE", "https://isolated.invalid/object")
    monkeypatch.setenv("INVESTOR_SHADOW_ACCOUNT", "fixture")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "investor-assistant",
            "research-brief",
            "--question",
            shadow_daily.QUESTIONS[4],
            "--seed-shadow-store",
            "--research-state-dir",
            str(root),
        ],
    )
    try:
        daily_client.main()
    except SystemExit as exc:
        assert exc.code == 2 and kind != "public"
    assert len(writes) == int(kind == "public")


@pytest.mark.parametrize("fault", ["tail", "fork"])
def test_no_rollback_or_unindexed_fork(tmp_path, fault):
    root = journal(tmp_path)
    if fault == "tail":
        (index(root) / "00000002.json").unlink()
    else:
        key = json.loads((index(root) / "00000002.json").read_text())["id"]
        rec = json.loads((root / "records" / (key + ".json")).read_text(encoding="utf-8"))
        rec["state"]["branch"] = True
        save_once(root / "records" / (version_key(rec) + ".json"), rec)
    with pytest.raises(ValueError):
        pack(root)
    with pytest.raises(ValueError):
        satellite_journal.open_book(root)


@pytest.mark.parametrize(
    "stamp,valid",
    [("10:01:00", False), ("14:59:59", False), ("15:00:00", True), ("15:30:00", True)],
)
def test_close_evidence(stamp, valid):
    raw = allowed()
    for path in raw["paths"].values():
        path["rows"][-1]["known_at"] = f"2025-07-01T{stamp}+08:00"
    if valid:
        assert admit(raw, clock(STAMP))
    else:
        with pytest.raises(ValueError):
            admit(raw, clock(STAMP))


def test_unfinished_close():
    raw = allowed()
    raw["paths"]["510300"]["rows"][-1]["complete"] = False
    with pytest.raises(ValueError):
        admit(raw, clock(STAMP))


def test_suspension_not_lost(tmp_path, advance):
    root = tmp_path / "study"
    for i in range(6):
        raw = allowed(i)
        if i == 3:
            raw["original"]["terms"].update(buy=False, public_status="暂停申购")
        result = advance(root, raw)
        assert result["forward"]["verified_days"] == i
        if i == 3:
            checks = result["forward"]["admission"]
            assert checks["market"] and not checks["regular_due"]
            assert checks["regular_block"] and not checks["satellite_blocks"]["900003"]
    assert result["missed"] == []
    assert result["comparison"]["paths"]["regular"]["reserved"] == "1000.00"


def test_missing_instrument_does_not_erase_market(tmp_path, advance):
    root = tmp_path / "study"
    for i in range(7):
        raw = allowed(i)
        if i == 6:
            raw["paths"]["000001"]["rows"].pop()
        result = advance(root, raw)
    assert result["forward"]["verified_days"] == 5
    assert result["original"]["day"] == result["valuation"]
    assert result["valuation"] in result["forward"]["pending_valuation"]
    assert result["comparison"]["paths"]["regular"]["equity"] is None
    assert result["comparison"]["paths"]["dynamic"]["vs_regular"] is None
    assert D(result["comparison"]["paths"]["dynamic"]["equity"]) > 0


def test_pending_after_record_before_index_survives(tmp_path, monkeypatch):
    from s03_sample import packet
    from test_satellite_continuous import submit

    root = tmp_path / "pending"

    def interrupt(dest, data):
        if dest.name == "00000001.json":
            raise InterruptedError
        return save_once(dest, data)

    with monkeypatch.context() as m:
        m.setattr(satellite_journal, "save_once", interrupt)
        with pytest.raises(InterruptedError):
            submit(root, packet(0))
    store = Local(tmp_path / "objects.sqlite")
    seed(store, root)
    with checkout(store) as book:
        first = repeat(book, 0)
    with checkout(store) as book:
        assert repeat(book, 0) == first
        assert repeat(book, 1)["sequence"] == 2


@pytest.mark.parametrize("cause", ["suspended", "missing_close", "missed"])
def test_no_retroactive_regular_order(tmp_path, advance, cause):
    root = tmp_path / "study"
    for i in range(8):
        raw = allowed(i)
        if i == 5:
            if cause == "missed":
                continue
            if cause == "suspended":
                raw["original"]["terms"]["buy"] = False
            else:
                raw["paths"]["000001"]["rows"][-1]["known_at"] = (
                    raw["captured_at"][:10] + "T14:59:59+08:00"
                )
        result = advance(root, raw)
    regular = result["comparison"]["paths"]["regular"]
    assert regular["equity"] == "10000.00" and regular["fees"] == "0.00"
    assert result["forward"]["verified_days"] == (6 if cause == "missed" else 7)


def test_closed_market_cannot_be_overridden_by_capture_time():
    raw = allowed(0)
    raw["captured_at"] = "2026-10-01T18:00:00+08:00"
    for path in raw["paths"].values():
        path["rows"][-1].update(day="2026-10-01", known_at=raw["captured_at"])
    with pytest.raises(ValueError, match="真实证据"):
        admit(raw, clock(raw["captured_at"]))
