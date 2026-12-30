"""Controlled timestamps and isolated storage, never real observations."""

import pytest
from test_satellite_s04_weekly import advance as advance
from test_satellite_s04_weekly import packet, regular

from investor_core.satellite_journal import open_book
from investor_core.shadow_daily import QUESTIONS, answer
from investor_core.shadow_store import pack, restore


def late(i, code="800001"):
    raw = packet(i)
    raw["paths"][code]["rows"].pop()
    return raw


def test_late_nav_cannot_reopen_wednesday(tmp_path, advance):
    root = tmp_path / "first"
    advance(root, packet(0))
    first = advance(root, late(1))
    day = first["valuation"]
    assert first["forward"]["verified_days"] == 0
    assert first["forward"]["pending_valuation"][day] == {"800001": "UNIT_NAV"}
    assert "待确认" in answer(first, QUESTIONS[0], "test", open_book(root)[0])["display_text"]
    assert regular(first)["reserved"] == "90.00"
    other = tmp_path / "other"
    restore(pack(root, public_only=True, allow_fixture=True), other)
    update = packet(1)
    update["captured_at"] = day + "T21:00:00+08:00"
    update["paths"]["800001"]["rows"][-1]["known_at"] = update["captured_at"]
    confirmed = advance(other, update)
    assert confirmed["original"] == first["original"]
    assert confirmed["revision"] is None
    assert regular(confirmed) == regular(first)
    assert confirmed["forward"]["evidence"] == {day: first["evidence_id"]}
    assert confirmed["forward"]["confirmed_by"] == {day: confirmed["evidence_id"]}
    assert advance(other, update) == confirmed
    assert "800001" not in regular(advance(other, packet(2)))["positions"]
    pack(other, public_only=True, allow_fixture=True)


def test_delayed_pricing_confirms_original_and_not_missed_day(tmp_path, advance):
    root = tmp_path / "study"
    advance(root, packet(0))
    advance(root, packet(1))
    pending = advance(root, late(2))
    assert pending["forward"]["verified_days"] == 1
    assert regular(pending)["equity"] is None
    assert advance(root, late(2)) == pending
    result = advance(root, packet(4))
    assert result["forward"]["verified_days"] == 3
    assert "2025-07-04" not in result["forward"]["evidence"]
    assert result["forward"]["evidence"][pending["valuation"]] == pending["evidence_id"]
    assert result["forward"]["confirmed_by"][pending["valuation"]] == result["evidence_id"]
    assert regular(result)["fees"] == "0.10"
    assert open_book(root)[0]["decisions"][pending["valuation"]] == pending["original"]


def test_satellite_and_permissions(tmp_path, advance):
    root = tmp_path / "study"
    advance(root, packet(0))
    first = advance(root, late(1, "900003"))
    assert first["forward"]["verified_days"] == 0
    assert first["original"]["orders"] == []
    for k in ("archive_allowed", "channels_verified", "disclosures_verified"):
        raw = packet(2)
        raw["admission"][k] = False
        with pytest.raises(ValueError):
            advance(root, raw)
    assert open_book(root)[1] == first
    result = advance(root, packet(2))
    assert result["forward"]["verified_days"] == 2
    assert all(s["day"] != first["valuation"] for s in open_book(root)[0]["signals"])


def test_morning_receipt_cannot_open_new_session(tmp_path, advance):
    root = tmp_path / "study"
    advance(root, packet(0))
    advance(root, packet(1))
    prior = advance(root, late(2))
    before = open_book(root)[0]
    raw = packet(2)
    raw["captured_at"] = "2025-07-04T09:00:00+08:00"
    raw["paths"]["800001"]["rows"][-1]["known_at"] = raw["captured_at"]
    with pytest.raises(ValueError):
        advance(root, raw)
    raw["admission"]["valuation_only"] = True
    result = advance(root, raw)
    assert result["original"] is result["revision"] is None
    assert result["forward"]["verified_days"] == 2
    assert result["forward"]["confirmed_by"][prior["valuation"]] == result["evidence_id"]
    assert regular(result)["fees"] == "0.10"
    after = open_book(root)[0]
    for key in ("decisions", "decision_days", "days", "channels", "signals"):
        assert after[key] == before[key]
    assert advance(root, raw) == result
    pack(root, public_only=True, allow_fixture=True)
    assert advance(root, packet(3))["forward"]["verified_days"] == 3


