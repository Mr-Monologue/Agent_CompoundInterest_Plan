import json
import os
from pathlib import Path

import pytest

from investor_core.weekly_fund_study import study


def test_common_valuation_windows_do_not_use_a_later_nav_or_us_close():
    from investor_core.market_observation import ObservationPacket
    from investor_core.weekly_fund_study import _nasdaq_common_windows

    def series(key, basis, currency, end, value):
        return {"id": key, "name": key, "basis": basis, "currency": currency,
                "closes": [{"date": "2026-11-20", "value": "100", "source_id": "s"},
                           {"date": end, "value": value, "source_id": "s"}]}

    fund = series("fund-040046", "UNIT_NAV", "CNY", "2026-11-26", "104")
    fund["closes"].append({"date": "2026-11-25", "value": "103", "source_id": "s"})
    target = series("fund-159632", "UNIT_NAV", "CNY", "2026-11-26", "105")
    ndx = series("nasdaq100", "PRICE_INDEX", "USD", "2026-11-25", "102")
    ndx["closes"].append({"date": "2026-11-27", "value": "120", "source_id": "s"})
    rate = series("usd-cny", "FX_RATE", "CNY/USD", "2026-11-25", "101")
    packet = {"title": "synthetic", "period_start": "2026-11-20", "period_end": "2026-11-27",
              "as_of": "2026-11-30", "previous_session": "2026-11-25",
              "sources": [{"id": "s", "url": "https://example.org", "publisher": "test",
                           "accessed_on": "2026-11-30", "published_on": None}]}
    domestic = ObservationPacket.model_validate(dict(packet, series=[fund, target]))
    overseas = ObservationPacket.model_validate(dict(packet, series=[ndx, rate]))
    etf, index = _nasdaq_common_windows(domestic, overseas)
    assert "至 2026-11-26" in etf and "-1.0000" in etf
    assert "至 2026-11-25" in index and "-0.0200" in index


def test_real_packet_and_deduplication(request):
    packet = os.environ.get("WEEKLY_FUND_PACKET")
    baseline = os.environ.get("WEEKLY_FUND_BASELINE")
    if not packet or not baseline:
        pytest.skip("private real evidence not supplied")
    supplied = os.environ.get("WEEKLY_FUND_TEST_DIR")
    root = Path(supplied) if supplied else request.getfixturevalue("tmp_path")
    assert not any(root.iterdir())
    (root / "022463.baseline.json").write_bytes(Path(baseline).read_bytes())
    first = study(Path(packet), root)
    again = study(Path(packet), root)
    assert first["reference_pct"] == "3.24"
    assert first["gap_pp"] == "0.17"
    assert first["price_gap_pp"] == "-0.0036"
    assert "最大单日变化 5.11% (2026-11-27)" in first["display_text"]
    assert "最大回撤 -2.20% (2026-11-24 → 2026-11-26)" in first["display_text"]
    assert first["event_created"] and not again["event_created"]
    assert len(list((root / "weekly").iterdir())) == 1
    missing = json.loads(Path(packet).read_text(encoding="utf-8"))
    missing["context"]["dividend_status"] = "UNKNOWN"
    missing_path = root / "missing-dividend.json"
    missing_path.write_text(json.dumps(missing, ensure_ascii=False), encoding="utf-8")
    assert study(missing_path, root)["gap_pp"] is None
    missing["context"]["dividend_status"] = "NO_DISTRIBUTION_FOUND"
    missing["context"].pop("cash_proxy_annual_pct")
    missing_path.write_text(json.dumps(missing, ensure_ascii=False), encoding="utf-8")
    partial = study(missing_path, root)
    assert partial["gap_pp"] is None
    assert partial["price_gap_pp"] == "-0.0036"
    assert "最大回撤 -2.20%" in partial["display_text"]


def test_other_fund_reuses_record_and_rejects_wrong_identity(request):
    supplied = os.environ.get("WEEKLY_FUND_TEST_DIR")
    tmp_path = Path(supplied) / "other" if supplied else request.getfixturevalue("tmp_path")
    tmp_path.mkdir(exist_ok=True)
    packet = {
        "context": {"code": "000032", "annotations": []},
        "observation": {
            "title": "bond", "as_of": "2026-11-28", "period_start": "2026-11-20",
            "period_end": "2026-11-27", "previous_session": "2026-11-26",
            "sources": [{"id": "s", "url": "https://example.org", "publisher": "test",
                         "published_on": None, "accessed_on": "2026-11-28"}],
            "series": [{"id": "fund-000032", "name": "A", "basis": "UNIT_NAV",
                        "currency": "CNY", "closes": [
                            {"date": "2026-11-20", "value": "1", "source_id": "s"},
                            {"date": "2026-11-27", "value": "0.99", "source_id": "s"}]}]}}
    (tmp_path / "000032.baseline.json").write_text(
        json.dumps({"code": "000032", "judgment": "baseline"}), encoding="utf-8")
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(packet), encoding="utf-8")
    with pytest.raises(ValueError, match="WEEKLY_IDENTITY_MISMATCH"):
        study(path, tmp_path, expected_code="002340")
    assert not (tmp_path / "weekly").exists()
    first = study(path, tmp_path, expected_code="000032")
    second = study(path, tmp_path, expected_code="000032")
    assert first["event_created"] and not second["event_created"]
    assert "区间 -1.00%" in first["display_text"]
    packet["context"]["code"] = "002340"
    packet["observation"]["series"][0]["id"] = "fund-002340"
    for index_id in ("csi-000906", "hsi"):
        packet["observation"]["series"].append({
            "id": index_id, "name": index_id, "basis": "PRICE_INDEX", "currency": "CNY",
            "closes": [{"date": "2026-11-20", "value": "100", "source_id": "s"},
                       {"date": "2026-11-27", "value": "110", "source_id": "s"}]})
    (tmp_path / "002340.baseline.json").write_text(
        json.dumps({"code": "002340", "judgment": "baseline"}), encoding="utf-8")
    path.write_text(json.dumps(packet), encoding="utf-8")
    partial = study(path, tmp_path, expected_code="002340")
    assert partial["facts"]["reconstructed_benchmark_pct"] is None
    assert "不能据此判断基金跑赢或跑输" in partial["display_text"]
    obs = packet["observation"]
    obs["series"][-1]["currency"] = "HKD"
    obs["expected_sessions"] = ["2026-11-20", "2026-11-26", "2026-11-27"]
    for s in obs["series"][1:]:
        s["closes"].insert(1, {"date": "2026-11-26", "value": "100", "source_id": "s"})
    for key, basis, currency, values in (
        ("hkd-cny", "FX_RATE", "CNY/HKD", ("1", "0.9", "1")),
        ("cba00623", "PRICE_INDEX", "CNY", ("100", "100", "100")),
    ):
        obs["series"].append({"id": key, "name": key, "basis": basis, "currency": currency,
                              "closes": [{"date": day, "source_id": "s", "value": val}
                                         for day, val in zip(obs["expected_sessions"],
                                                             values, strict=True)]})
    path.write_text(json.dumps(packet), encoding="utf-8")
    verified = study(path, tmp_path, expected_code="002340")
    # 0.98 * (0.7*1.1 + 0.2*1.1/0.9 + 0.1)
    assert "基准 +9.2156%" in verified["display_text"]
    obs["series"][-1]["closes"].pop(1)
    path.write_text(json.dumps(packet), encoding="utf-8")
    assert study(path, tmp_path)["facts"]["reconstructed_benchmark_pct"] is None
