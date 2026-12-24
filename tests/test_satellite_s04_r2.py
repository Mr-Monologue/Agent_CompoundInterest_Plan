"""S04-R2 owner examples. All inputs and object transports are artificial."""

import gzip
import json
import sys
from decimal import Decimal as D

import pytest
from test_satellite_s04_r1 import advance as advance_fixture
from test_satellite_s04_r1 import dividend_packet

from investor_core import daily_client, shadow_daily
from investor_core.personal_advice import save_once
from investor_core.shadow_store import Local, checkout, pack, seed

advance = advance_fixture
EARLY = "2025-07-02"
LATE = "2025-07-07"


def prices(i, dates, ex, corrected, *, rolling=False, second=False):
    raw = dividend_packet(i, rolling, {ex: 10, **({7: 9} if second else {})})
    raw["shadow_plan"]["regular"]["dates"] = dates
    for code in ("000001", "900003"):
        for row in raw["paths"][code]["rows"]:
            if corrected and row["distribution"] == "10":
                row.update(distribution="11", known_at=raw["captured_at"])
    return raw


@pytest.mark.parametrize(
    "dates,ex,expected",
    [
        ([EARLY], 3, "10008.99"),
        ([LATE], 3, "9999.00"),
        ([EARLY, LATE], 3, "10007.99"),
        ([LATE], 1, "9999.00"),
    ],
)
def test_rights_per_lot(tmp_path, advance, dates, ex, expected):
    both = []
    for late in (False, True):
        root = tmp_path / str(late)
        for i in range(21):
            result = advance(root, prices(i, dates, ex, not late))
        if late:
            corrected = prices(20, dates, ex, True)
            old = result
            result = advance(root, corrected)
            assert result["previous"] == old["record"]
            assert result["original"] == old["original"]
            assert advance(root, corrected) == result
        review = result["forward"]["four_weeks"]["comparison"]
        assert review["end"] == "2025-07-29"
        both.append({k: v["equity"] for k, v in review["paths"].items()})
    for style in ("dynamic", "staged"):
        assert [r[style] for r in both] == (["9998.00"] * 2 if ex == 1 else ["10017.98"] * 2)
    assert [r["regular"] for r in both] == [expected] * 2


class Memory:
    def __init__(self):
        self.writes = []

    def read(self):
        return (self.writes[-1], str(len(self.writes))) if self.writes else None

    def put(self, body, expected):
        self.writes.append(body)


ORDER = dict(order_id="FAKE-ORDER-ONLY", customer_id="fake", trade_date=EARLY, amount_cny="321.00")
URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"


@pytest.mark.parametrize("kind", ["orders", "receipt", "cache", "unknown", "source", "public"])
def test_seed_order_barrier(tmp_path, monkeypatch, advance, kind):
    root = tmp_path / "book"
    raw = prices(0, [EARLY], 3, False)
    if kind == "orders":
        raw["metadata"] = {"orders": [ORDER]}
    if kind == "receipt":
        raw["metadata"] = {"receipt": ORDER}
    if kind == "unknown":
        raw["metadata"] = {"undocumented": "opaque"}
    if kind == "source":
        raw["sources"]["fixture"]["url"] = "https://unknown.invalid/feed"
    advance(root, raw)
    if kind == "cache":
        save_once(
            root / "cache" / "sample.json", dict(source={"url": URL}, raw=json.dumps([ORDER]))
        )
    if kind == "public":
        bars = [dict(day=EARLY, open=100, close=100, high=100, low=100, volume=200)]
        save_once(root / "cache" / "daily.json", dict(source={"url": URL}, raw=json.dumps(bars)))
    advance(root, prices(1, [EARLY], 3, False))
    local = Local(tmp_path / "local.sqlite")
    seed(local, root)
    assert local.read()[0] == pack(root)
    store = Memory()
    monkeypatch.setattr(shadow_daily, "PrivateObject", lambda url: store)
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
        assert kind != "public" and exc.code == 2
    if kind == "public":
        assert len(store.writes) == 1
        with checkout(store) as restored:
            assert not (restored / "cache" / "daily.json").exists()
            assert (root / "cache" / "daily.json").is_file()
            advance(restored, prices(2, [EARLY], 3, False))
        assert len(store.writes) == 2
        with pytest.raises(ValueError), checkout(store) as restored:
            save_once(
                restored / "cache" / "sample.json",
                dict(source={"url": URL}, raw=json.dumps([ORDER])),
            )
        assert len(store.writes) == 2
    else:
        leaked = any(b"FAKE-ORDER-ONLY" in gzip.decompress(body[32:]) for body in store.writes)
        assert (len(store.writes), leaked) == (0, False)


