"""No external provider, credentials or chargeable services are needed."""

import asyncio
import json
import secrets
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from s03_sample import packet

from investor_core.satellite_radar import clock
from investor_core.shadow_forward import admit, verified
from investor_core.shadow_quality import calendar, compare
from investor_core.shadow_wind import Limits, Meter, Wind

DAY = date(2025, 7, 1)
STAMP = "2025-07-01T18:00:00+08:00"
LIMITS = Limits((3, 5, 10), (30, 50, 100), 10)


def point(**kw):
    return {
        **dict(
            code="001532",
            day=str(DAY),
            known_at=STAMP,
            field="nav",
            value="1.01",
            basis="UNIT_NAV",
            source="public",
        ),
        **kw,
    }


def test_time_basis_and_conflict():
    rows = [
        point(),
        point(source="Wind", value="1.010"),
        point(source="late", known_at="2025-07-01T19:00:00+08:00", value="2"),
        point(field="total_return", basis="TOTAL_RETURN", value="2"),
    ]
    result = compare(rows, clock(STAMP))
    assert result["rejected"] == 1 and result["conflicts"] == 0
    assert {r["status"] for r in result["checks"]} == {"一致", "单源警告"}
    assert compare(rows, clock("2025-07-01T20:00:00+08:00"))["conflicts"] == 1
    assert compare([point(value="NaN")], clock(STAMP))["rejected"] == 1
    assert "2026-10-07" in calendar(date(2026, 10, 8))["holidays"]
    assert calendar(DAY)["source"] is None


def test_wind_dedup_incremental_and_unknown_cost(tmp_path):
    calls = []

    class Model(Wind):
        async def _call(self, code, start, end):
            calls.append((code, start, end))
            return {"rows": [point(day=str(start), known_at=str(start) + "T18:00:00+08:00")]}

    client = Model(Meter(tmp_path / "quota.sqlite"), LIMITS, cache_allowed=True)
    result = asyncio.run(client.check(["001532", "001532"], DAY, DAY, public=[point()]))
    assert result["usage"]["hits"] == 1 and result["usage"]["cost_fen"] is None
    assert result["quality"]["checks"][0]["status"] == "一致"
    tomorrow = DAY + timedelta(days=1)
    result = asyncio.run(client.check(["001532"], DAY, tomorrow))
    assert calls == [("001532", DAY, DAY), ("001532", tomorrow, tomorrow)]
    assert result["usage"]["calls"] == 1 and result["usage"]["hits"] == 1
    with pytest.raises(ValueError):
        asyncio.run(client.check(["private-order"], DAY, DAY))


@pytest.mark.parametrize("kind", ["count", "fee"])
@pytest.mark.parametrize("scope", [0, 1, 2])
def test_attempt_day_month_ceilings(tmp_path, kind, scope):
    calls = [4, 4, 4]
    money = [40, 40, 40]
    if kind == "fee":
        money[scope] = 10
    else:
        calls[scope] = 1
    quota = Limits(tuple(calls), tuple(money), 10)
    meter = Meter(tmp_path / "quota.sqlite")
    meter.reserve("2025-07-01", quota, 0, 0)
    with pytest.raises(ValueError):
        Meter(meter.path).reserve(
            "2025-07-02" if scope == 2 else "2025-07-01",
            quota,
            int(scope == 0),
            10 if scope == 0 else 0,
        )
    meter.reserve("2025-08-01", quota, 0, 0)
    with pytest.raises(ValueError):
        meter.reserve("2025-08-01", Limits((2, 2, 2), (20, 20, 20), None), 0, 0)


def test_failed_attempt_secret_and_default_no_cache(tmp_path, caplog):
    secret = secrets.token_urlsafe()

    class Retry(Wind):
        async def _call(self, code, start, end):
            if self.usage["calls"] == 1:
                raise TimeoutError(secret)
            return {"rows": [point()], "cost_fen": 3, "token": secret}

    meter = Meter(tmp_path / "usage.sqlite")
    api = Retry(meter, LIMITS)
    report = asyncio.run(api.check(["001532"], DAY, DAY))
    assert api.usage["calls"] == 2 and api.usage["failed"] == 1
    assert api.usage["cost_fen"] is None and api.usage["verified_fen"] == 3
    assert not api.cache and secret not in caplog.text + json.dumps(report)
    assert secret.encode() not in meter.path.read_bytes()


