import json
from datetime import date

import httpx
import pytest
from test_satellite_s04_alice import isolated as isolated
from test_satellite_s04_alice import sample_daily

from investor_core import wind_window as window


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from datetime import datetime

    now = datetime(2026, 12, 28, 10, tzinfo=window.LOCAL)
    monkeypatch.setattr(window.wind, "_now", lambda: now)
    book = window.wind.Points.create(tmp_path / "points.sqlite", 300)
    book.observe_gift(300, now, now.replace(hour=23))
    return book


@pytest.fixture
def vault(tmp_path, monkeypatch, isolated):
    monkeypatch.setenv("INVESTOR_WIND_LICENSE", "personal-local")
    return tmp_path / "raw"


def install(isolated, change=None):
    def send(request):
        rpc = json.loads(request.content)
        args = rpc["params"]["arguments"]
        days = window.sessions(date.fromisoformat(args["end_date"]))[-args["count"] :]
        assert str(request.url).endswith("vserver_fund_data/mcp/")
        assert args["begin_date"] == str(days[0])
        assert args["windcode"] == "512800.SH" and args["aftype"] == "2"
        doc = sample_daily()
        data = doc["data"]
        data["unit"].update(VOLUME="份", MATCH="元/份")
        row = data["rows"][0]
        data["rows"] = [[str(d), *row[1:]] for d in reversed(days)]
        if change:
            change(data)
        return httpx.Response(
            200,
            json=dict(
                jsonrpc="2.0",
                id=rpc["id"],
                result={"content": [{"type": "text", "text": json.dumps(doc)}]},
            ),
        )

    return isolated(send)


def test_replay_and_increment(vault, isolated, ledger, monkeypatch):
    from datetime import datetime

    from investor_core import wind_alice as w

    calls = install(isolated)
    rows = window.collect(vault, ledger, bound=1)
    assert len(rows) == 21 and list(rows)[-1] == "2026-12-25"
    assert window.collect(vault, ledger) == rows
    assert len(calls) == 1
    with pytest.raises(ValueError):
        window.crosscheck(rows, "sina", rows)
    independent = {d: dict(r, source="sina") for d, r in rows.items()}
    assert window.crosscheck(rows, "sina", independent)["complete"]
    with pytest.raises(ValueError):
        window.crosscheck(rows, "Wind", rows)
    ref = dict(independent)
    ref.pop(next(iter(ref)))
    assert not window.crosscheck(rows, "sina", ref)["complete"]
    ref = {d: dict(r, source="sina", close="1.21") for d, r in rows.items()}
    assert len(window.crosscheck(rows, "sina", ref)["conflicts"]) == 21
    ledger.reconcile(ledger.pending()["id"], 1, "a" * 64)
    now = datetime(2026, 12, 28, 18, tzinfo=w.LOCAL)
    monkeypatch.setattr(w, "_now", lambda: now)
    ledger.observe_gift(299, now, now.replace(hour=23))
    rows = window.collect(vault, ledger, bound=1)
    assert len(rows) == 21 and "2026-12-28" in rows
    assert len(calls) == 2 and json.loads(calls[-1].content)["params"]["arguments"]["count"] == 1
    f = next(vault.glob("*.json"))
    f.write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        window.collect(vault, ledger, bound=1)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "mode", ["units", "turnover", "currency", "duplicate", "missing", "code", "price", "day"]
)
def test_quarantine(vault, ledger, isolated, mode):
    def change(data):
        rows = data["rows"]
        if mode == "units":
            del data["unit"]["VOLUME"]
        if mode == "currency":
            data["unit"]["MATCH"] = "美元"
        if mode == "turnover":
            data["unit"]["TURNOVER"] = "万元"
        if mode == "duplicate":
            rows[-1] = rows[0]
        if mode == "missing":
            rows.pop()
        if mode == "code":
            data["windcode"] = "510300.SH"
        if mode == "price":
            rows[0][2] = "3"
        if mode == "day":
            rows[0][0] = "2027-01-01"

    calls = install(isolated, change)
    for _ in range(2):
        with pytest.raises(ValueError):
            window.collect(vault, ledger, bound=1)
    assert len(calls) == 1
    (f,) = vault.glob("*.json")
    assert b"fictional-placeholder" not in f.read_bytes()
    assert "content" in json.loads(f.read_bytes())["result"]


