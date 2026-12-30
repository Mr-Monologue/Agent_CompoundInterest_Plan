from datetime import date
from hashlib import sha256

import pytest

from investor_core.satellite_radar import clock
from investor_core.shadow_entry import total_return_window
from investor_core.wind_window import sessions

STAMP = "2026-12-28T19:00:00+08:00"
DAYS = list(map(str, sessions(date(2026, 12, 28))))


def inputs():
    bars = {d: dict(close="2", low="1", high="3", volume="1000") for d in DAYS}
    path = dict(
        code="510300",
        conflicts=[],
        rows=[dict(day=d, price="2", amount="2000", source="sohu-510300") for d in DAYS],
    )
    sources = {
        "sina-510300": "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol=sh510300&scale=240&ma=no&datalen=120",
        "sohu-510300": "https://q.stock.sohu.com/hisHq?code=cn_510300&start=20261214&end=20261228&stat=0&order=D&period=d&rt=json",
    }
    refs = {k: dict(url=v, sha256="a" * 64, retrieved_at=STAMP) for k, v in sources.items()}
    actions = dict(
        url="https://fundf10.eastmoney.com/fhsp_510300.html", sha256="b" * 64, retrieved_at=STAMP
    )
    return path, bars, refs, actions, []


def test_window_rebinds_actual_sources():
    args = inputs()
    path = total_return_window(*args, clock(STAMP))
    assert path["basis"] == "TOTAL_RETURN"
    assert len(path["rows"]) == 21
    assert path["rows"][0]["source"] == "sina-510300"
    assert "amount" not in path["rows"][0]
    assert path["rows"][-1]["amount_source"] == "sohu-510300"
    assert all(r["price"] == "2" for r in path["rows"])
    assert args[0]["rows"][0]["source"] == "sohu-510300"


@pytest.mark.parametrize(
    "fault", ["wrong_code", "conflict", "future", "amount", "missing", "action", "range"]
)
def test_window_refuses_incomplete_evidence(fault):
    path, bars, refs, actions, div = inputs()
    if fault == "wrong_code":
        actions["url"] = actions["url"].replace("510300", "510500")
    if fault == "conflict":
        bars[DAYS[0]]["close"] = "2.1"
    if fault == "future":
        actions["retrieved_at"] = STAMP.replace("19:", "20:")
    if fault == "amount":
        path["rows"][-1]["amount"] = "3500"
    if fault == "missing":
        del bars[DAYS[1]]
    if fault == "action":
        div.append(dict(ex_date=DAYS[-1], cash_per_unit="0.1"))
    if fault == "range":
        refs["sohu-510300"]["url"] = refs["sohu-510300"]["url"].replace("1214", "1220")
    with pytest.raises(ValueError):
        total_return_window(path, bars, refs, actions, div, clock(STAMP))


def staged():
    from investor_core.satellite_sources import PANEL
    from investor_core.shadow_entry import prepare_close
    from investor_core.shadow_quality import calendar

    notice = calendar(date(2026, 12, 28))
    raw = dict(
        mode="PUBLIC",
        basis="ETF_PRICE_ONLY",
        captured_at=STAMP,
        sources={},
        paths={},
        directions={},
        funds=[],
        calendar_basis=notice["source"],
        holidays=notice["holidays"],
        directory=dict(period="2026-09-30", previous="2026-06-30", known_at=STAMP),
        reference="510300",
        gaps={"sohu-510300": "HTTPStatusError"},
        admission={"live": True},
    )
    prices = {}
    actions = {}
    for code, (category, name) in PANEL.items():
        path, bars, refs, receipt, _ = inputs()
        path.update(code=code, currency="CNY", calendar="CN")
        for z in path["rows"]:
            z["source"] = "sohu-" + code
        raw["paths"][code] = path
        raw["directions"][code] = dict(category=category, name=name)
        for k, v in refs.items():
            v["url"] = v["url"].replace("510300", code)
            raw["sources"][k.replace("510300", code)] = v
        prices[code] = bars
        receipt["url"] = receipt["url"].replace("510300", code)
        body = (
            f"{code} 分红发放日 暂无分红信息 拆分详情 拆分折算比例 暂无拆分 分红送配公告".encode()
        )
        receipt["sha256"] = sha256(body).hexdigest()
        actions[code] = (receipt, body)
    owner = dict(
        amounts={str(810000 + i): "10" for i in range(4)},
        channel="支付宝",
        weekday=2,
        known_at="2026-12-28T10:00:00+08:00",
    )
    profiles = {
        c: dict(
            url=f"https://fundf10.eastmoney.com/jbgk_{c}.html", sha256="b" * 64, retrieved_at=STAMP
        )
        for c in owner["amounts"]
    }
    return prepare_close(raw, prices, actions, owner, profiles, clock(STAMP))


def test_stage_never_grants_permissions():
    from investor_core.shadow_entry import check_binding, close_review
    from investor_core.shadow_forward import admit

    draft = staged()
    assert "admission" not in draft
    review = close_review(draft, clock(STAMP))
    assert review["calendar_verified"] and review["complete_close"]
    assert not review["archive_allowed"]
    assert len(review["missing_nav"]) == 4
    assert all(review["trades"].values())
    with pytest.raises(ValueError):
        admit(draft, clock(STAMP))
    with pytest.raises(ValueError):
        check_binding(draft, "fixture")


