import hashlib
from datetime import date
from decimal import Decimal

import pytest

from investor_core import personal_brief
from investor_core.personal_preview import amounts, preview


def sample(root):
    raw = b"fixture, not a real disclosure"
    (root / "source").write_bytes(raw)
    source = {
        "period": "2025-03-31",
        "file": "source",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "url": "https://example.test",
        "sections": "table",
        "direct_equity": [],
        "extra_target_equity": [],
        "bonds": [],
    }
    row = {"code": "X", "name": "共同证券", "pct_nav": "20"}
    direct = dict(row, pct_nav="5")
    asset = {"period": source["period"], "positions": [row], "sources": [source]}
    funds = {
        "022463": dict(asset, position_source="ETF"),
        "002340": dict(
            asset,
            position_source="002340",
            positions=[dict(row, pct_nav="10"), dict(row, code="Y", pct_nav="15")],
        ),
    }
    spec = {
        "period": source["period"],
        "checked_on": "2025-05-05",
        "week": ["2025-05-12", "2025-05-18"],
        "disclosures": {
            "022463": dict(
                source,
                target_code="ETF",
                target_pct_nav="50",
                direct_equity=[direct],
                extra_target_equity=[dict(row, pct_nav="2")],
            ),
            "002340": source,
        },
        "issuer_classes": {"同发行人": ["X", "Y"]},
        "channel": {
            "checked_on": "2025-05-05",
            "original": "original",
            "original_url": "source",
            "alternate": "alternate",
            "alternate_url": "ref",
        },
        "focus": "查渠道",
        "thesis": "先留现金",
        "satellite": "核持仓",
        "recommendation": "暂缓",
    }
    snapshot = {
        "asof": "2025-05-05",
        "holdings": [
            {"code": "022463", "value_cny": "100", "weight_pct": "20"},
            {"code": "002340", "value_cny": "50", "weight_pct": "10"},
        ],
        "whole_week_targets": {"022463": 7, "000032": 2, "002340": 1, "nasdaq_shared": 2},
    }
    records = {"week": ["2025-05-05", "2025-05-11"], "budget_cny": 12, "held_cny": {"previous": 4}}
    return spec, funds, snapshot, records


def test_lookthrough_components_and_budget(tmp_path):
    spec, funds, snap, records = sample(tmp_path)
    result = preview(tmp_path, spec, funds, snap, records, date(2025, 5, 6))
    hit = result["shared"]["X"]
    assert hit["cny"] == "21.00" and hit["snapshot_pct"] == "4.20"
    assert result["denominators"] == {"visible_cny": "150.00", "page_weight_pct": "30.00"}
    assert result["shared_totals"]["股票"]["visible_value_pct"] == "14.00"
    assert hit["funds"]["022463"]["cny"] == "16.00"
    assert result["coverage"]["022463"]["top_pct_product_nav"] == "15.00"
    assert result["issuer"]["同发行人"]["cny"] == "28.50"
    assert result["focus"]["002340"]["distinct_in_sample"] == "0.15"
    for scenario, (lo, hi) in result["scenarios"].items():
        assert sum(map(Decimal, lo.values())) == sum(map(Decimal, hi.values())) == 12
        assert lo["cash"] == ("2.00" if scenario == "恢复原安排" else "3.00")
    assert result["effects"]["恢复原安排"]["重复股票"] == "1.22"
    assert result["effects"]["暂缓价值新增"]["重复股票"] == "1.12"
    for invalid in ["-1", "2.01"]:
        with pytest.raises(ValueError):
            amounts(snap["whole_week_targets"], Decimal(12), False, Decimal(invalid))
    assert amounts(snap["whole_week_targets"], Decimal(12), True, Decimal(1))["cash"] == "2.00"


def test_dates_missing_ratio_and_evidence_changes(tmp_path):
    spec, funds, snap, records = sample(tmp_path)

    def run():
        return preview(tmp_path, spec, funds, snap, records, date(2025, 5, 6))

    del spec["disclosures"]["022463"]["target_pct_nav"]
    partial = run()
    assert partial["unknown"] and partial["coverage"]["022463"]["top_pct_product_nav"] is None
    assert partial["shared"]["X"]["cny"] == "10.00"  # Direct sleeve still contributes.
    funds["022463"]["period"] = "2024-12-31"
    assert not run()["shared"] and run()["scenarios"]
    spec["channel"]["checked_on"] = "2025-06-01"
    with pytest.raises(ValueError, match="cutoff"):
        run()
    spec["channel"]["checked_on"] = "2025-05-06"
    spec["week"] = ["2025-05-19", "2025-05-25"]
    with pytest.raises(ValueError, match="week"):
        run()
    (tmp_path / "source").write_bytes(b"replacement")
    with pytest.raises(ValueError, match="checksum"):
        run()


def test_failed_fetch_preserves_successful_date_source_and_cashflow_basis(monkeypatch):
    cached = {
        "code": "A",
        "observations": [{"date": "2025-01-01", "nav": "2"}],
        "source": {"url": "original", "retrieved_at": "2025-01-02"},
    }
    monkeypatch.setattr(personal_brief, "collect", lambda *args: {"error": "network failure"})
    result = personal_brief.current_quotes("A", date(2025, 1, 1), date(2025, 1, 3), {"A": cached})
    assert result["source"] == cached["source"] and result["observations"] == cached["observations"]
    assert result["attempt_error"] == "network failure" and "acquisition" not in cached
    assert not personal_brief.current_quotes("B", date(2025, 1, 1), date(2025, 1, 3), {}).get(
        "source"
    )


def test_channel_evidence_only_limits_its_own_week(tmp_path):
    spec, funds, snap, records = sample(tmp_path)
    spec["focus_value"] = "复核选股"
    cap = {"week": spec["week"], "cny": "1", "observed_on": "2025-05-06", "source": "test terms"}
    spec["channel"]["verified_week_capacity"] = cap
    result = preview(tmp_path, spec, funds, snap, records, date(2025, 5, 6))
    upper = result["scenarios"]["暂缓价值新增"][1]
    assert upper["nasdaq_shared"] == "1.00" and upper["cash"] == "2.00"
    assert result["next_check"] == "复核选股"
    cap["week"] = ["2025-05-05", "2025-05-11"]
    with pytest.raises(ValueError, match="capacity"):
        preview(tmp_path, spec, funds, snap, records, date(2025, 5, 6))
