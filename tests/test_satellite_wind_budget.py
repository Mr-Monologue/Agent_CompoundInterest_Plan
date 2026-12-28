"""Synthetic daily grants and tariffs only. Never contact Wind."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from investor_core import wind_alice as w


@pytest.fixture
def book(tmp_path, monkeypatch):
    now = [datetime(2026, 12, 28, 14, tzinfo=w.LOCAL)]
    monkeypatch.setattr(w, "_now", lambda: now[0])
    path = tmp_path / "meter.sqlite"
    ledger = w.Points.create(path, 300)
    ledger.observe_gift(298, now[0], now[0].replace(hour=23))
    old = ledger.reserve("etf_daily", 298, live=True)
    ledger.finish(old, True)
    now[0] += timedelta(days=1)
    return path, ledger, now, old


def activate(ledger, now, amount=3):
    ledger.authorize_day(
        amount,
        now,
        now.replace(hour=23),
        {"etf_daily": 1, "nav_series": Decimal("0.5")},
        f"{now.day:064x}",
    )


def test_daily_continuity(book):
    path, ledger, now, old = book
    original = ledger.pending()
    activate(ledger, now[0])
    assert ledger.pending() == original
    assert ledger.status()["gift_limit"] == 3
    first = ledger.reserve("etf_daily", 1, live=True)
    ledger.finish(first, True)
    ledger = w.Points(path)
    second = ledger.reserve("nav_series", Decimal("0.5"), live=True)
    ledger.finish(second, True)
    assert [x["id"] for x in ledger.outstanding()] == [old, first, second]
    assert ledger.status()["gift_limit"] == 1.5
    assert ledger.status()["spent"] is None
    ledger.reconcile(old, Decimal("0.6"), "a" * 64)
    assert ledger.status()["gift_limit"] == 1.5
    ledger.reconcile(first, Decimal("0.7"), "c" * 64)
    assert ledger.status()["gift_limit"] == 1.8
    assert ledger.pending()["id"] == second


def test_expiry_rejection_and_day_boundary(book):
    path, ledger, now, _ = book
    activate(ledger, now[0])
    first = ledger.reserve("etf_daily", 1, live=True)
    ledger.finish(first, False)
    assert w.Points(path).status()["gift_limit"] == 0
    with pytest.raises(ValueError):
        ledger.reserve("nav_series", Decimal("0.5"), live=True)
    with pytest.raises(ValueError):
        activate(ledger, now[0])
    now[0] += timedelta(days=1)
    assert ledger.status()["gift_limit"] == 0
    activate(ledger, now[0], 300)
    assert ledger.status()["gift_limit"] == 300
    assert len(ledger.outstanding()) == 2
    now[0] = now[0].replace(hour=23)
    assert ledger.status()["gift_limit"] == 0


def test_parallel_and_cap(book):
    path, ledger, now, _ = book
    activate(ledger, now[0], 1)

    def submit(_):
        try:
            return w.Points(path).reserve("etf_daily", 1, live=True)
        except ValueError:
            return None

    with ThreadPoolExecutor(4) as pool:
        ids = list(filter(None, pool.map(submit, range(4))))
    assert len(ids) == 1
    ledger.finish(ids[0], True)
    with pytest.raises(ValueError):
        ledger.reserve("etf_daily", 1, live=True)


def test_invalid_evidence_and_no_override(book):
    _, ledger, now, _ = book
    now[0] -= timedelta(days=1)
    with pytest.raises(ValueError):
        activate(ledger, now[0])
    now[0] += timedelta(days=1)
    for rates, digest in [
        ({}, "a" * 64),
        ({"price": 1}, "a" * 64),
        ({"etf_daily": 0}, "a" * 64),
        ({"etf_daily": 1}, ""),
    ]:
        with pytest.raises(ValueError):
            ledger.authorize_day(300, now[0], now[0].replace(hour=23), rates, digest)
    activate(ledger, now[0])
    for tool, cap in [("etf_daily", Decimal("0.1")), ("etf_daily", 298), ("price", 1)]:
        with pytest.raises(ValueError):
            ledger.reserve(tool, cap, live=True)
    first = ledger.reserve("etf_daily", 1, live=True)
    assert first
    assert ledger.status()["gift_limit"] == 0
    with pytest.raises(ValueError):
        ledger.reserve("etf_daily", 1, live=True)


@pytest.mark.parametrize("rejection", ["quota", "http", "malformed"])
def test_live_boundary_with_isolated_transport(book, monkeypatch, rejection):
    import json

    from test_satellite_s04_alice import sample_daily

    from investor_core import wind_window as window

    path, ledger, now, _ = book
    activate(ledger, now[0])
    for k in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("WIND_API_KEY", "fictional-placeholder")
    monkeypatch.setenv("INVESTOR_WIND_LEDGER", str(path))
    monkeypatch.setenv("INVESTOR_WIND_LICENSE", "personal-local")
    monkeypatch.setenv("INVESTOR_WIND_PLAN", "free-only")
    calls = []

    def request(payload, key):
        args = payload["params"]["arguments"]
        calls.append(args["windcode"])
        if len(calls) == 3:
            if rejection == "http":
                raise ValueError("HTTP 429")
            text = '{"error":"quota"}' if rejection == "quota" else "denied"
        else:
            doc = sample_daily()
            days = window.sessions(w.date.fromisoformat(args["end_date"]))
            doc["data"]["rows"] = [[str(d), *doc["data"]["rows"][0][1:]] for d in days]
            text = json.dumps(doc)
        return dict(content=[dict(type="text", text=text)])

    monkeypatch.setattr(w, "_request", request)

    def read(code):
        return window.collect(path.parent / code, ledger, bound=1, symbol=code + ".SH")

    assert len(read("512800")) == len(read("510300")) == len(read("512800")) == 21
    for code in ("512880", "510500"):
        with pytest.raises(ValueError):
            read(code)
    assert len(calls) == 3
    assert ledger.status()["failed"] == 1 and ledger.status()["pending"] == 4