def test_pending_nav_does_not_accept_incomplete_or_future_receipt(tmp_path, advance):
    root = tmp_path / "study"
    advance(root, packet(0))
    first = advance(root, late(1))
    for change in ("future", "distribution", "conflict"):
        raw = packet(1)
        series = raw["paths"]["800001"]
        if change == "future":
            series["rows"][-1]["known_at"] = "2025-07-02T22:00:00+08:00"
        elif change == "distribution":
            del series["rows"][-1]["distribution"]
        else:
            series["conflicts"] = [first["valuation"]]
        result = advance(root, raw)
        assert result["forward"]["verified_days"] == 0
    assert advance(root, packet(2))["forward"]["verified_days"] == 2


def test_partial_confirmation_and_four_week_anchor(tmp_path, advance):
    root = tmp_path / "study"
    advance(root, packet(0))
    raw = late(1)
    raw["paths"]["800002"]["rows"].pop()
    day = raw["captured_at"][:10]
    first = advance(root, raw)
    assert len(first["forward"]["pending_valuation"][day]) == 2
    for i in range(2, 21):
        raw = packet(i)
        rows = raw["paths"]["800002"]["rows"]
        rows[:] = [r for r in rows if r["day"] != day]
        latest = advance(root, raw)
        assert latest["forward"]["pending_valuation"] == {day: {"800002": "UNIT_NAV"}}
    review = latest["forward"]["four_weeks"]
    assert review["start"] == day and review["missing"] == [day]
    assert review["comparison"] is None
    finished = advance(root, packet(21))
    assert finished["forward"]["verified_start"] == day
    assert finished["forward"]["four_weeks"]["comparison"]["end"] == "2025-07-29"
    assert finished["forward"]["evidence"][day] == first["evidence_id"]
    pack(root, public_only=True, allow_fixture=True)


def test_receipt_without_lock_or_fresh_evidence_rejected(tmp_path, advance):
    root = tmp_path / "study"
    advance(root, packet(0))
    raw = packet(1)
    raw["admission"]["valuation_only"] = True
    with pytest.raises(ValueError):
        advance(root, raw)
    advance(root, late(1))
    raw["admission"]["archive_allowed"] = False
    with pytest.raises(ValueError):
        advance(root, raw)
    raw = late(1)
    raw["admission"]["valuation_only"] = True
    with pytest.raises(ValueError):
        advance(root, raw)
    assert len(list((root / "snapshots").glob("*.json"))) == 2


def test_late_provisional_series_cannot_settle(tmp_path, advance):
    root = tmp_path / "study"
    advance(root, packet(0))
    first = advance(root, late(1))
    raw = packet(1)
    raw["captured_at"] = "2025-07-03T09:00:00+08:00"
    raw["admission"]["valuation_only"] = True
    raw["paths"]["800001"]["final"] = False
    with pytest.raises(ValueError):
        advance(root, raw)
    assert open_book(root)[1] == first


def test_unavailable_leg_is_tracking_until_held(tmp_path, advance):
    root = tmp_path / "book"
    advance(root, packet(0))
    raw = packet(1, {1})
    raw["paths"]["800002"]["rows"].pop()
    result = advance(root, raw)
    assert result["forward"]["verified_days"] == 1
    assert result["forward"]["tracking_nav"] == {result["valuation"]: {"800002": "UNIT_NAV"}}
    assert regular(result)["reserved"] == "80.00"
    second = advance(root, packet(2))
    assert not second["forward"]["tracking_nav"]
    third = advance(root, late(3))
    assert third["forward"]["verified_days"] == 2
    assert third["forward"]["pending_valuation"][third["valuation"]] == {"800001": "UNIT_NAV"}
    assert third["comparison"]["paths"]["regular"]["equity"] is None
    assert advance(root, packet(4))["forward"]["verified_days"] == 4