def test_injected_read_only_mcp_ci_guard(tmp_path, monkeypatch):
    sent = []

    class Stub:
        async def call_tool(self, name, arguments):
            sent.append((name, arguments))
            return SimpleNamespace(structuredContent={"cost_fen": 1, "rows": [point()]})

    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("INVESTOR_WIND_READ_TOOL", "fixture_read")
    monkeypatch.setenv("INVESTOR_WIND_LICENSE", "read-only")
    client = Wind(Meter(tmp_path / "usage.sqlite"), LIMITS, session=Stub())
    with pytest.raises(ValueError):
        asyncio.run(client.check(["001532"], DAY, DAY))
    assert not sent
    monkeypatch.delenv("CI")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    result = asyncio.run(client.check(["001532"], DAY, DAY, public=[point(holdings="never")]))
    assert sent == [("fixture_read", {"code": "001532", "start": str(DAY), "end": str(DAY)})]
    assert result["usage"]["cost_fen"] == 1 and not client.cache


def allowed(i=0):
    raw = packet(i)
    raw.pop("sample")
    raw["mode"] = "PUBLIC"
    raw["directory"]["bias"] = "controlled"
    raw["sources"]["fixture"]["url"] = "https://feed.invalid"
    raw["basis"] = "TOTAL_RETURN"
    raw["admission"] = {
        "source": "controlled-test",
        "known_at": STAMP,
        "archive_allowed": True,
        "live": True,
        "calendar_verified": True,
        "channels_verified": True,
        "disclosures_verified": True,
        "conflicts": [],
    }
    raw["original"].update(known_at=STAMP, source="fixture")
    for path in raw["paths"].values():
        path["basis"] = "TOTAL_RETURN"
    return raw


def test_forward_gate():
    raw = allowed()
    cut = clock(STAMP)
    assert admit(raw, cut)["amount"] == "1000"
    for mode in ("SYNTHETIC", "HISTORICAL", "PUBLIC_REPLAY"):
        with pytest.raises(ValueError):
            admit({**raw, "mode": mode}, cut)
    with pytest.raises(ValueError):
        admit(raw, cut + timedelta(days=1))
    for k in (
        "live",
        "archive_allowed",
        "channels_verified",
        "calendar_verified",
        "disclosures_verified",
    ):
        with pytest.raises(ValueError):
            admit({**raw, "admission": {**raw["admission"], k: False}}, cut)
    raw["paths"]["510300"]["rows"][-1]["amount"] = None
    with pytest.raises(ValueError):
        admit(raw, cut)


def test_verified_day_once_only():
    state = {}
    r = dict(
        mode="PUBLIC",
        cutoff=STAMP,
        status="收盘",
        valuation=str(DAY),
        calendar_gaps=[],
        calendar_conflicts=[],
        comparison={
            "paths": {k: {"equity": "10000.00"} for k in ("cash", "regular", "dynamic", "staged")}
        },
        evidence_id="first",
    )
    verified(state, r, False, True)
    verified(state, r, True, False)
    verified(state, {**r, "mode": "PUBLIC_REPLAY"}, True, True)
    verified(state, {**r, "calendar_gaps": ["2025-06-30"]}, True, True)
    assert not state
    verified(state, r, True, True)
    verified(state, {**r, "evidence_id": "revised"}, True, True)
    assert state["verified"] == {str(DAY): "first"}


