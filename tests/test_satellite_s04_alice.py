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
            "INSERT INTO attempts VALUES ('prior','nav','2026-01-01T10:00:00+08:00',10,2,1,?)",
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
            (600000,),
            (2000000,),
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


def test_fractional_receipt_and_next_gift(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from decimal import Decimal as D

    now = datetime(2026, 1, 5, 16, tzinfo=alice.LOCAL)
    monkeypatch.setattr(alice, "_now", lambda: now)
    path = tmp_path / "meter.sqlite"
    book = alice.Points.create(path, 300)
    first = book.reserve("etf_daily", 300)
    book.finish(first, True)
    charged = now + timedelta(seconds=4)
    now += timedelta(hours=17)
    book.reconcile(first, D("0.60"), "d" * 64, charged_at=charged)
    with pytest.raises(ValueError):
        book.observe_gift(300, charged, charged.replace(hour=23))
    book.observe_gift(300, now.replace(hour=1), now.replace(hour=23))
    assert book.status()["gift_limit"] == 299.4
    with pytest.raises(ValueError):
        book.reserve("unit_nav", D("299.41"), live=True)
    next_id = book.reserve("unit_nav", D("299.4"), live=True)
    assert book.pending()["reserved"] == 299.4
    book.finish(next_id, True)
    for value in (0.6, D("NaN"), D("Infinity"), D("-0.2"), D("0.0000001"), D("299.41")):
        with pytest.raises(ValueError):
            book.reconcile(next_id, value, "e" * 64)
    book.reconcile(next_id, D("299.4"), "e" * 64)
    assert alice.Points(path).status()["spent"] == 300


def test_bad_charge_time(ledger):
    from datetime import timedelta

    first = ledger.reserve("price", 1)
    ledger.finish(first, True)
    for t in (
        alice._now().replace(tzinfo=None),
        alice._now() - timedelta(seconds=1),
        alice._now() + timedelta(seconds=1),
    ):
        with pytest.raises(ValueError):
            ledger.reconcile(first, 1, "a" * 64, charged_at=t)
    assert ledger.status()["pending"] == 1


def test_upgrade_transaction_rollback(tmp_path):
    path = tmp_path / "invalid.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE grant_limit(points INTEGER);
        INSERT INTO grant_limit VALUES(300);
        CREATE TABLE attempts(reserved INTEGER,actual INTEGER);
        INSERT INTO attempts VALUES(1,2);
        """)
    with pytest.raises(ValueError):
        alice.Points(path)
    assert db.execute("SELECT points FROM grant_limit").fetchone() == (300,)
    assert db.execute("SELECT * FROM attempts").fetchone() == (1, 2)
    db.close()


def test_v1_cannot_write_legacy_units(tmp_path):
    path = tmp_path / "v1.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE grant_limit(points INTEGER NOT NULL);
        INSERT INTO grant_limit VALUES(300000000);
        CREATE TABLE attempts(id TEXT PRIMARY KEY, probe TEXT, started TEXT,
            reserved INTEGER NOT NULL, actual INTEGER, ok INTEGER, receipt TEXT UNIQUE);
        INSERT INTO attempts VALUES ('p','price','2026-01-01T00:00:00+08:00',300000000,NULL,1,NULL);
        PRAGMA user_version=1;
        """)
    book = alice.Points(path)
    with closing(sqlite3.connect(path)) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("UPDATE attempts SET actual=1 WHERE id='p'")
    book.reconcile("p", Decimal("0.60"), "a" * 64)
    assert alice.Points(path).status()["available"] == 299.4


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "conflict",
        "date",
        "code",
        "unit",
        "duplicate",
        "multiple",
        "nan",
        "cumulative",
        "wrong_width",
        "error",
        "missing_unit",
        "hidden",
    ],
)
def test_nested_unit_nav(ledger, isolated, case):
    from datetime import date

    day = date(2025, 7, 1)
    cols = [
        {"name": x, "type": "string"}
        for x in ("基金简称", "净值日期", "单位净值", "基金代码", "累计净值")
    ]
    cols[2]["unit"] = "元"
    row = ["fixture", "20250701", "1.2300", "001532.OF", "2.3456"]
    table = {"columns": cols, "rows": [row]}
    data = {"data": {"data": [table]}, "error": None}
    if case == "date":
        row[1] = "20250630"
    if case == "code":
        row[3] = "000032.OF"
    if case == "unit":
        cols[2]["unit"] = "万元"
    if case == "duplicate":
        cols[4]["name"] = "NAV"
    if case == "multiple":
        table["rows"].append(row)
    if case == "nan":
        row[2] = "NaN"
    if case == "cumulative":
        cols[2]["name"] = "复权净值"
    if case == "wrong_width":
        row.pop()
    if case == "error":
        data["error"] = "should-not-escape"
    if case == "missing_unit":
        del cols[2]["unit"]
    if case == "hidden":
        data["data"]["windcode"] = "000032.OF"

    def reply(request):
        body = json.loads(request.content)
        assert body["params"]["name"] == "get_fund_performance"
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
            code="001532",
            day=str(day),
            source="eastmoney",
            field="nav",
            basis="UNIT_NAV",
            known_at="2025-07-02T10:00:00+08:00",
            value="1.24" if case == "conflict" else "1.23",
        )
    ]
    if case in ("match", "conflict"):
        report = alice.check_nav_day(ledger, day, public, verified_bound=2)
        assert report["nav"] == "1.2300"
        assert report["checks"][0]["status"] == ("一致" if case == "match" else "冲突")
        assert "fixture" not in json.dumps(report)
    else:
        with pytest.raises(ValueError) as exc:
            alice.check_nav_day(ledger, day, public, verified_bound=2)
        assert "should-not-escape" not in str(exc.value)
    assert ledger.status()["pending"] == 1 and len(calls) == 1


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "missing",
        "duplicate",
        "outside",
        "currency",
        "wrong_date",
        "cumulative",
        "wrong_interval",
        "fund",
        "unit",
        "conflict",
        "invalid",
        "error",
        "wrong_code",
        "single",
    ],
)
def test_dated_series(ledger, isolated, case):
    days = [alice.date(2025, 7, n) for n in (1, 2)]
    label = "2025年7月1日至2025年7月2日每日的单位净值"
    cols = [dict(name=n) for n in ("Wind代码", "证券简称", label, "日期", "单位净值币种")]
    cols[2]["unit"] = "元"
    rows = [["001532.OF", "fixture", "1.24", str(d), "人民币元"] for d in reversed(days)]
    table = dict(columns=cols, rows=rows)
    if case == "missing":
        rows.pop()
    if case == "duplicate":
        rows.append(rows[0])
    if case == "currency":
        rows[0][4] = "美元"
    if case == "outside":
        rows[0][3] = "2025-07-03"
    if case == "wrong_date":
        cols[3]["name"] = "基金成立日"
    if case == "cumulative":
        cols[2]["name"] = "累计单位净值"
    if case == "wrong_interval":
        cols[2]["name"] = label.replace("7月1日", "6月1日")
    if case == "fund":
        rows[1][0] = "000032.OF"
    if case == "unit":
        cols[2]["unit"] = "万元"
    if case == "invalid":
        rows[0][2] = "NaN"
    if case == "error":
        table["error"] = "fixture"
    if case == "wrong_code":
        table["windcode"] = "000032.OF"

    def reply(request):
        body = json.loads(request.content)
        params = body["params"]
        assert params["name"] == "get_fund_performance"
        assert "逐日历史单位净值" in params["arguments"]["question"]
        text = json.dumps({"data": {"data": [table]}})
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": text}]},
            },
        )

    calls = isolated(reply)
    public = [
        dict(
            code="001532",
            day=str(d),
            basis="UNIT_NAV",
            field="nav",
            source="eastmoney",
            known_at="2025-07-03T20:00:00+08:00",
            value="1.25" if case == "conflict" else "1.24",
        )
        for d in days
    ]
    if case == "single":
        public.pop()
    if case in ("match", "conflict", "single"):
        report = alice.check_nav_series(ledger, days, public, verified_bound=2)
        assert [x["status"] for x in report["checks"]] == {
            "match": ["一致"] * 2,
            "conflict": ["冲突"] * 2,
            "single": ["一致", "单源警告"],
        }[case]
        assert "fixture" not in json.dumps(report)
    else:
        with pytest.raises(ValueError):
            alice.check_nav_series(ledger, days, public, verified_bound=2)
    assert len(calls) == 1 and ledger.status()["pending"] == 1


def test_series_bad_range_before_call(ledger, isolated):
    calls = isolated(lambda _: pytest.fail("network"))
    first = alice.date(2025, 1, 1)
    for days in (
        [],
        [first],
        [first, first],
        [first, alice.date(2025, 2, 1)],
        [first, alice.date(2026, 1, 5)],
    ):
        with pytest.raises(ValueError):
            alice.check_nav_series(ledger, days, [], verified_bound=2)
    assert not calls and ledger.status()["calls"] == 0
