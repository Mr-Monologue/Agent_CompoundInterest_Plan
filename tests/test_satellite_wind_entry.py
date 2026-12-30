"""Synthetic protected feed. No real credentials, external writes or paid requests."""

import json
from copy import deepcopy
from datetime import date, timedelta
from hashlib import sha256

import pytest
import test_satellite_s04_r1 as fixture
from test_satellite_s04_alice import sample_daily
from test_satellite_s04_entry import DAYS, STAMP, staged

from investor_core import wind_entry as entry
from investor_core.satellite_journal import open_book
from investor_core.satellite_radar import clock
from investor_core.shadow_entry import check_binding
from investor_core.shadow_store import pack, restore

CUT = clock(STAMP)


@pytest.fixture
def evidence(monkeypatch, tmp_path):
    draft = staged()
    monkeypatch.setenv("INVESTOR_WIND_LICENSE", "personal-local")
    monkeypatch.setattr(entry.wind, "_now", lambda: CUT + timedelta(hours=1))
    weekly = draft["shadow_plan"]["weekly"]
    amounts = {}
    for code, leg in zip(sorted(entry.wind.WEEKLY_CODES), weekly, strict=True):
        f = leg["instrument"]
        old = f["code"]
        f.update(code=code, source="profile-" + code)
        profile = draft["sources"].pop("profile-" + old)
        profile["url"] = profile["url"].replace(old, code)
        draft["sources"][f["source"]] = profile
        amounts[code] = leg["amount"]
    owner = tmp_path / "plan.json"
    owner.write_text(
        json.dumps(
            dict(
                amounts=amounts,
                channel="支付宝",
                weekday=2,
                known_at=draft["shadow_plan"]["known_at"],
            )
        )
    )
    monkeypatch.setenv("INVESTOR_SHADOW_WEEKLY", str(owner))
    checks = {}
    for code in draft["paths"]:
        folder = tmp_path / ("isolated-" + code)
        folder.mkdir(mode=0o700)
        doc = sample_daily()
        doc["data"]["rows"] = [[d, "2", "2", "3", "1", "2000", "1000", "2"] for d in DAYS]
        symbol = entry._symbol(code)
        args = entry.window._args(list(map(date.fromisoformat, DAYS)), symbol)
        body = json.dumps(
            dict(
                args=args,
                received=STAMP,
                result=dict(content=[dict(type="text", text=json.dumps(doc))]),
            )
        ).encode()
        (folder / (sha256(body).hexdigest() + ".json")).write_bytes(body)
        checks[code] = {
            "sina": {
                d: dict(
                    code=symbol,
                    source="sina",
                    close="2",
                    amount_cny="2000",
                    volume="1000",
                    basis="ETF_PRICE_ONLY",
                    known_at=STAMP,
                )
                for d in DAYS
            }
        }
    return draft, tmp_path, checks, "fixture", CUT


def nav(code):
    days = [CUT.date()]
    cols = [dict(name="基金代码"), dict(name="净值日期"), dict(name="单位净值", unit="元")]
    data = {"data": {"data": [dict(columns=cols, rows=[[code + ".OF", DAYS[-1], "1.2"]])]}}
    result = dict(content=[dict(type="text", text=json.dumps(data))])
    body = f"{code} 分红发放日 暂无分红信息 拆分详情 拆分折算比例 暂无拆分 分红送配公告".encode()
    actions = (
        dict(
            url=f"https://fundf10.eastmoney.com/fhsp_{code}.html",
            sha256=sha256(body).hexdigest(),
            retrieved_at=STAMP,
        ),
        body,
    )
    ref = {
        DAYS[-1]: dict(
            code=code, day=DAYS[-1], source="eastmoney", known_at=STAMP, nav="1.2", distribution="0"
        )
    }
    return result, days, ref, actions


