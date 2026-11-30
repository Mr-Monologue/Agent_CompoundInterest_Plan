import hashlib
import os
import sys
from pathlib import Path

import pytest

from investor_core.fund_pdf import extract_manager_commentary, parse_manifest, read_verified_pdf
from investor_core.fund_report_text import compare


def test_verified_pdf_and_missing_pages(request: pytest.FixtureRequest) -> None:
    pypdf = pytest.importorskip("pypdf")
    generic = pytest.importorskip("pypdf.generic")
    supplied = os.environ.get("FUND_PDF_TEST_DIR")
    root = Path(supplied) if supplied else request.getfixturevalue("tmp_path")
    assert not any(root.iterdir())
    path = root / "synthetic.pdf"
    pdf = pypdf.PdfWriter()
    for content in ("one", "two"):
        page = pdf.add_blank_page(width=600, height=800)
        font = generic.DictionaryObject({
            generic.NameObject("/Type"): generic.NameObject("/Font"),
            generic.NameObject("/Subtype"): generic.NameObject("/Type1"),
            generic.NameObject("/BaseFont"): generic.NameObject("/Helvetica"),
        })
        page[generic.NameObject("/Resources")] = generic.DictionaryObject({
            generic.NameObject("/Font"): generic.DictionaryObject({generic.NameObject("/F1"): font})
        })
        stream = generic.DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 750 Td (synthetic page {content}) Tj ET".encode())
        page[generic.NameObject("/Contents")] = pdf._add_object(stream)
    pdf.add_blank_page(width=600, height=800)
    with path.open("wb") as output:
        pdf.write(output)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    report = read_verified_pdf(path, digest, 3)
    assert report["page_count"] == 3
    assert report["unreadable_pages"] == [3]
    assert "synthetic page two" in report["pages"][1]["text"]
    assert report["quality"] == "UNVERIFIED_LAYOUT_AND_FOOTNOTES"
    with pytest.raises(ValueError, match="PDF_PAGE_COUNT_MISMATCH"):
        read_verified_pdf(path, digest, 4)
    with pytest.raises(ValueError, match="PDF_SHA256_MISMATCH"):
        read_verified_pdf(path, "0" * 64, 3)


def test_supplied_real_reports_when_available() -> None:
    pytest.importorskip("pypdf")
    supplied = os.environ.get("FUND_REAL_MANIFEST")
    if not supplied:
        pytest.skip("private official reports not supplied")
    old, new = parse_manifest(Path(supplied))
    # Independently transcribed from the two physical page 11 tables (section 5.3.1).
    q2 = """1 603129 春风动力 76714420.00 8.51
2 300750 宁德时代 58951500.00 6.54
3 688981 中芯国际 47646000.00 5.28
3 00981 中芯国际 1397700.00 0.15
4 688506 百利天恒 44104500.00 4.89
5 300014 亿纬锂能 39018000.00 4.33
6 300568 星源材质 37440000.00 4.15
7 688012 中微公司 36438524.50 4.04
8 300308 中际旭创 36068000.00 4.00
9 002142 宁波银行 35628000.00 3.95
10 000776 广发证券 35100000.00 3.89"""
    q3 = """1 603129 春风动力 57412000.00 7.51
2 002142 宁波银行 42516000.00 5.56
3 688506 百利天恒 36300000.00 4.75
4 601918 新集能源 33870000.00 4.43
5 601077 渝农商行 33550000.00 4.39
6 688266 泽璟制药 33000000.00 4.32
7 688825 长鑫科技 30982375.86 4.05
8 600026 中远海能 30840000.00 4.04
9 300014 亿纬锂能 29886000.00 3.91
10 000776 广发证券 29820000.00 3.90"""
    for report, expected in ((old, q2), (new, q3)):
        rows = report["top_holdings"]
        assert {r["page"] for r in rows} == {11}
        assert [" ".join(str(r[key]) for key in (
            "rank", "code", "name", "fair_value_cny", "weight_pct_nav"
        )) for r in rows] == expected.splitlines()
    assert compare(old, new)["holdings_comparison"]["status"] == "COMPLETE_TOP_TEN"
    assert old["quarter_return_pct"]["value"] == "2.14"
    assert old["quarter_return_c_pct"]["value"] == "2.04"
    assert new["quarter_return_pct"]["value"] == "-11.25"
    assert new["quarter_return_c_pct"]["value"] == "-11.34"
    assert new["benchmark_return_pct"]["value"] == "-7.78"
    assert old["stock_pct_total_assets"]["value"] == "92.69"
    assert new["manufacturing_pct_nav"]["value"] == "58.60"
    assert new["benchmark_change_footnote"]["page"] == 5
    assert "三季度主要的损失" in new["manager_commentary"]["value"]
    assert new["share_periods"]["C"]["过去一年"] == {
        "status": "EXTRACTED", "fund_pct": "-11.48", "benchmark_pct": "-5.33", "page": 5,
        "url": new["quarter_return_c_pct"]["url"],
    }
    assert new["share_periods"]["C"]["过去三年"]["status"] == "NOT_APPLICABLE"
    assert new["share_periods"]["C"]["过去五年"]["status"] == "NOT_APPLICABLE"
    assert new["c_share_inception"]["value"] == "2024-09-24"
    assert new["c_share_inception"]["page"] == 6
    assert compare(old, new)["quarter_excess_pp"] == "-3.47"
    assert compare(new, new)["changes"] == []


def test_manager_commentary_spanning_pages_requires_complete_section() -> None:
    pages = [{"page": 4, "text": "4.4 报告期内基金的投资策略和运作分析\n前半。"},
             {"page": 5, "text": "后半。\n4.5 报告期内基金的业绩表现"}]
    result = extract_manager_commentary(pages, "https://example.org/report.pdf")
    assert result is not None
    assert result["value"] == "前半。后半。"
    assert result["pages"] == [4, 5]
    assert extract_manager_commentary(pages[:1], "https://example.org") is None
    pages[1]["text"] = ""
    assert extract_manager_commentary(pages, "https://example.org") is None


def test_cli_market_failure_preserves_real_disclosure(monkeypatch, capsys) -> None:
    from investor_core import daily_client
    from investor_core.research_brief import PublicResearch

    supplied = os.environ.get("FUND_REAL_MANIFEST")
    if not supplied:
        pytest.skip("private official reports not supplied")

    def fail(*args, **kwargs):
        raise OSError("simulated offline")

    monkeypatch.setattr(PublicResearch, "run", fail)
    monkeypatch.setattr(sys, "argv", ["investor-assistant", "--json", "research-brief",
                                    "--disclosure-manifest", supplied, "--with-market"])
    daily_client.main()
    import json
    result = json.loads(capsys.readouterr().out)
    assert result["current"]["quarter_return_pct"]["value"] == "-11.25"
    assert result["market_observation"]["status"] == "UNAVAILABLE"
