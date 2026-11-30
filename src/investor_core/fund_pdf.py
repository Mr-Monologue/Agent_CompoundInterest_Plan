"""Verify supplied disclosure PDF bytes before any report interpretation.

The manifest adapter and report-specific extraction remain separate: no manifest
schema or investment facts are assumed here.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from investor_core.fund_report_text import parse_bytes

MAX_PDF_BYTES = 32_000_000


def read_verified_pdf(path: Path, expected_sha256: str, expected_pages: int) -> dict[str, Any]:
    """Return page-local text only after checking exact supplied hash and page count.

    Extracted text is not proof that tables or footnotes retain their visual layout.
    """
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256) or expected_pages <= 0:
        raise ValueError("INVALID_EXPECTED_METADATA")
    with path.open("rb") as stream:
        raw = stream.read(MAX_PDF_BYTES + 1)
    if len(raw) > MAX_PDF_BYTES:
        raise ValueError("PDF_TOO_LARGE")
    if not raw.startswith(b"%PDF-"):
        raise ValueError("INVALID_PDF_HEADER")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256.lower():
        raise ValueError("PDF_SHA256_MISMATCH")
    try:
        pypdf = importlib.import_module("pypdf")
    except ImportError as exc:
        raise RuntimeError("PDF_READER_UNAVAILABLE: pypdf required") from exc
    try:
        reader = pypdf.PdfReader(io.BytesIO(raw), strict=True)
        if reader.is_encrypted:
            raise ValueError("ENCRYPTED_PDF_UNSUPPORTED")
        if len(reader.pages) != expected_pages:
            raise ValueError("PDF_PAGE_COUNT_MISMATCH")
        pages: list[dict[str, Any]] = [{"page": number, "text": page.extract_text() or ""}
                                       for number, page in enumerate(reader.pages, start=1)]
    except (pypdf.errors.PdfReadError, pypdf.errors.DependencyError) as exc:
        raise ValueError("PDF_PARSE_FAILED") from exc
    empty = [item["page"] for item in pages if not item["text"].strip()]
    return {"sha256": digest, "page_count": len(pages), "pages": pages,
            "unreadable_pages": empty, "quality": "UNVERIFIED_LAYOUT_AND_FOOTNOTES"}


def extract_manager_commentary(pages: list[dict[str, Any]], url: str) -> dict[str, Any] | None:
    """Extract a complete 4.4 section across pages, never a truncated section."""
    for index, page in enumerate(pages):
        if not re.search(r"4\.4\s*报告期内基金的投资策略和运作分析", page["text"]):
            continue
        for last in range(index, len(pages)):
            selected = pages[index:last + 1]
            if any(not p["text"].strip() for p in selected):
                return None
            section = "\n".join(p["text"] for p in selected)
            found = re.search(r"4\.4\s*报告期内基金的投资策略和运作分析\s*(.*?)\s*4\.5\s*报告期内",
                              section, re.S)
            if found:
                return {"value": re.sub(r"\s+", "", found.group(1)),
                        "page": page["page"], "pages": [p["page"] for p in selected],
                        "url": url, "section": "4.4", "kind": "MANAGER_STATEMENT"}
        break
    return None


def parse_manifest(path: Path) -> list[dict[str, Any]]:
    """Read exactly two externally supplied PDFs after hash, size and period checks."""
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    entries = manifest.get("reports")
    if not isinstance(entries, list) or len(entries) != 2:
        raise ValueError("EXACTLY_TWO_REPORTS_REQUIRED")
    output: list[dict[str, Any]] = []
    for entry in entries:
        name = entry["file"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.pdf", name):
            raise ValueError("INVALID_REPORT_FILENAME")
        url = entry["source_url"]
        parsed_url = urlsplit(url)
        if (parsed_url.scheme != "https" or parsed_url.hostname != "www.fullgoal.com.cn"
                or parsed_url.username or parsed_url.password or parsed_url.fragment):
            raise ValueError("UNEXPECTED_REPORT_SOURCE")
        local = path.parent / name
        if local.stat().st_size != entry["size_bytes"]:
            raise ValueError("PDF_SIZE_MISMATCH")
        report = read_verified_pdf(local, entry["sha256"], entry["pdf_pages"])
        date.fromisoformat(entry["report_start"])
        end = date.fromisoformat(entry["report_end"])
        publication = date.fromisoformat(entry["published_on"])
        datetime.fromisoformat(entry["saved_at"])
        if date.fromisoformat(entry["report_start"]) > end or publication < end:
            raise ValueError("INVALID_REPORT_DATES")
        numbered = [f"Supplied file source: {url}"]
        number = 1
        for page in report["pages"]:
            for line in page["text"].splitlines():
                numbered.append(f"L{number}@P{page['page'] - 1}: {line.strip()}")
                number += 1
        extracted = parse_bytes("\n".join(numbered).encode("utf-8"))
        # The report explicitly identifies the C-share inception; an inapplicable
        # horizon must not be mistaken for an extraction failure.
        for page in report["pages"]:
            inception = re.search(
                r"本基金自\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日起增加\s*C\s*类份额",
                page["text"],
            )
            if not inception:
                continue
            start = date(*(int(x) for x in inception.groups()))
            end_date = date.fromisoformat(entry["report_end"])
            extracted["c_share_inception"] = {"value": start.isoformat(),
                                               "page": page["page"], "url": url}
            for period, years in (("过去三年", 3), ("过去五年", 5)):
                if end_date < start.replace(year=start.year + years):
                    extracted["share_periods"]["C"][period] = {
                        "status": "NOT_APPLICABLE", "reason": "存续期不足",
                        "inception_date": start.isoformat(), "page": page["page"], "url": url}
            break
        for key, expected in (("report_date", end), ("publication", publication)):
            field = extracted.get(key)
            if not field:
                raise ValueError(f"PDF_{key.upper()}_MISSING")
            pieces = [int(x) for x in re.findall(r"\d+", field["value"])]
            if date(*pieces) != expected:
                raise ValueError(f"PDF_{key.upper()}_MISMATCH")
        pages_text = "\n".join(page["text"] for page in report["pages"])
        if not re.search(r"下属分级基金的交易代码\s+002340\s+022206", pages_text):
            raise ValueError("PDF_SHARE_IDENTITIES_MISSING")
        starts = re.search(r"报告期[\uFF08(]\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*-"
                           r"\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", pages_text)
        if not starts or (date(*(int(x) for x in starts.groups()[:3])).isoformat()
                          != entry["report_start"] or
                          date(*(int(x) for x in starts.groups()[3:])) != end):
            raise ValueError("PDF_REPORT_PERIOD_MISMATCH")
        if not re.search(r"占基金总资产的比例", pages_text):
            extracted["stock_pct_total_assets"] = None
        if not re.search(r"占基金资产净值比例", pages_text):
            extracted["manufacturing_pct_nav"] = None
            extracted["financial_pct_nav"] = None
            extracted["top_holdings"] = []
        extracted.update(source_kind="EXTERNALLY_SUPPLIED_OFFICIAL_PDF",
                         input_sha256=report["sha256"], page_count=report["page_count"],
                         unreadable_pages=report["unreadable_pages"],
                         report_start=entry["report_start"], saved_at=entry["saved_at"],
                         online_update_status="NOT_CHECKED",
                         limitations=["由外部提供, 非系统在线下载; 更新未检查",
                                      "自动提取不替代表格和脚注版面核验"])
        if report["unreadable_pages"]:
            extracted["limitations"].append(
                "无法提取文字的物理页: " + ", ".join(map(str, report["unreadable_pages"]))
                + "; 相关字段不应视为报告未披露"
            )
        commentary = extract_manager_commentary(report["pages"], url)
        extracted["manager_commentary"] = commentary
        footnote = None
        for page in report["pages"]:
            compact = re.sub(r"\s+", "", page["text"])
            if "基金业绩比较基准收益率在调整前后期间分别根据相应的指标计算" in compact:
                footnote = {"value": "基准调整前后期间分别按相应指标计算",
                            "page": page["page"], "url": url}
                break
        extracted["benchmark_change_footnote"] = footnote
        tracked = ("identity", "report_date", "publication", "manager", "appointment",
                   "benchmark_excerpt", "top_holdings", "quarter_return_pct",
                   "quarter_return_c_pct", "benchmark_return_pct",
                   "benchmark_return_c_pct", "stock_pct_total_assets", "manufacturing_pct_nav",
                   "financial_pct_nav", "manager_commentary", "benchmark_change_footnote")
        extracted["field_status"] = {
            key: "EXTRACTED" if extracted.get(key) else "EXTRACTION_FAILED"
            for key in tracked
        }
        output.append(extracted)
    output.sort(key=lambda item: item["report_date"]["value"].replace(" ", ""))
    if output[0]["report_date"]["value"] == output[1]["report_date"]["value"]:
        raise ValueError("DUPLICATE_REPORT_PERIOD")
    return output