def test_real_route_simulated(evidence, monkeypatch):
    draft, tmp_path, _, account, _ = evidence
    step = fixture.advance.__wrapped__(monkeypatch)
    root = tmp_path / "study"
    early = deepcopy(draft)
    stamp = "2026-12-28T14:00:00+08:00"
    monkeypatch.setattr(fixture, "STAMP", stamp)
    monkeypatch.setattr(fixture, "DAY", CUT.date())
    early["captured_at"] = stamp
    early["sources"] = {"fixture": dict(url="https://feed.invalid", retrieved_at=stamp)}
    early.pop("shadow_plan")
    for path in early["paths"].values():
        path["rows"] = []
    step(root, early)
    locked = entry.wind_close(*evidence)
    assert all(r["source"] == "wind-" + c for c, p in locked["paths"].items() for r in p["rows"])
    assert locked == entry.wind_close(*evidence)
    result = step(root, locked)
    assert result["forward"]["verified_days"] == 1
    assert result["forward"]["tracking_nav"]
    packet = entry.wind_confirmation(
        locked, account, CUT + timedelta(minutes=15), {c: nav(c) for c in entry.wind.WEEKLY_CODES}
    )
    settled = step(root, packet)
    assert settled["forward"]["verified_days"] == 1
    assert settled["original"] == result["original"]
    copy = tmp_path / "restored"
    restore(pack(root, public_only=True, allow_fixture=True), copy)
    assert open_book(copy)[1] == settled


@pytest.mark.parametrize("key", ["volume", "close", "amount_cny", "known_at", "code", "source"])
def test_conflict(evidence, key):
    evidence[2]["510300"]["sina"][DAYS[-1]][key] = (
        "2026-12-29T18:00:00+08:00" if key == "known_at" else "1"
    )
    with pytest.raises(ValueError):
        entry.wind_close(*evidence)


def test_robust_with_spread():
    assert entry._stable([(1, 2)] * 5 + [(3, 4)] * 5)
    assert not entry._stable([(1, 3)] * 5 + [(2, 4)] * 5)


def test_no_mixed_or_altered_quote(evidence):
    packet = entry.wind_close(*evidence)
    packet["paths"]["510300"]["rows"][0]["source"] = "sina-510300"
    packet["admission"]["close_binding"] = entry.review_id(packet, "fixture")
    with pytest.raises(ValueError):
        check_binding(packet, "fixture")
    with pytest.raises(ValueError):
        entry.verify_wind(evidence[0])


def test_no_net_on_missing(evidence):
    draft, root, checks, _, cut = evidence
    checks["510300"]["sina"].pop(DAYS[-1])
    with pytest.raises(ValueError):
        entry.wind_close(*evidence)
    assert len(entry.coverage(root, {"159253"}, cut)["159253"]) == 21
    assert not (root / "isolated-159253").exists()
    assert draft["basis"] == "TOTAL_RETURN"


def test_nav_conflict_and_timing(evidence):
    args = nav("014978")
    args[2][DAYS[-1]]["nav"] = "1.3"
    with pytest.raises(ValueError):
        entry.nav_path("014978", *args, CUT)
    with pytest.raises(ValueError):
        entry.nav_path("000032", *args, CUT)
    draft, root, checks, account, cut = evidence
    checks["510300"]["sina"][DAYS[-1]]["known_at"] = STAMP.replace("19:", "14:")
    with pytest.raises(ValueError):
        entry.wind_close(draft, root, checks, account, cut)


def test_incremental_nav_budget(monkeypatch, tmp_path):
    import httpx
    from test_satellite_s04_alice import isolated

    setup = isolated.__wrapped__(monkeypatch, tmp_path)
    monkeypatch.setattr(entry.wind, "_now", lambda: CUT)
    ledger = entry.wind.Points.create(tmp_path / "points.sqlite", 300)
    ledger.observe_gift(300, CUT, CUT + timedelta(hours=2))

    def reply(request):
        rpc = json.loads(request.content)
        assert "022463.OF" in rpc["params"]["arguments"]["question"]
        return httpx.Response(200, json=dict(jsonrpc="2.0", id=rpc["id"], result=nav("022463")[0]))

    calls = setup(reply)

    def read():
        return entry.wind.probe(
            ledger, "nav_series", start=CUT.date(), day=CUT.date(), fund="022463", verified_bound=1
        )

    assert entry.wind.nav_values(read(), [CUT.date()], "022463") == {DAYS[-1]: "1.2"}
    with pytest.raises(ValueError):
        read()
    assert len(calls) == 1