def test_review_scope_and_tamper():
    from test_satellite_s04_data import allowed

    from investor_core.shadow_entry import check_binding, review_id
    from investor_core.shadow_forward import admit

    draft = staged()
    draft["admission"] = {**allowed()["admission"], "known_at": STAMP}
    with pytest.raises(ValueError):
        check_binding(draft, "fixture")
    draft["admission"]["close_binding"] = review_id(draft, "fixture")
    check_binding(draft, "fixture")
    assert admit(draft, clock(STAMP))["weekly_day"] == 2
    with pytest.raises(ValueError):
        check_binding(draft, "other")
    draft["paths"]["510300"]["rows"][0]["price"] = "1"
    with pytest.raises(ValueError):
        check_binding(draft, "fixture")


def test_same_monday_window_after_sunday_failure():
    import json

    from investor_core.shadow_quality import fill_turnover_window

    points = {d: dict(day=d, price="2", known_at=STAMP) for d in DAYS[-10:]}

    class Feed:
        def __init__(self):
            self.sources = {}

        def read(self, key, url, params):
            assert params["start"] == "20261214"
            self.sources[key] = dict(retrieved_at=STAMP)
            bars = [[d, "2", "2", "0", "0%", "1", "3", "10", "0.2"] for d in DAYS[-11:]]
            return json.dumps([dict(code="cn_510300", status=0, hq=bars)])

    fill_turnover_window(Feed(), "510300", points, date(2026, 12, 28), [])
    assert all(r["amount"] == "2000.0" for r in points.values())


@pytest.mark.parametrize("legacy", [False, True])
def test_bound_archive_round_trip(tmp_path, monkeypatch, legacy):
    from copy import deepcopy

    import test_satellite_s04_r1 as fixture
    from test_satellite_s04_data import allowed

    from investor_core import satellite_journal, shadow_forward
    from investor_core.satellite_journal import open_book
    from investor_core.shadow_entry import review_id
    from investor_core.shadow_store import pack, restore

    step = fixture.advance.__wrapped__(monkeypatch)
    root = tmp_path / "study"
    draft = staged()
    early = deepcopy(draft)
    stamp = "2026-12-28T14:00:00+08:00"
    monkeypatch.setattr(fixture, "STAMP", stamp)
    monkeypatch.setattr(fixture, "DAY", date(2026, 12, 28))
    early["captured_at"] = stamp
    early["sources"] = {"fixture": {"url": "https://feed.invalid", "retrieved_at": stamp}}
    early.pop("shadow_plan")
    for path in early["paths"].values():
        path["rows"] = []
    step(root, early)
    draft["admission"] = {**allowed()["admission"], "known_at": STAMP}
    draft["admission"]["close_binding"] = review_id(draft, "fixture")
    if legacy:
        with monkeypatch.context() as old:

            def original_gate(state, result, *args):
                shadow_forward.verified(state, result, *args)
                result["forward"].pop("dependency_rule")
                result["forward"].pop("tracking_nav")
                state.pop("tracking_nav")

            old.setattr(
                shadow_forward,
                "dependencies",
                lambda state, raw, result, day: (
                    set(raw["paths"])
                    | {leg["instrument"]["code"] for leg in raw["shadow_plan"]["weekly"]}
                ),
            )
            old.setattr(satellite_journal, "verified", original_gate)
            prior = step(root, draft)
        assert prior["forward"]["verified_days"] == 0
        before = open_book(root)[0]
        with pytest.raises(ValueError):
            satellite_journal.review_cash_lock(root, "unrelated")
        result = satellite_journal.review_cash_lock(root, "fixture")
        assert result["previous"] == prior["record"]
        assert result == satellite_journal.review_cash_lock(root, "fixture")
        assert open_book(root)[0]["decisions"] == before["decisions"]
    else:
        result = step(root, draft)
    assert result["forward"]["verified_days"] == 1
    assert result["forward"]["tracking_nav"]
    assert result["original"] and step(root, draft) == result
    copy = tmp_path / "restored"
    restore(pack(root, public_only=True, allow_fixture=True), copy)
    assert open_book(copy)[1] == result


def test_disclosure_body_and_dates():

    from investor_core.shadow_entry import action_evidence

    receipt = inputs()[3]

    def read(text):
        body = (
            "510300 分红发放日 " + text + " 拆分详情 拆分折算比例 暂无拆分 分红送配公告"
        ).encode()
        receipt["sha256"] = sha256(body).hexdigest()
        return action_evidence("510300", body, receipt, clock(STAMP))[1]

    assert not read("暂无分红信息")
    assert read("2026年 2026-12-01 2026-12-02 每10份派现金1元")
    with pytest.raises(ValueError):
        read("2026年 格式变化")
    with pytest.raises(ValueError):
        action_evidence("510300", b"modified", receipt, clock(STAMP))


def test_one_candidate_cannot_block_weekly(tmp_path, monkeypatch):
    import test_satellite_s04_r1 as fixture
    from test_satellite_s04_weekly import packet, regular

    step = fixture.advance.__wrapped__(monkeypatch)
    root = tmp_path / "study"
    step(root, packet(0))
    raw = packet(1)
    candidate = raw["funds"][0]
    candidate["terms"] = None
    result = step(root, raw)
    assert candidate["code"] in result["forward"]["admission"]["satellite_blocks"]
    assert regular(result)["reserved"] == "100.00"
