# ruff: noqa: RUF001
import os
from pathlib import Path

import pytest

from investor_core.fund_report_text import compare, parse, parse_bytes


def test_stock_table_continuation_and_restricted_table_boundary() -> None:
    title = "5.3.1 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细"
    header = "序号 股票代码 股票名称 数量（股） 公允价值（元） 占基金资产净值比例（%）"
    restricted = "序号 股票代码 股票名称 流通受限部分的公允价值 占比 流通受限情况说明"
    data = [f"{i} {600000+i} 股票{i} 20 123.45 1.25" for i in range(1, 11)]

    def extract(first, second):
        pages = [("基金主代码 002340", title, header, *first), second]
        entries = ((p, line) for p, page in enumerate(pages) for line in page)
        numbered = [f"L{n}@P{p}: {s}" for n, (p, s) in enumerate(entries)]
        return parse_bytes(("\n".join(["https://example.org/test.pdf", *numbered])).encode())

    for boundary in (restricted, "5.11.5 报告期末流通受限情况"):
        result = extract(data[:4], ["续表", header, *data[4:], boundary, data[0]])
        assert len(result["top_holdings"]) == 10
        assert result["top_holdings"][-1]["page"] == 2
        assert result["top_holdings"][0]["fair_value_cny"] == "123.45"
        missing = extract(data[:4], [boundary, *data[4:]])
        assert missing["top_holdings"] == [] and missing["largest_holding"] is None
    assert extract(data[:4], [*data[4:], data[0], restricted])["top_holdings"] == []
    assert extract(data[:4], data[4:])["top_holdings"] == []


def test_excerpts_are_scoped_and_comparable(request: pytest.FixtureRequest) -> None:
    supplied = os.environ.get("FUND_REPORT_TEST_DIR")
    root = Path(supplied) if supplied else request.getfixturevalue("tmp_path")
    assert not any(root.iterdir())
    sample = """https://example.org/report.pdf
L2@P0: 2026 年 06 月 30 日
L5@P0: 报告送出日期： 2026 年 07 月 21 日
L19@P2: 基金主代码 002340
L64@P3: （1）富国价值优势混合 A
L73@P3: 过去三个月 2.14% 1.32% 6.22% 0.95% -4.08% 0.37%
L82@P3: （2）富国价值优势混合 C
L91@P3: 过去三个月 9.99% 1.32% 8.88% 0.95% 1.11% 0.37%
L111@P6: 张三
L112@P6: 本基金现任基
L113@P6: 金经理
L114@P6: 2019-05-23 － 14
L185@P9: 其中：股票 844,878,342.11 92.69
L205@P9: C 制造业 615,755,311.91 68.28
"""
    first = root / "old.txt"
    second = root / "new.txt"
    first.write_text(sample, encoding="utf-8")
    second.write_text(sample.replace("06 月 30", "09 月 30").replace("68.28", "58.60"),
                      encoding="utf-8")
    old, new = parse(first), parse(second)
    assert old["quarter_return_pct"]["value"] == "2.14"
    assert old["manager"]["value"] == "张三"
    assert old["manufacturing_pct_nav"]["page"] == 10
    assert compare(old, new)["changes"][0]["field"] == "manufacturing_pct_nav"
    assert compare(new, new)["changes"] == []
    incomplete = dict(new, quarter_return_pct=None, benchmark_return_pct=None)
    limited = compare(old, incomplete)
    assert limited["quarter_excess_pp"] is None
    assert "不完整" in limited["judgment"]
    assert limited["holdings_comparison"]["status"] == "INCOMPLETE_EXCERPT"
    assert limited["holdings_comparison"]["entered_top_ten"] == []
    ten = [{"rank": rank, "code": str(rank), "name": str(rank),
            "weight_pct_nav": "1"} for rank in range(1, 11)]
    ambiguous = dict(old, top_holdings=[*ten, ten[0]])
    assert compare(ambiguous, dict(new, top_holdings=ten))["holdings_comparison"][
        "status"] == "INCOMPLETE_EXCERPT"
    second.write_text("\n".join(line for line in sample.splitlines() if "@P3" not in line),
                      encoding="utf-8")
    missing_page = parse(second)
    assert missing_page["quarter_return_pct"] is None
    assert "不完整" in compare(old, missing_page)["judgment"]
    assert compare(old, missing_page)["quarter_excess_pp"] is None
    with pytest.raises(ValueError, match="PERIOD_ORDER_REVERSED"):
        compare(new, old)
    first.write_text(sample.replace("基金主代码 002340", "基金主代码 000000"), encoding="utf-8")
    with pytest.raises(ValueError, match="FUND_IDENTITY_MISSING"):
        parse(first)