def test_authorized_path_isolated_clock_and_four_curves(tmp_path, monkeypatch):
    from datetime import datetime

    from investor_core import satellite_journal as journal
    from investor_core.shadow_store import Local, checkout, seed

    class FakeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock(raw["captured_at"])

    monkeypatch.setattr(journal, "datetime", FakeClock)
    root = tmp_path / "first"
    raw = allowed(0)
    # An earlier engineering close must never become a verified day.
    monkeypatch.setattr(journal, "live", lambda *args: raw)
    with pytest.raises(ValueError, match="断档"):
        journal.run(root, DAY)
    from investor_core.personal_advice import save_once, version_key
    from investor_core.shadow_store import index

    initial = save_once(
        root / "initial.json",
        dict(
            account="fixture",
            mode="PUBLIC",
            policy=journal.lock_policy(raw, clock(STAMP)),
            opened_at=STAMP,
        ),
    )
    save_once(index(root) / "pending", dict(initial=version_key(initial)))
    original = journal.run(root, DAY)
    assert original["forward"]["verified_days"] == 0
    store = Local(tmp_path / "proof.sqlite")
    seed(store, root)
    for i in (1, 2, 2, 4, 5):
        raw = allowed(i)
        day = clock(raw["captured_at"]).date()
        with checkout(store) as book:
            result = journal.run(
                book, day, approved_packet=raw, portable=True, restored_account="fixture"
            )
        with checkout(store) as book:
            assert journal.open_book(book)[1] == result
    assert result["account_id"] == original["account_id"]
    assert result["forward"]["verified_days"] == 4
    assert result["forward"]["verified_start"] == "2025-07-02"
    assert result["missed"] == ["2025-07-04"]
    paths = result["comparison"]["paths"]
    assert set(paths) == {"cash", "regular", "dynamic", "staged"}
    assert paths["regular"]["reserved"] == "1000.00"
    assert paths["cash"]["equity"] == "10000.00"
    with checkout(store) as book, pytest.raises(ValueError):
        journal.run(book, day)


