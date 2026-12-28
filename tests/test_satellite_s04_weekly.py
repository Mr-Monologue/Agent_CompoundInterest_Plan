"""Synthetic instructions only. No real account or external I/O."""

from copy import deepcopy

import pytest
from test_satellite_s04_r1 import advance as advance
from test_satellite_s04_r1 import dividend_packet

from investor_core.shadow_store import pack, restore


def packet(i, blocked=()):
    raw = dividend_packet(i, False, {3: 10})
    original = raw.pop("original")
    base = raw["paths"].pop("000001")
    legs = []
    for n in range(4):
        code = str(800001 + n)
        path = deepcopy(base)
        path["code"] = code
        raw["paths"][code] = path
        f = deepcopy(original)
        f["code"] = code
        if n in blocked:
            f["terms"]["buy"] = False
            f["terms"]["public_status"] = "暂停申购"
        legs.append(dict(amount=str(10 * (n + 1)), instrument=f))
    raw["shadow_plan"] = dict(
        known_at=raw["shadow_plan"]["known_at"], weekly=legs, weekly_channel="支付宝", weekly_day=2
    )
    return raw


def regular(result):
    return result["comparison"]["paths"]["regular"]


def test_one_cash_four_legs(tmp_path, advance):
    root = tmp_path / "book"
    advance(root, packet(0))
    first = advance(root, packet(1, {1}))
    assert first == advance(root, packet(1, {1}))
    assert regular(first)["reserved"] == "80.00"
    assert regular(first)["cash"] == "9920.00"
    assert first["forward"]["admission"]["weekly_blocks"] == {"800002": "申赎受限"}
    second = advance(root, packet(2, {1}))
    assert regular(second)["equity"] == "9999.92"
    assert set(regular(second)["positions"]) == {"800001", "800003", "800004"}
    third = advance(root, packet(3))
    assert regular(third)["equity"] == "9999.92"
    saved = pack(root, public_only=True, allow_fixture=True)
    other = tmp_path / "other"
    restore(saved, other)
    assert advance(other, packet(3)) == third
    for i in range(4, 7):
        result = advance(other, packet(i))
    assert regular(result)["reserved"] == "100.00"
    assert regular(result)["cash"] == "9820.00"


def test_blocked_at_execution(tmp_path, advance):
    root = tmp_path / "book"
    advance(root, packet(0))
    assert regular(advance(root, packet(1)))["reserved"] == "100.00"
    r = regular(advance(root, packet(2, {0, 2})))
    assert r["cash"] == "9940.00"
    assert r["fees"] == "0.06"
    assert r["equity"] == "9999.94"


@pytest.mark.parametrize(
    "change",
    ["code", "amount", "day", "channel", "duplicate", "missing", "nan", "zero", "old", "priority"],
)
def test_lock(tmp_path, advance, change):
    root = tmp_path / "book"
    advance(root, packet(0))
    advance(root, packet(1))
    raw = packet(2)
    p = raw["shadow_plan"]
    legs = p["weekly"]
    if change == "amount":
        legs[0]["amount"] = "99"
    if change == "code":
        legs[0]["instrument"]["code"] = "710001"
    if change == "day":
        p["weekly_day"] = 1
    if change == "channel":
        p["weekly_channel"] = "different"
    if change == "duplicate":
        legs[1] = legs[0]
    if change == "missing":
        legs.pop()
    if change == "nan":
        legs[0]["amount"] = "NaN"
    if change == "zero":
        legs[0]["amount"] = "0"
    if change == "old":
        p["known_at"] = raw["captured_at"]
    if change == "priority":
        p["priority"] = ["800001"]
    with pytest.raises(ValueError):
        advance(root, raw)


def test_registered_weekly(tmp_path, monkeypatch):
    import json

    from investor_core.shadow_forward import check_mandate

    data = packet(1)
    p = data["shadow_plan"]
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            dict(
                known_at=p["known_at"],
                channel="支付宝",
                weekday=2,
                amounts={leg["instrument"]["code"]: leg["amount"] for leg in p["weekly"]},
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("INVESTOR_SHADOW_WEEKLY", raising=False)
    with pytest.raises(ValueError):
        check_mandate(data, None)
    monkeypatch.setenv("INVESTOR_SHADOW_WEEKLY", str(path))
    check_mandate(data, None)
    p["weekly"][1]["amount"] = "50"
    with pytest.raises(ValueError):
        check_mandate(data, None)
    with pytest.raises(ValueError):
        check_mandate({"shadow_plan": {"regular": {}}}, None)


def test_no_reallocation_and_no_backfill(tmp_path, advance):
    root = tmp_path / "root"
    advance(root, packet(0))
    raw = packet(1)
    raw["shadow_plan"]["weekly"][0]["instrument"]["terms"] = None
    raw["paths"]["800002"]["rows"].pop()
    result = advance(root, raw)
    assert regular(result)["reserved"] == "70.00"
    result = advance(root, packet(2))
    assert set(regular(result)["positions"]) == {"800003", "800004"}


def test_full_stop_not_lost(tmp_path, advance):
    root = tmp_path / "root"
    advance(root, packet(0))
    r = advance(root, packet(1, range(4)))
    assert regular(r)["cash"] == "10000.00"
    assert regular(r)["reserved"] == "0.00"
    assert r["forward"]["verified_days"] == 1
    assert len(r["forward"]["admission"]["weekly_blocks"]) == 4


def test_mixed_terms_rejected(tmp_path, advance):
    root = tmp_path / "root"
    advance(root, packet(0))
    raw = packet(1)
    fund = deepcopy(raw["shadow_plan"]["weekly"][0]["instrument"])
    fund["terms"]["buy"] = False
    raw["funds"].append(fund)
    with pytest.raises(ValueError, match="冲突"):
        advance(root, raw)


@pytest.mark.parametrize("unknown", [False, True])
def test_application_refused_before_delayed_price(tmp_path, advance, unknown):
    root = tmp_path / "book"
    for i in range(4):
        raw = packet(i, {0} if i == 2 else ())
        fund = raw["shadow_plan"]["weekly"][0]["instrument"]
        fund["terms"]["cutoff"] = "09:00"
        if unknown and i == 2:
            fund["terms"] = None
        result = regular(advance(root, raw))
        if i == 2:
            assert result["reserved"] == "0.00"
    assert result["cash"] == "9910.00"
    assert result["fees"] == "0.09"
    assert "800001" not in result["positions"]


def test_no_unregistered_seed(tmp_path, advance, monkeypatch):
    from unittest.mock import Mock

    from investor_core.shadow_store import seed

    monkeypatch.delenv("INVESTOR_SHADOW_WEEKLY", raising=False)
    root = tmp_path / "book"
    advance(root, packet(0))
    advance(root, packet(1))
    store = Mock()
    store.read.return_value = None
    with pytest.raises(ValueError, match="周定投"):
        seed(store, root)
    store.put.assert_not_called()