def test_single_nav_labeled_day_not_establishment():
    data, days, _, _ = nav("002340")
    doc = json.loads(data["content"][0]["text"])
    table = doc["data"]["data"][0]
    table["columns"].append(dict(name="基金成立日"))
    table["rows"][0].append("2001-01-01")

    def read(label):
        table["columns"][2]["name"] = label
        data["content"][0]["text"] = json.dumps(doc)
        return entry.wind.nav_values(data, days, "002340")

    assert read("2026年12月28日的单位净值") == {DAYS[-1]: "1.2"}
    with pytest.raises(ValueError):
        read("2026年12月27日的单位净值")
    table["columns"][1]["name"] = "成立日"
    with pytest.raises(ValueError):
        read("2026年12月28日的单位净值")


def test_dual_code_nav_is_only_a_candidate():
    data, days, reference, actions = nav("014978")
    doc = json.loads(data["content"][0]["text"])
    table = doc["data"]["data"][0]
    table["columns"][2]["name"] = "2026年12月28日单位净值"
    table["columns"].insert(0, dict(name="Wind代码"))
    table["rows"][0].insert(0, "014978.OF")
    table["rows"][0][1] = "014978"
    data["content"][0]["text"] = json.dumps(doc)
    assert entry.wind.nav_values(data, days, "014978") == {DAYS[-1]: "1.2"}
    ref = reference[DAYS[-1]]
    ref["day"] = "2026-12-27"
    with pytest.raises(ValueError):
        entry.nav_path("014978", data, days, reference, actions, CUT)
    table["rows"][0][0] = "000032.OF"
    data["content"][0]["text"] = json.dumps(doc)
    with pytest.raises(ValueError):
        entry.wind.nav_values(data, days, "014978")


def test_disclosure_clock():
    data, days, reference, actions = nav("014978")
    point = reference[DAYS[-1]]
    point.update(day=DAYS[-1], retrieved_at=STAMP, disclosed_at=STAMP, query_date=DAYS[-1])
    row = entry.nav_path("014978", data, days, reference, actions, CUT)["rows"][0]
    assert row["disclosed_at"] == STAMP and row["retrieved_at"] == STAMP
    point["manager"] = {"day": "2026-12-27", "nav": "1.2", "code": "014978"}
    with pytest.raises(ValueError):
        entry.nav_path("014978", data, days, reference, actions, CUT)
    point.pop("manager")
    point["disclosed_at"] = (CUT + timedelta(minutes=1)).isoformat()
    with pytest.raises(ValueError):
        entry.nav_path("014978", data, days, reference, actions, CUT)


def test_manager_required_for_disputed_price():
    result, _, reference, actions = nav("014978")
    stamp = "2026-12-30T11:00:00+08:00"
    day = "2026-12-29"
    result["content"][0]["text"] = result["content"][0]["text"].replace(DAYS[-1], day)
    fact = reference[DAYS[-1]]
    fact.update(day=day, known_at=stamp)
    actions[0].update(retrieved_at=stamp)
    args = ("014978", result, [date.fromisoformat(day)], {day: fact}, actions, clock(stamp))
    with pytest.raises(ValueError):
        entry.nav_path(*args)
    fact["manager"] = {**fact, "source": "manager"}
    assert entry.nav_path(*args)["rows"][0]["manager_verified"]
    fact["manager"]["nav"] = "1.1"
    with pytest.raises(ValueError):
        entry.nav_path(*args)