def test_supplement_is_close_bound_and_conflict_safe(monkeypatch):
    from datetime import datetime

    from investor_core import shadow_quality as quality

    class Afternoon(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock(STAMP)

    monkeypatch.setattr(quality, "datetime", Afternoon)

    class Feed:
        def __init__(self):
            self.errors = {}
            self.sources = {"eastmoney-512800": {"retrieved_at": STAMP}}

        def read(self, key, url, params):
            if key != "eastmoney-512800":
                raise ValueError
            return json.dumps(
                {"data": {"code": "512800", "klines": ["2025-07-01,1,2,3,4,500,7890"]}}
            )

    for price in ("2", "3"):
        path = {"rows": [point(code="512800", price=price)], "conflicts": []}
        quality.supplement(Feed(), {"paths": {"512800": path}}, DAY)
        if price == "2":
            assert path["rows"][0]["amount"] == "7890"
        else:
            assert path["conflicts"] == [str(DAY)] and path["rows"][0]["price"] == "3"


def test_protected_packet_rejects_credentials_and_relabelled_sample():
    raw = allowed()
    raw["sources"]["fixture"]["headers"] = {"Authorization": secrets.token_hex()}
    with pytest.raises(ValueError):
        admit(raw, clock(STAMP))
    raw = allowed()
    raw["sources"] = packet(0)["sources"]
    with pytest.raises(ValueError):
        admit(raw, clock(STAMP))
    raw = allowed()
    raw["paths"]["510300"]["basis"] = "ETF_PRICE_ONLY"
    with pytest.raises(ValueError):
        admit(raw, clock(STAMP))


def test_four_week_endpoint_needs_all_sessions():
    from investor_core.satellite_account import row
    from investor_core.shadow_forward import four_weeks

    days = [
        str(DAY + timedelta(days=i)) for i in range(28) if (DAY + timedelta(days=i)).weekday() < 5
    ]
    state = dict(days=days[:-1], verified=dict.fromkeys(days[:-1], "ok"))
    curves = {k: [row(d) for d in days] for k in ("cash", "regular", "dynamic", "staged")}
    result = dict(
        cutoff=days[-1], projection=dict(curves=curves), calendar_gaps=[], calendar_conflicts=[]
    )
    assert four_weeks(state, result)["comparison"] is None
    state["days"] = days
    assert four_weeks(state, result)["missing"] == [days[-1]]
    state["verified"][days[-1]] = "last"
    assert four_weeks(state, result)["comparison"]["end"] == days[-1]
    result["cutoff"] = days[-2]
    assert four_weeks(state, result)["comparison"] is None


@pytest.mark.parametrize(
    "case", ["ok", "mismatch", "wrong", "absent", "invalid", "duplicate", "partial", "held"]
)
def test_turnover_window(case):
    from investor_core.shadow_quality import fill_turnover_window

    dates = [str(DAY - timedelta(days=i)) for i in range(9, -1, -1)]
    points = {
        d: dict(day=d, price="2", source="sina-512800", known_at=STAMP, amount=None) for d in dates
    }
    if case == "held":
        points[dates[0]]["amount"] = "500"
    bars = [[d, "2", "2", "0", "0%", "1", "3", "10", "0.200"] for d in dates]
    if case == "mismatch":
        bars[-1][2] = "3"
    if case == "invalid":
        bars[-1][-1] = "NaN"
    if case == "duplicate":
        bars.append(bars[-1])
    if case == "partial":
        bars.pop()

    class Feed:
        def __init__(self):
            self.sources = {}

        def read(self, key, url, params):
            assert params["code"] == "cn_512800" and params["start"] == "20250616"
            self.sources[key] = {"retrieved_at": STAMP}
            return json.dumps(
                [dict(code="cn_510300" if case == "wrong" else "cn_512800", status=0, hq=bars)]
            )

    feed = Feed()
    if case == "absent":
        feed.sources["sohu-512800"] = {}
    conflicts = []
    fill_turnover_window(feed, "512800", points, DAY, conflicts)
    if case == "ok":
        assert all(
            r["amount"] == "2000.000" and r["amount_source"] == "sohu-512800"
            for r in points.values()
        )
    elif case == "held":
        assert points[dates[0]]["amount"] == "500"
    else:
        assert all(r["amount"] is None for r in points.values())
    assert conflicts == ([str(DAY)] if case == "mismatch" else [dates[0]] if case == "held" else [])


def test_complete_prior_window_still_fetches_today(monkeypatch):
    from datetime import datetime

    from investor_core import shadow_quality as quality

    class Afternoon(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock(STAMP)

    class Feed:
        def __init__(self):
            self.errors = {}
            self.sources = {"eastmoney-512800": {"retrieved_at": STAMP}}

        def read(self, key, url, params):
            assert key == "eastmoney-512800"
            return json.dumps(
                {"data": {"code": "512800", "klines": ["2025-07-01,1,2,3,1,500,7890"]}}
            )

    monkeypatch.setattr(quality, "datetime", Afternoon)
    path = {
        "rows": [
            dict(day=str(DAY - timedelta(days=n)), amount="10", price="2") for n in range(10, 0, -1)
        ],
        "conflicts": [],
    }
    quality.supplement(Feed(), {"paths": {"512800": path}}, DAY)
    assert path["rows"][-1]["day"] == str(DAY)
    assert path["rows"][-1]["amount"] == "7890"


@pytest.mark.parametrize(
    "case",
    ["month", "exact", "unavailable", "rate", "retry_after", "conflict", "missing", "mismatch"],
)
def test_turnover_retries_only_missing_service_windows(case):
    import httpx

    from investor_core.shadow_quality import fill_turnover_window

    end = date(2026, 12, 25)
    dates = [f"2026-12-{d}" for d in (14, 15, 16, 17, 18, 21, 22, 23, 24, 25)]
    points = {
        d: dict(day=d, price="2", amount=None, known_at="2026-12-25T15:01:00+08:00") for d in dates
    }
    calls = []

    class Feed:
        def __init__(self):
            self.sources = {}

        def read(self, key, url, params):
            calls.append(params["start"])
            assert params["end"] == "20261225"
            if len(calls) == 1 or (case == "exact" and len(calls) == 2) or case == "unavailable":
                r = httpx.Response(
                    429 if case == "rate" else 503,
                    request=httpx.Request("GET", url),
                    headers={"Retry-After": "60"} if case == "retry_after" else {},
                )
                r.raise_for_status()
            self.sources[key] = {"retrieved_at": "2026-12-25T16:00:00+08:00"}
            bars = [[d, "2", "2", "0", "0%", "1", "3", "10", "0.2"] for d in dates]
            if case == "conflict":
                bars[-1][2] = "3"
            if case == "missing":
                bars.pop()
            return json.dumps(
                [dict(code="cn_510300" if case == "mismatch" else "cn_512800", status=0, hq=bars)]
            )

    conflicts = []
    fill_turnover_window(Feed(), "512800", points, end, conflicts)
    assert (
        calls
        == ["20261210", "20261201", "20261214"][
            : {"rate": 1, "retry_after": 1, "exact": 3, "unavailable": 3}.get(case, 2)
        ]
    )
    assert conflicts == ([dates[-1]] if case == "conflict" else [])
    assert all(
        v["amount"] == ("2000.0" if case in {"month", "exact"} else None) for v in points.values()
    )