def test_no_rights_or_no_budget(vault, ledger, isolated, monkeypatch):
    calls = install(isolated)
    assert not window.collect(vault, ledger)
    monkeypatch.setenv("INVESTOR_WIND_LICENSE", "read-only")
    with pytest.raises(PermissionError):
        window.collect(vault, ledger, bound=1)
    assert not calls


def test_secret_echo(vault, ledger, isolated):
    calls = install(isolated, lambda d: d.update(extra="fictional-placeholder"))
    with pytest.raises(ValueError):
        window.collect(vault, ledger, bound=1)
    assert len(calls) == 1 and not list(vault.glob("*.json"))


def test_real_layout_needs_independent_units(vault, isolated, ledger):
    def change(data):
        data["unit"] = {"TURNOVER 单位\uff1a": "元"}
        for r in data["rows"]:
            r[0] += "T00:00:00.000+08:00"

    calls = install(isolated, change)
    rows = window.collect(vault, ledger, bound=1)
    assert len(rows) == 21 and rows == window.collect(vault, ledger)
    assert len(calls) == 1
    ref = {
        d: dict(code="512800.SH", source="sina", basis="ETF_PRICE_ONLY", close="1.2", volume="1000")
        for d in rows
    }
    report = window.crosscheck(rows, "sina", ref)
    assert report["units_checked"] == 21 and not report["complete"]
    ref[next(iter(ref))]["volume"] = "10"
    assert window.crosscheck(rows, "sina", ref)["units_checked"] == 20


@pytest.mark.parametrize("bad", ["offset", "alias", "volume"])
def test_invalid_units_or_zone(vault, isolated, ledger, bad):
    def change(data):
        if bad == "offset":
            data["rows"][0][0] += "T00:00:00.000+07:00"
        if bad == "alias":
            data["unit"]["TURNOVER 单位\uff1a"] = "万元"
        if bad == "volume":
            data["unit"]["VOLUME 单位\uff1a"] = "手"

    install(isolated, change)
    with pytest.raises(ValueError):
        window.collect(vault, ledger, bound=1)


def test_server_metered_no_balance_or_reconciliation(vault, isolated, ledger):
    old = ledger.reserve("etf_daily", 298, live=True)
    ledger.finish(old, True)
    before = ledger.status()
    calls = install(isolated)
    for path in (vault, vault, vault.parent / "second"):
        assert len(window.collect(path, ledger, server_metered=True)) == 21
    assert len(calls) == 2
    assert ledger.status() == before
    assert ledger.pending()["id"] == old
    assert ledger.server_status() == dict(calls=2, failed=0, pending=2, spent=None)


def test_server_denied_once(vault, isolated, ledger):
    calls = isolated(lambda request: httpx.Response(429))
    with pytest.raises(ValueError):
        window.collect(vault, ledger, server_metered=True)
    assert len(calls) == 1
    assert ledger.server_status() == dict(calls=1, failed=1, pending=1, spent=None)
    assert not list(vault.glob("*.json"))


def test_late_server_receipt_never_changes_reservations(vault, isolated, ledger):
    from decimal import Decimal

    calls = install(isolated)
    before = ledger.status()
    window.collect(vault, ledger, server_metered=True)
    identifier = json.loads(calls[0].content)["id"]
    ledger.reconcile(identifier, Decimal("0.6"), "c" * 64)
    assert ledger.server_status() == dict(calls=1, failed=0, pending=0, spent=0.6)
    assert before == ledger.status()
    with pytest.raises(ValueError):
        ledger.reconcile(identifier, 1, "d" * 64)
    with pytest.raises(ValueError):
        window.collect(vault.parent / "another", ledger, bound=300, server_metered=True)
    assert len(calls) == 1
