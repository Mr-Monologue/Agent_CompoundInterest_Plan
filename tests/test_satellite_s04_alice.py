"""No credentials or network required. Never substitute the real HTTP transport."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal

import httpx
import pytest

from investor_core import wind_alice as alice


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from datetime import datetime

    now = datetime(2026, 1, 5, 14, tzinfo=alice.LOCAL)
    monkeypatch.setattr(alice, "_now", lambda: now)
    book = alice.Points.create(tmp_path / "points.sqlite", 300)
    book.observe_gift(300, now, now.replace(hour=23, minute=59, second=59))
    return book


def test_grant_lifetime(tmp_path, ledger):
    path = tmp_path / "points.sqlite"
    with pytest.raises(FileExistsError):
        alice.Points.create(path, 300)
    for bad in (301, -1, True, None, 0.1):
        with pytest.raises(ValueError):
            ledger.reserve("price", bad)
    identifier = ledger.reserve("price", 300)
    assert ledger.status()["spent"] is None
    assert ledger.status()["held"] == 300
    reopened = alice.Points(path)
    with pytest.raises(ValueError):
        reopened.reserve("calendar", 1)
    with pytest.raises(ValueError):
        ledger.reconcile(identifier, 301, "a" * 64)
    ledger.finish(identifier, True)
    ledger.reconcile(identifier, 299, "a" * 64)
    with pytest.raises(ValueError):
        ledger.reconcile(identifier, 0, "c" * 64)
    assert reopened.status()["available"] == 1
    with pytest.raises(ValueError):
        reopened.reserve("nav", 2)
    last = reopened.reserve("nav", 1)
    reopened.finish(last, True)
    with pytest.raises(sqlite3.IntegrityError):
        ledger.reconcile(last, 1, "a" * 64)
    ledger.reconcile(last, 1, "b" * 64)
    assert ledger.status()["spent"] == 300
    with pytest.raises(ValueError):
        ledger.reserve("price", 1)
    with pytest.raises(ValueError):
        alice.Points(tmp_path / "lost.sqlite")
    with pytest.raises(ValueError):
        alice.Points.create(tmp_path / "new.sqlite", 301)


def test_concurrent(ledger):
    def run(_):
        try:
            return ledger.reserve("etf", 200)
        except ValueError:
            return None

    with ThreadPoolExecutor(4) as pool:
        assert len(list(filter(None, pool.map(run, range(8))))) == 1
    assert ledger.status()["held"] == 200


def test_fractional_receipts_and_bounds(ledger):
    first = ledger.reserve("price", 300)
    ledger.finish(first, True)
    with pytest.raises(ValueError):
        ledger.reconcile(first, Decimal("0.0000001"), "a" * 64)
    ledger.reconcile(first, Decimal("0.6"), "a" * 64)
    assert ledger.status()["verified"] == 0.6
    assert ledger.status()["available"] == 299.4
    with pytest.raises(ValueError):
        ledger.reserve("nav", Decimal("299.400001"))
    for i in range(2):
        identifier = ledger.reserve("nav", Decimal("0.2"))
        ledger.finish(identifier, True)
        ledger.reconcile(identifier, Decimal("0.2"), str(i) * 64)
    assert ledger.status()["spent"] == 1
    assert ledger.status()["available"] == 299


def test_old_pending_ledger_upgraded_once(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE grant_limit(points INTEGER NOT NULL)")
        db.execute("INSERT INTO grant_limit VALUES (300)")
        db.execute(
            "CREATE TABLE attempts(id TEXT PRIMARY KEY, probe TEXT, started TEXT, "
            "reserved INTEGER NOT NULL, actual INTEGER, ok INTEGER, receipt TEXT UNIQUE)"
        )
        db.execute(
            "INSERT INTO attempts VALUES ('prior','nav','2026-01-01T10:00:00+08:00',"
            "10,2,1,?)",
            ("a" * 64,),
        )
        db.execute(
            "INSERT INTO attempts VALUES ('pending','price','2026-01-02T10:00:00+08:00',"
            "298,NULL,1,NULL)"
        )
    ledger = alice.Points(path)
    assert ledger.pending()["id"] == "pending"
    assert ledger.pending()["reserved"] == 298
    assert ledger.status()["verified"] == 2
    ledger.reconcile("pending", Decimal("0.6"), "b" * 64)
    assert alice.Points(path).status()["spent"] == 2.6
    assert alice.Points(path).status()["available"] == 297.4
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == alice.POINT_SCHEMA
        assert db.execute("SELECT actual FROM attempts ORDER BY id").fetchall() == [
            (600000,), (2000000,)
        ]


def test_fractional_gift_keeps_cumulative_limit(ledger, monkeypatch):
    from datetime import timedelta

    identifier = ledger.reserve("etf_daily", 300, live=True)
    ledger.finish(identifier, True)
    ledger.reconcile(identifier, Decimal("0.6"), "a" * 64)
    assert ledger.status()["gift_limit"] == 0
    next_day = alice._now() + timedelta(days=1)
    monkeypatch.setattr(alice, "_now", lambda: next_day)
    ledger.observe_gift(300, next_day, next_day.replace(hour=23, minute=59, second=59))
    assert ledger.status()["gift_limit"] == 299.4
    with pytest.raises(ValueError):
        ledger.reserve("nav", 300, live=True)
    second = ledger.reserve("nav", Decimal("299.4"), live=True)
    assert ledger.pending()["id"] == second
    assert ledger.pending()["reserved"] == 299.4


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("INVESTOR_WIND_LEDGER", str(tmp_path / "points.sqlite"))
    for var in ("CI", "GITHUB_ACTIONS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("WIND_API_KEY", "fictional-placeholder")
    monkeypatch.setenv("INVESTOR_WIND_LICENSE", "read-only")
    monkeypatch.setenv("INVESTOR_WIND_PLAN", "free-only")
    client = httpx.Client
    calls = []

    def setup(callback):
        def handler(request):
            calls.append(request)
            return callback(request)

        monkeypatch.setattr(
            alice.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
        )
        return calls

    return setup


@pytest.mark.parametrize("mode", ["etf", "calendar", "price", "nav"])
def test_protocol(ledger, isolated, mode, tmp_path):
    def reply(request):
        assert str(request.url) == alice.ENDPOINT
        assert request.headers["authorization"] == "Bearer fictional-placeholder"
        rpc = json.loads(request.content)
        assert rpc["method"] == "tools/call"
        params = rpc["params"]
        if mode == "price":
            assert params["name"] == "market_call_tool"
            assert json.loads(params["arguments"]["arguments"]) == {"windCodes": ["512800.SH"]}
        else:
            assert params["name"] == "market_search_tools"
            assert params["arguments"] == {"question": alice.QUESTIONS[mode], "topK": 1}
        body = {
            "jsonrpc": "2.0",
            "id": rpc["id"],
            "result": {"content": [{"type": "text", "text": "fake-data"}]},
        }
        if mode == "price":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"id":"other"}\n\ndata: ' + json.dumps(body) + "\n\n",
            )
        return httpx.Response(200, json=body)

    calls = isolated(reply)
    assert alice.probe(ledger, mode, verified_bound=3)["content"][0]["text"] == "fake-data"
    assert ledger.status()["held"] == 3
    with pytest.raises(ValueError):
        alice.probe(ledger, mode, verified_bound=3)
    assert len(calls) == 1
    data = (tmp_path / "points.sqlite").read_bytes()
    assert b"fictional-placeholder" not in data and b"fake-data" not in data


@pytest.mark.parametrize("failure", ["redirect", "timeout", "echo", "error", "wrong", "forbidden"])
def test_no_retry(ledger, isolated, failure, caplog):
    def reply(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("fictional-placeholder")
        if failure == "redirect":
            return httpx.Response(307, headers={"location": "https://invalid.invalid/"})
        if failure == "forbidden":
            return httpx.Response(403, text="fictional-placeholder")
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": "wrong" if failure == "wrong" else json.loads(request.content)["id"],
                "result": {
                    "isError": failure == "error",
                    "content": "fictional-placeholder" if failure == "echo" else "data",
                },
            },
        )

    calls = isolated(reply)
    with pytest.raises(ValueError) as exc:
        alice.probe(ledger, "etf", verified_bound=4)
    assert len(calls) == 1
    assert ledger.status()["failed"] == 1 and ledger.status()["held"] == 4
    assert "fictional-placeholder" not in str(exc.value) + caplog.text


@pytest.mark.parametrize(
    "var", ["CI", "GITHUB_ACTIONS", "WIND_API_KEY", "INVESTOR_WIND_LICENSE", "INVESTOR_WIND_PLAN"]
)
def test_admission(monkeypatch, ledger, isolated, var):
    calls = isolated(lambda request: pytest.fail("network"))
    with pytest.raises(ValueError):
        alice.probe(ledger, "price")
    with pytest.raises(ValueError):
        alice.probe(ledger, "payment", verified_bound=1)
    monkeypatch.setenv(var, "true" if var in ("CI", "GITHUB_ACTIONS") else "")
    with pytest.raises(PermissionError):
        alice.probe(ledger, "price", verified_bound=1)
    assert not calls and ledger.status()["calls"] == 0


def test_inflight_never_releases_reservation(ledger):
    first = ledger.reserve("price", 300)
    with pytest.raises(ValueError):
        ledger.reconcile(first, 0, "a" * 64)
    with pytest.raises(ValueError):
        ledger.reserve("price", 300)


def test_no_zero_reservation(ledger):
    with pytest.raises(ValueError):
        ledger.reserve("price", 0)


def test_directory_only(isolated):
    def reply(request):
        body = json.loads(request.content)
        assert body["method"] == "tools/list" and body["params"] == {}
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"tools": [{"name": "market_search_tools"}, {"name": "unknown"}]},
            },
        )

    calls = isolated(reply)
    assert alice.capabilities() == {"market_search_tools": True, "market_call_tool": False}
    assert len(calls) == 1


def test_second_ledger_rejected(tmp_path, isolated, ledger):
    calls = isolated(lambda _: pytest.fail("network"))
    other = alice.Points.create(tmp_path / "other.sqlite", 300)
    with pytest.raises(PermissionError):
        alice.probe(other, "price", verified_bound=1)
    assert not calls


@pytest.mark.parametrize("operation", ["etf_daily", "unit_nav"])
def test_single_session_fund_read(ledger, isolated, operation, tmp_path):
    from datetime import date

    def reply(request):
        assert str(request.url) == "https://mcp.windalice.com/vserver_fund_data/mcp/"
        body = json.loads(request.content)
        assert body["method"] == "tools/call"
        params = body["params"]
        if operation == "etf_daily":
            assert params["name"] == "get_fund_kline"
            assert params["arguments"] == dict(
                windcode="512800.SH",
                begin_date="2025-07-01",
                end_date="2025-07-01",
                period="10",
                count=1,
                aftype="2",
                issusp="0",
            )
        else:
            assert params["name"] == "get_fund_performance"
            assert params["arguments"] == {
                "question": "基金001532在2025-07-01的单位净值, 仅列代码、净值日期、单位净值及单位"
            }
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": "synthetic-response"}]},
            },
        )

    calls = isolated(reply)
    day = date(2025, 7, 1)
    result = alice.probe(ledger, operation, day=day, verified_bound=4)
    assert result["content"][0]["text"] == "synthetic-response"
    assert len(calls) == 1
    assert ledger.status()["spent"] is None
    pending = ledger.pending()
    assert pending["operation"] == operation and pending["reserved"] == 4
    assert pending["id"] == json.loads(calls[0].content)["id"]
    ledger.reconcile(pending["id"], 2, "a" * 64)
    assert ledger.pending() is None
    assert ledger.status()["available"] == 298
    assert b"synthetic-response" not in (tmp_path / "points.sqlite").read_bytes()


@pytest.mark.parametrize(
    "case", ["missing", "today", "future", "intraday", "text", "search", "unknown"]
)
def test_date_admission(ledger, isolated, case):
    from datetime import date, datetime

    calls = isolated(lambda _: pytest.fail("network"))
    day = {
        "missing": None,
        "today": datetime.now(alice.LOCAL).date(),
        "future": date.max,
        "intraday": datetime(2025, 7, 1),
        "text": "2025-07-01",
    }.get(case, date(2025, 7, 1))
    with pytest.raises(ValueError):
        alice.probe(
            ledger,
            "calendar" if case == "search" else "etf_daily",
            day=day,
            verified_bound=None if case == "unknown" else 1,
        )
    assert not calls and ledger.status()["calls"] == 0


def test_missing_grant_blocks_dispatch(tmp_path, isolated):
    calls = isolated(lambda _: httpx.Response(403))
    book = alice.Points.create(tmp_path / "points.sqlite", 300)
    with pytest.raises(ValueError):
        alice.probe(book, "price", verified_bound=1)
    assert not calls and not book.status()["calls"]


def test_shared_grant_expiry_and_recheck(tmp_path, isolated, monkeypatch):
    from datetime import datetime, timedelta

    now = datetime(2026, 1, 5, 14, tzinfo=alice.LOCAL)
    monkeypatch.setattr(alice, "_now", lambda: now)
    calls = isolated(lambda _: httpx.Response(403))
    path = tmp_path / "points.sqlite"
    book = alice.Points.create(path, 300)
    expiry = now.replace(hour=23, minute=59, second=59)
    book.observe_gift(8, now, expiry)
    with pytest.raises(ValueError):
        alice.probe(book, "price", verified_bound=9)
    assert not calls
    with pytest.raises(ValueError):
        alice.probe(book, "price", verified_bound=8)
    assert len(calls) == 1
    identifier = book.pending()["id"]
    with pytest.raises(ValueError):
        book.observe_gift(300, now, expiry)
    book.reconcile(identifier, 7, "b" * 64)
    book = alice.Points(path)
    with pytest.raises(ValueError):
        alice.probe(book, "price", verified_bound=1)
    with pytest.raises(ValueError):
        book.observe_gift(300, now, expiry)
    now += timedelta(minutes=1)
    book.observe_gift(1, now, expiry)
    now = expiry
    with pytest.raises(ValueError):
        alice.probe(book, "price", verified_bound=1)
    now += timedelta(hours=9)
    with pytest.raises(ValueError):
        alice.probe(book, "price", verified_bound=1)
    book.observe_gift(300, now, expiry + timedelta(days=1))
    with pytest.raises(ValueError):
        alice.probe(book, "price", verified_bound=294)
    assert book.status()["available"] == 293
    assert len(calls) == 1


@pytest.mark.parametrize("bad", ["naive", "future", "tomorrow", "negative", "floating", "unknown"])
def test_bad_gift(tmp_path, bad):
    from datetime import timedelta

    book = alice.Points.create(tmp_path / "points.sqlite", 300)
    now = alice._now()
    end = now.replace(hour=23, minute=59, second=59, microsecond=0)
    stamp = {"naive": now.replace(tzinfo=None), "future": now + timedelta(hours=1)}.get(bad, now)
    if bad == "tomorrow":
        end += timedelta(days=1)
    with pytest.raises(ValueError):
        book.observe_gift(
            {"negative": -1, "floating": 1.5, "unknown": None}.get(bad, 300), stamp, end
        )


def test_pre_settlement_snapshot_is_stale(monkeypatch, tmp_path):
    from datetime import datetime, timedelta

    now = datetime(2026, 1, 5, 14, tzinfo=alice.LOCAL)
    monkeypatch.setattr(alice, "_now", lambda: now)
    path = tmp_path / "points.sqlite"
    book = alice.Points.create(path, 300)
    expiry = now.replace(hour=23, minute=59, second=59)
    book.observe_gift(8, now, expiry)
    first = book.reserve("price", 8, live=True)
    stale = now + timedelta(seconds=1)
    now += timedelta(seconds=5)
    book.finish(first, True)
    book.reconcile(first, 8, "b" * 64)
    reopened = alice.Points(path)
    for observed in (stale, now):
        with pytest.raises(ValueError):
            reopened.observe_gift(8, observed, expiry)
    assert reopened.status()["gift_limit"] == 0
    now += timedelta(seconds=1)
    reopened.observe_gift(0, now, expiry)
    with pytest.raises(ValueError):
        reopened.reserve("price", 1, live=True)


def sample_daily():
    return {
        "data": {
            "columns": [
                {"name": name, "type": "string"}
                for name in (
                    "TIME",
                    "OPEN",
                    "MATCH",
                    "HIGH",
                    "LOW",
                    "TURNOVER",
                    "VOLUME",
                    "AVPRICE",
                )
            ],
            "rows": [
                ["2025-07-01 00:00:00.000", "1.1", "1.2", "1.3", "1.0", "1150", "1000", "1.15"]
            ],
            "unit": {"TURNOVER": "元"},
        },
        "error": None,
    }


def run_daily(ledger, isolated, data):
    from datetime import date

    def reply(request):
        body = json.loads(request.content)
        assert body["params"]["name"] == "get_fund_kline"
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(data)}]},
            },
        )

    calls = isolated(reply)
    public = [
        dict(
            code="512800",
            day="2025-07-01",
            source="sohu",
            field=k,
            basis=b,
            value=v,
            known_at="2025-07-01T16:00:00+08:00",
        )
        for k, b, v in [("close", "ETF_PRICE_ONLY", "1.20"), ("amount", "CNY", "1151")]
    ]
    report = alice.check_etf_day(ledger, date(2025, 7, 1), public, verified_bound=2)
    assert len(calls) == 1
    assert ledger.status()["pending"] == 1
    return report


@pytest.mark.parametrize("unit", ["元", "万元", None])
def test_daily_compare(ledger, isolated, unit):
    data = sample_daily()
    data["data"]["unit"] = {"TURNOVER": unit}
    data["extra"] = "irrelevant-text"
    report = run_daily(ledger, isolated, data)
    assert "irrelevant-text" not in json.dumps(report)
    assert report["close"] == "1.2"
    checks = {item["field"]: item["status"] for item in report["checks"]}
    assert checks["close"] == "一致"
    if unit == "元":
        assert checks["amount"] == "冲突"
        assert report["amount_cny"] == "1150"
    else:
        assert checks["amount"] == "单源警告"
        assert report["amount_cny"] is None


@pytest.mark.parametrize(
    "bad",
    [
        "date",
        "duplicate",
        "width",
        "multiple",
        "code",
        "price",
        "amount",
        "volume",
        "average",
        "error",
        "bool",
        "missing",
    ],
)
def test_daily_reject(ledger, isolated, bad):
    data = sample_daily()
    table = data["data"]
    row = table["rows"][0]
    if bad == "date":
        row[0] = "2025-06-30"
    elif bad == "duplicate":
        table["columns"][1]["name"] = "MATCH"
    elif bad == "width":
        row.pop()
    elif bad == "multiple":
        table["rows"].append(row)
    elif bad == "code":
        table["columns"].append({"name": "WINDCODE", "type": "string"})
        row.append("510880.SH")
    elif bad == "price":
        row[2] = "1.5"
    elif bad == "amount":
        row[5] = "NaN"
    elif bad == "volume":
        row[6] = "0"
    elif bad == "average":
        row[7] = "1.18"
    elif bad == "error":
        data["error"] = "provider error"
    elif bad == "bool":
        row[2] = True
    else:
        table["columns"][2]["name"] = "PRE_CLOSE"
    with pytest.raises(ValueError):
        run_daily(ledger, isolated, data)
    assert ledger.status()["pending"] == 1


def test_daily_contradictory_unit(ledger, isolated):
    data = sample_daily()
    data["unit"] = {"TURNOVER": "万元"}
    report = run_daily(ledger, isolated, data)
    assert report["amount_cny"] is None


def test_daily_wrong_table_code(ledger, isolated):
    data = sample_daily()
    data["data"]["windCode"] = "510880.SH"
    with pytest.raises(ValueError):
        run_daily(ledger, isolated, data)
