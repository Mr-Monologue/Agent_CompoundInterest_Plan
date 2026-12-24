"""No credentials or network required. Never substitute the real HTTP transport."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from investor_core import wind_alice as alice


@pytest.fixture
def ledger(tmp_path):
    return alice.Points.create(tmp_path / "points.sqlite", 300)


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
