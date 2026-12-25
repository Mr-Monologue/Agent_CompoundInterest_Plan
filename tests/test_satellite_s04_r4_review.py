"""Independent R4 follow-up cases, with no network or personal inputs."""

from datetime import date

import pytest
from test_satellite_s04_r1 import advance as advance
from test_satellite_s04_r4 import Memory, excerpt, packet, setup, snapshot

from investor_core import satellite_journal as journal
from investor_core.shadow_quality import calendar
from investor_core.shadow_store import checkout, pack, seed


@pytest.mark.parametrize("increment", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "calendar",
        "calendar_tampered",
        "duplicate",
        "future",
        "late",
        "missing",
        "null",
        "offset",
        "quarter",
        "basis",
        "code",
        "wrong_calendar",
        "funds",
        "name",
        "series_status",
        "future_instrument",
        "row_basis",
        "status",
        "reinvest",
        "distribution",
        "unit_nav",
        "range",
    ],
)
def test_public_export_integrity(tmp_path, increment, case):
    root = tmp_path / "study"
    setup(root, "a" * 32)
    store = Memory()
    if increment:
        snapshot(root, excerpt())
        seed(store, root)
    before = store.writes.copy()
    raw = excerpt()
    raw["captured_at"] = "2026-12-22T18:30:00+08:00"
    rows = raw["paths"]["510300"]["rows"]
    if case.startswith("calendar"):
        proof = calendar(date(2026, 12, 22))
        raw.update(calendar_basis=proof["source"], holidays=proof["holidays"])
        if case == "calendar_tampered":
            raw["holidays"].pop()
    elif case == "duplicate":
        rows.append(dict(rows[-1]))
    elif case == "future":
        rows[-1]["day"] = "2030-01-01"
    elif case == "late":
        rows[-1]["known_at"] = "2026-12-22T19:00:00+08:00"
    elif case == "missing":
        del raw["captured_at"]
    elif case == "null":
        raw["captured_at"] = None
    elif case == "offset":
        rows[-1]["known_at"] = "2026-12-22T15:33:00+08:99"
    elif case == "quarter":
        raw["sources"]["top-159253-2026-09-11"] = raw["sources"].pop("top-159253-2026-09-30")
    elif case == "basis":
        raw["basis"] = "INVALID"
    elif case == "code":
        raw["funds"][0]["code"] = None
    elif case == "wrong_calendar":
        raw["paths"]["510300"]["calendar"] = None
    elif case == "funds":
        raw["funds"].append(dict(raw["funds"][0]))
    elif case == "name":
        raw["directions"]["510300"]["name"] = "INVALID"

    elif case == "range":
        receipt = raw["sources"]["sohu-512800"]
        receipt["url"] = receipt["url"].replace("end=20261222", "end=20261201")
    elif case == "series_status":
        raw["paths"]["510300"]["status"] = "INVALID"
    elif case == "future_instrument":
        raw["funds"][0]["known_at"] = "2030-05-01T08:00:00+08:00"
    elif case == "row_basis":
        rows[-1]["basis"] = "INVALID"
    elif case == "status":
        rows[-1]["status"] = "INVALID"
    elif case == "reinvest":
        rows[-1]["reinvest"] = {"2026-02-31": -1}
    elif case in {"distribution", "unit_nav"}:
        rows[-1][case] = -1

    def send():
        if increment:
            with checkout(store) as book:
                snapshot(book, raw)
        else:
            snapshot(root, raw)
            seed(store, root)

    if case == "calendar":
        send()
        assert len(store.writes) == len(before) + 1
    else:
        with pytest.raises(ValueError):
            send()
        assert store.writes == before


@pytest.mark.parametrize("increment", [False, True])
@pytest.mark.parametrize("kind", ["bad", "different", "legacy"])
def test_historical_report_binding(tmp_path, monkeypatch, advance, increment, kind):
    root = tmp_path / "journal"
    store = Memory()
    report = journal.report

    def altered(result, state):
        report(result, state)
        if kind == "legacy":
            for key in ("basis_gaps", "calendar_gaps", "calendar_conflicts"):
                result.pop(key)
        else:
            spec = dict(excerpt()["sources"]["sina-510300"])
            if kind == "bad":
                spec.pop("sha256")
            result["brief"]["sources"] = {**result["brief"]["sources"], "sina-510300": spec}

    if increment:
        if kind == "legacy":
            monkeypatch.setattr(journal, "report", altered)
        advance(root, packet(0))
        seed(store, root)
    before = store.writes.copy()
    monkeypatch.setattr(journal, "report", report if increment and kind == "legacy" else altered)

    def send():
        if increment:
            with checkout(store) as book:
                advance(book, packet(1))
        else:
            advance(root, packet(0))
            assert pack(root)
            seed(store, root)

    if kind == "legacy":
        send()
        assert len(store.writes) == len(before) + 1
    else:
        with pytest.raises(ValueError):
            send()
        assert store.writes == before


@pytest.mark.parametrize("changed", [False, True])
def test_retained_quote_requires_identical_committed_row(tmp_path, advance, changed):
    root = tmp_path / "study"
    store = Memory()
    raw = packet(0)
    raw["sources"]["sina-510300"] = {
        **excerpt()["sources"]["sina-510300"],
        "retrieved_at": raw["captured_at"],
    }
    previous = raw["paths"]["510300"]["rows"][-1]
    previous["source"] = "sina-510300"
    advance(root, raw)
    seed(store, root)
    before = store.writes.copy()

    def update():
        with checkout(store) as book:
            current = packet(1)
            current["retained"] = {"510300": previous["day"]}
            row = current["paths"]["510300"]["rows"][-2]
            row.update(previous)
            if changed:
                row["amount"] = "11"
            advance(book, current)

    if changed:
        with pytest.raises(ValueError):
            update()
        assert store.writes == before
    else:
        update()
        assert len(store.writes) == len(before) + 1


@pytest.mark.parametrize("mode", ["valid", "wrong_year", "tampered"])
def test_2027_sse_snapshot(tmp_path, mode):
    proof = calendar(date(2027, 1, 4))
    assert proof["source"] and "10841920" in proof["source"]
    holidays = set(proof["holidays"])
    assert {
        "2027-01-01",
        "2027-02-05",
        "2027-02-13",
        "2027-04-05",
        "2027-05-05",
        "2027-06-09",
        "2027-09-15",
        "2027-10-07",
    } <= holidays
    assert not {"2027-01-04", "2027-02-15", "2027-10-08"} & holidays
    assert calendar(date(2028, 1, 1))["source"] is None
    raw = excerpt()
    raw.update(
        captured_at="2027-01-04T18:00:00+08:00",
        calendar_basis=proof["source"],
        holidays=proof["holidays"],
    )
    if mode == "wrong_year":
        raw["calendar_basis"] = calendar(date(2026, 1, 1))["source"]
    if mode == "tampered":
        raw["holidays"].remove("2027-01-01")
    root = tmp_path / "research"
    setup(root, "a" * 32)
    snapshot(root, raw)
    store = Memory()
    if mode == "valid":
        seed(store, root)
        assert len(store.writes) == 1
    else:
        with pytest.raises(ValueError):
            seed(store, root)
        assert not store.writes
