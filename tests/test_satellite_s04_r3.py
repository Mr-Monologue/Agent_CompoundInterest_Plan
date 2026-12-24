"""Late dividend evidence and public archive boundaries. Only artificial transports."""

from decimal import ROUND_HALF_UP
from decimal import Decimal as D

import pytest
from test_satellite_s04_r1 import advance as advance
from test_satellite_s04_r2 import EARLY, LATE, URL, Memory, prices

from investor_core.shadow_store import checkout, pack, seed


def packet(i, corrected=10, subsequent=False):
    raw = prices(i, [EARLY, LATE], 3, False)
    for j, row in enumerate(raw["paths"]["900003"]["rows"], -20):
        if j == 3 and corrected != 10:
            row.update(distribution=str(corrected), known_at=raw["captured_at"])
        if 4 <= j <= 7:
            row["price"] = ["112.5", "126", "113.4", "110.7"][j - 4]
        if j >= 8 and subsequent:
            row.update(price="81", distribution="9" if j == 8 else "0")
    return raw


def staged(r):
    return r["projection"]["independent"][0]["runs"][1]


@pytest.mark.parametrize("cash", [11, 9, 10])
@pytest.mark.parametrize("subsequent", [False, True])
def test_correct_between_sales(tmp_path, advance, cash, subsequent):
    root = tmp_path / "book"
    for i in range(8):
        first = advance(root, packet(i))
    locked = staged(first)["exits"][0]
    assert D(locked["units"]) == D("11.1")
    expected = D("19.98") * (1 + D(cash) / 90) - D("11.1")
    if subsequent:
        expected *= 1 + D(9) / 81
    nav = D(81 if subsequent else 90)
    correction = packet(8, cash, subsequent)
    revised = advance(root, correction)
    assert revised == advance(root, correction)
    row = staged(revised)["ledger"][-1]
    assert abs(D(row["units"]) - expected) < D("1e-20")
    assert D(row["market"]) == round(expected * nav, 2)
    assert revised["projection"]["curves"]["staged"][-1]["market"] == row["market"]
    for i in range(9, 12):
        result = advance(root, packet(i, cash, subsequent))
    previous, final = staged(result)["exits"]
    for key in ("pricing", "units", "net", "fee"):
        assert previous[key] == locked[key]
    assert previous["available"] == "2025-07-14"
    assert abs(D(final["units"]) - expected) < D("1e-20")
    assert D(final["net"]) == (expected * nav * D(".995")).quantize(
        D(".01"), rounding=ROUND_HALF_UP
    )
    assert D(staged(result)["ledger"][-1]["units"]) == 0
    # A new correction after liquidation cannot reopen this position.
    after = staged(advance(root, packet(12, 12, subsequent)))
    assert D(after["ledger"][-1]["units"]) == 0
    assert after["ledger"][-1]["cash"] == staged(result)["ledger"][-1]["cash"]


@pytest.mark.parametrize("increment", [False, True])
@pytest.mark.parametrize("kind", ["note", "source", "amount", "unrelated", "valid"])
def test_archive_boundary(tmp_path, advance, increment, kind):
    root = tmp_path / "book"
    store = Memory()
    if increment:
        advance(root, packet(0))
        seed(store, root)
    original = store.writes.copy()
    raw = packet(int(increment))
    last = raw["paths"]["900003"]["rows"][-1]
    if kind == "note":
        raw["funds"][0]["terms"]["public_status"] = "申购已确认, 订单号 FICTIONAL, 实付 123.45 元"
    else:
        last["amount_source" if kind == "amount" else "source"] = "sina-900003"
        if kind in ("unrelated", "valid"):
            symbol = "sz900003" if kind == "valid" else "sz900004"
            raw["sources"]["sina-900003"] = {
                "url": URL + "?symbol=" + symbol + "&scale=240&ma=no&datalen=120",
                "retrieved_at": raw["captured_at"],
                "sha256": "a" * 64,  # artificial public receipt digest
            }

    def write():
        if increment:
            with checkout(store) as book:
                advance(book, raw)
        else:
            advance(root, raw)
            assert pack(root)
            seed(store, root)

    if kind == "valid":
        write()
        assert len(store.writes) == len(original) + 1
    else:
        with pytest.raises(ValueError, match="阻止外传"):
            write()
        assert store.writes == original


def test_quote_archive_accepts_public_excerpt():
    import json
    from pathlib import Path

    from investor_core.shadow_archive import validate_file

    path = Path(__file__).parent / "fixtures" / "s02_public_20261222.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("excerpt_of")
    name = "book/snapshots/" + "a" * 24 + ".json"
    assert validate_file(name, json.dumps({"raw": data}))


def test_unknown_series_cannot_borrow_previous_registry(tmp_path, advance):
    from investor_core.personal_advice import save_once

    root = tmp_path / "book"
    advance(root, packet(0))
    store = Memory()
    seed(store, root)
    with pytest.raises(ValueError, match="阻止外传"), checkout(store) as book:
        series = packet(1)["paths"]["900003"]
        series["rows"][-1]["source"] = "sohu-900003"
        save_once(book / "series" / "900003" / "2025-07-02.json", series)
    assert len(store.writes) == 1