def cycle(i, late):
    raw = prices(i, [EARLY, LATE], 1, not late or i >= 15, rolling=late, second=True)
    for code in ("900002", "900003"):
        rows = raw["paths"][code]["rows"]
        for j, row in enumerate(rows, i + 1 - len(rows)):
            if code == "900002" and j >= 12:
                row["price"] = "130"
            elif code == "900003" and 3 <= j <= 6:
                row["price"] = ["112.5", "126", "113.4", "110.7"][j - 3]
    return raw


def test_partial_full_reentry_and_reviews(tmp_path, advance):
    summaries = []
    for late in (False, True):
        root = tmp_path / str(late)
        for i in [*range(21), 28, 43, 59, 60, 61, 62]:
            r = advance(root, cycle(i, late))
            if i == 14:
                locked = [
                    [(o["pricing"], o["units"], o["net"]) for o in run["exits"]]
                    for run in r["projection"]["independent"][0]["runs"]
                ]
                assert [len(x) for x in locked] == [1, 2]
        first, second = r["projection"]["independent"]
        assert first["control_end"] and not second["control_end"]
        staged = first["runs"][1]
        # The second dividend is earned by just the unsold half.
        for order, nav in zip(staged["exits"], ["110.7", "81"], strict=True):
            assert round(D(order["units"]) * D(nav) * D(".995"), 2) == D(order["net"])
        assert pack(root, public_only=True, allow_fixture=True)
        assert [
            list((o["pricing"], o["units"], o["net"]) for o in run["exits"])
            for run in first["runs"]
        ] == locked
        for run in first["runs"]:
            assert run["horizon_complete"]
            assert all(o["review_status"] == "已评价" for o in run["exits"])
        assert set(second["signal"]["allocation"].values()) == {"预留"}
        assert all(run["account_end"] == "9998.00" for run in second["runs"])
        summaries.append(
            (first["runs"], second["runs"], r["comparison"], r["forward"]["four_weeks"])
        )
    assert summaries[0] == summaries[1]


@pytest.mark.parametrize("location", ["state", "report", "cache", "series", "snapshot", "source"])
def test_increment_rejected_before_write(tmp_path, advance, monkeypatch, location):
    from investor_core import satellite_journal as journal

    root = tmp_path / "study"
    advance(root, prices(0, [EARLY], 3, False))
    store = Memory()
    seed(store, root)
    with pytest.raises(ValueError), checkout(store) as book:
        raw = prices(1, [EARLY], 3, False)
        if location == "state":
            publish = journal.publish

            def record(path, state, result):
                state["metadata"] = {"receipt": ORDER}
                publish(path, state, result)

            monkeypatch.setattr(journal, "publish", record)
        if location == "report":
            report = journal.report

            def annotate(result, state):
                report(result, state)
                result["brief"]["metadata"] = {"orders": [ORDER]}

            monkeypatch.setattr(journal, "report", annotate)
        if location == "cache":
            save_once(
                book / "cache" / "nested.json",
                dict(source={"url": URL}, raw=json.dumps({"data": [json.dumps(ORDER)]})),
            )
        if location == "series":
            save_once(book / "series" / "900003" / "sample.json", dict(rows=[ORDER]))
        if location == "snapshot":
            raw["paths"]["900003"]["rows"][0]["metadata"] = ORDER
        if location == "source":
            raw["sources"]["fixture"]["url"] = "https://quotes.sina.cn/unknown"
        advance(book, raw)
    assert len(store.writes) == 1
    with checkout(store) as book:
        assert journal.open_book(book)[1]["sequence"] == 1


def test_review_uses_sold_units_and_only_later_dividends(tmp_path, advance):
    root = tmp_path / "sold"
    for i in [*range(15), 28]:
        r = advance(root, cycle(i, False))
    first, second = r["projection"]["independent"][0]["runs"][1]["exits"]
    revised = cycle(28, False)
    row = revised["paths"]["900003"]["rows"][27]
    row.update(distribution="10", known_at=revised["captured_at"])
    after = advance(root, revised)
    a, b = after["projection"]["independent"][0]["runs"][1]["exits"]
    for old, new in [(first, a), (second, b)]:
        for k in ("pricing", "net", "units", "fee", "review_on"):
            assert old[k] == new[k]
    assert first["net_vs_hold_cny"] != a["net_vs_hold_cny"]
    assert second["net_vs_hold_cny"] == b["net_vs_hold_cny"]
    assert (
        after["comparison"]["paths"]["staged"]["equity"]
        == r["comparison"]["paths"]["staged"]["equity"]
    )
