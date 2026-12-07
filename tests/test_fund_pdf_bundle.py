"""Checks on supplied private PDFs; no live service or investment account."""
import os
import sys
from pathlib import Path

import pytest

from investor_core import fund_pdf_bundle


def _manifest() -> Path:
    path = os.environ.get("FUND_BUNDLE_MANIFEST")
    if not path:
        pytest.skip("private externally supplied reports unavailable")
    return Path(path)


@pytest.mark.parametrize(
    ("code", "old_return", "new_return", "new_benchmark"),
    [("022463", "14.55", "-13.96", "-14.23"),
     ("000032", "0.81", "1.02", "0.80"),
     ("040046", "25.38", "-1.30", "-0.62")],
)
def test_real_reports_by_share(code, old_return, new_return, new_benchmark):
    old, new = fund_pdf_bundle.parse_bundle(_manifest(), code)
    assert old["performance_a"]["fund_pct"] == old_return
    assert new["performance_a"]["fund_pct"] == new_return
    assert new["performance_a"]["benchmark_pct"] == new_benchmark
    assert new["performance_a"]["share"] == "A"
    assert fund_pdf_bundle.render_bundle([old, new]) == fund_pdf_bundle.render_bundle([old, new])
    if code == "000032":
        assert old["government_pct_nav"]["value"] == "7.32"
        assert new["government_pct_nav"]["value"] == "15.02"
        assert new["financial_pct_nav"]["value"] == "65.97"
        assert new["manager_commentary"]["page"] == 10
    if code == "040046":
        assert old["inception_a"]["fund_pct"] == "136.32"
        assert new["inception_a"]["fund_pct"] == "133.24"
        assert new["inception_a"]["benchmark_pct"] == "142.42"


def test_unreadable_page_suppresses_table_conclusions(monkeypatch):
    original = fund_pdf_bundle.read_verified_pdf

    def partial(*args, **kwargs):
        result = original(*args, **kwargs)
        result["unreadable_pages"] = [4]
        result["pages"][3]["text"] = ""
        return result

    monkeypatch.setattr(fund_pdf_bundle, "read_verified_pdf", partial)
    reports = fund_pdf_bundle.parse_bundle(_manifest(), "040046")
    assert all(r["performance_a"] is None and r["inception_a"] is None for r in reports)
    assert "累计收益差额较上期变得更负" not in fund_pdf_bundle.render_bundle(reports)


def test_missing_a_row_does_not_use_c_row(monkeypatch):
    original = fund_pdf_bundle.read_verified_pdf

    def remove_a_row(*args, **kwargs):
        result = original(*args, **kwargs)
        for page in result["pages"]:
            page["text"] = page["text"].replace("过去三个月 -13.96%", "缺失 -13.96%")
        return result

    monkeypatch.setattr(fund_pdf_bundle, "read_verified_pdf", remove_a_row)
    _, latest = fund_pdf_bundle.parse_bundle(_manifest(), "022463")
    assert latest["performance_a"] is None


def test_bundle_cli_market_failure_keeps_disclosures(monkeypatch, capsys, request):
    from investor_core import daily_client
    from investor_core.research_brief import PublicResearch

    def fail(*args, **kwargs):
        raise OSError("simulated network failure")

    supplied = os.environ.get("FUND_BUNDLE_MARKET_STATE_DIR")
    state = Path(supplied) if supplied else request.getfixturevalue("tmp_path")
    assert not any(state.iterdir())
    monkeypatch.setattr(PublicResearch, "run", fail)
    monkeypatch.setattr(sys, "argv", [
        "investor-assistant", "research-brief", "--disclosure-manifest", str(_manifest()),
        "--disclosure-code", "000032", "--with-market", "--research-state-dir", str(state),
    ])
    daily_client.main()
    output = capsys.readouterr().out
    assert "65.97%" in output
    assert "行情不可用" in output
    assert "2026-09-30" in output
    baseline = (state / "000032.baseline.json").read_bytes()
    daily_client.main()
    output = capsys.readouterr().out
    assert "行情不可用" in output
    assert "没有新增影响判断的证据" in output
    assert (state / "000032.baseline.json").read_bytes() == baseline
    assert not (state / "events").exists()
