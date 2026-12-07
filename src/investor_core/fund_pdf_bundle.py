"""Read supplied quarterly reports through the existing verified PDF adapter."""
# ruff: noqa: RUF001
from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from investor_core.fund_pdf import read_verified_pdf

SUPPORTED = {"022463": "563220", "000032": None, "040046": "159632"}


def _chinese_number(value: int) -> str:
    digits = "〇一二三四五六七八九"
    if value < 10:
        return digits[value]
    tens, units = divmod(value, 10)
    return (digits[tens] if tens > 1 else "") + "十" + (digits[units] if units else "")


def _find(pages: list[dict[str, Any]], pattern: str, *, flags: int = 0) -> dict[str, Any] | None:
    for page in pages:
        match = re.search(pattern, page["text"], flags)
        if match:
            return {"value": match.group(1).strip(), "page": page["page"]}
    return None


def _report(root: Path, entry: dict[str, Any], code: str) -> dict[str, Any]:
    name = entry["file"]
    if not isinstance(name, str) or not re.fullmatch(rf"{code}/{code}-[A-Za-z0-9-]+\.pdf", name):
        raise ValueError("INVALID_REPORT_FILENAME")
    url = entry["source_url"]
    host = urlsplit(url)
    if host.scheme != "https" or host.hostname not in {
        "www.fullgoal.com.cn", "cdn.efunds.com.cn", "www.huaan.com.cn"
    } or host.username or host.password or host.fragment:
        raise ValueError("UNEXPECTED_REPORT_SOURCE")
    file = root / name
    if file.stat().st_size != entry["size_bytes"]:
        raise ValueError("PDF_SIZE_MISMATCH")
    pdf = read_verified_pdf(file, entry["sha256"], entry["pdf_pages"])
    pages = pdf["pages"]
    text = "\n".join(p["text"] for p in pages)
    if not re.search(rf"(?:基金主代码|下属分级基金的交易代码)\s+{code}\b", text):
        raise ValueError("PDF_SHARE_IDENTITY_MISMATCH")
    end = date.fromisoformat(entry["report_end"])
    cover = re.sub(r"\s+", "", pages[0]["text"])
    if not re.search(rf"{end.year}年0?{end.month}月0?{end.day}日", cover):
        raise ValueError("PDF_REPORT_DATE_MISMATCH")
    quarter = int(entry["quarter"])
    if f"第{quarter}季度报告" not in cover:
        raise ValueError("PDF_REPORT_QUARTER_MISMATCH")
    publication = date.fromisoformat(entry["published_on"])
    chinese_year = "".join("〇一二三四五六七八九"[int(n)] for n in str(publication.year))
    chinese_date = (chinese_year + "年" + _chinese_number(publication.month) + "月"
                    + _chinese_number(publication.day) + "日")
    arabic_date = rf"{publication.year}年0?{publication.month}月0?{publication.day}日"
    submitted = re.search(r"报告送出日期[：:]([^\n]+)", pages[0]["text"])
    submitted_text = re.sub(r"\s+", "", submitted.group(1)) if submitted else ""
    if not (re.search(arabic_date, submitted_text) or chinese_date in submitted_text):
        raise ValueError("PDF_PUBLICATION_DATE_MISMATCH")
    target = SUPPORTED[code]
    if target and not re.search(rf"基金主代码\s+{target}\b", text):
        raise ValueError("PDF_TARGET_IDENTITY_MISMATCH")
    result: dict[str, Any] = {"code": code, "report_end": end.isoformat(),
        "published_on": entry["published_on"], "published_on_basis": "COVER_VERIFIED",
        "retrieved_at": entry["retrieved_at"], "url": url, "sha256": pdf["sha256"],
        "unreadable_pages": pdf["unreadable_pages"], "target_etf": target}
    # Read the first (A-share) table only after checking its identity and section boundary.
    section = re.search(r"3\.2\.1\s*[^\n]*\n(.*?)3\.2\.2", text, re.S)
    performance = None
    a_body = ""
    if section:
        body = section.group(1)
        a = re.search(r"(?:联接\s*A|联接（QDII）A|债券\s*A)", body)
        c = re.search(r"(?:联接\s*C|联接（QDII）C|债券\s*C)", body[a.end():]) if a else None
        if a and c:
            a_body = body[a.end():a.end() + c.start()]
            row = re.search(r"过去三个\s*月\s+((?:[-+]?\d+(?:\.\d+)?%\s*){6})", a_body)
            if row:
                values = re.findall(r"[-+]?\d+(?:\.\d+)?", row.group(1))
                absolute = section.start(1) + a.end() + row.start()
                page = 1
                consumed = 0
                for item in pages:
                    consumed += len(item["text"]) + 1
                    if absolute < consumed:
                        page = item["page"]
                        break
                performance = {"fund_pct": values[0], "benchmark_pct": values[2], "page": page,
                               "share": "A", "period": "过去三个月"}
    result["performance_a"] = performance
    if code == "040046" and a_body:
        six = re.search(r"过去六个月\s+((?:[-+]?\d+(?:\.\d+)?%\s*){6})", a_body)
        if six:
            values = re.findall(r"[-+]?\d+(?:\.\d+)?", six.group(1))
            located = _find(pages, r"(过去六个月\s+" + re.escape(values[0] + "%") + ")")
            result["six_month_a"] = {"fund_pct": values[0], "benchmark_pct": values[2],
                                     "page": located["page"] if located else None}
    result["benchmark"] = _find(pages, r"业绩比较基准\s+([^\n]+(?:\n存款税后利率[^\n]*)?)")
    result["fund_pct_total_assets"] = _find(
        pages, r"(?m)^\s*2\s+基金投资\s+[\d,.]+\s+([\d.]+)\s*$") if target else None
    if code == "040046" and a_body:
        a_section = a_body
        inception = re.search(r"自基金合同\s*生效起至今\s+((?:[-+]?\d+(?:\.\d+)?%\s*){6})",
                              a_section)
        if inception:
            values = re.findall(r"[-+]?\d+(?:\.\d+)?", inception.group(1))
            located = _find(pages, "(" + re.escape(values[0] + "%") + r"\s+"
                            + re.escape(values[1] + "%") + ")")
            result["inception_a"] = {"fund_pct": values[0], "benchmark_pct": values[2],
                                     "page": located["page"] if located else None}
        else:
            result["inception_a"] = None
    if code == "000032":
        # Scope the classification table so its denominator cannot become total assets.
        bond = re.search(r"5\.4\s*报告期末按债券品种分类的债券投资组合(.*?)5\.5", text, re.S)
        for label, pattern in (("government_pct_nav", r"1\s+国家债券\s+[\d,.]+\s+([\d.]+)"),
                               ("financial_pct_nav", r"3\s+金融债券\s+[\d,.]+\s+([\d.]+)"),
                               ("bonds_pct_nav", r"10\s+合计\s+[\d,.]+\s+([\d.]+)")):
            match = re.search(pattern, bond.group(1)) if bond else None
            result[label] = _find(pages, "(" + re.escape(match.group(0)).replace(r"\ ", r"\s+")
                                  + ")") if match else None
            if match and result[label]:
                result[label]["value"] = match.group(1)
        result["manager_commentary"] = _find(
            pages, r"(操作上，本组合在三季度保持了偏长的久期[\s\S]*?降低了信用利差久期。)")
    if pdf["unreadable_pages"]:
        # Until section boundaries on absent pages can be proven, do not bridge financial tables.
        for key in ("performance_a", "fund_pct_total_assets", "inception_a", "six_month_a",
                    "government_pct_nav", "financial_pct_nav", "bonds_pct_nav"):
            result[key] = None
    result["status"] = {key: "EXTRACTED" if result.get(key) else "EXTRACTION_FAILED"
                        for key in ("performance_a", "benchmark", "fund_pct_total_assets")}
    if code == "000032":
        result["status"]["fund_pct_total_assets"] = "NOT_APPLICABLE"
        result["status"].update({key: "EXTRACTED" if result.get(key) else "EXTRACTION_FAILED"
                                 for key in ("government_pct_nav", "financial_pct_nav",
                                             "bonds_pct_nav", "manager_commentary")})
    return result


def parse_bundle(path: Path, code: str) -> list[dict[str, Any]]:
    if code not in SUPPORTED:
        raise ValueError("UNSUPPORTED_FUND")
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    entries = [x for x in manifest["reports"] if x.get("code") == code]
    if len(entries) != 2:
        raise ValueError("EXACTLY_TWO_REPORTS_REQUIRED")
    result = sorted((_report(path.parent, item, code) for item in entries),
                    key=lambda item: item["report_end"])
    if result[0]["report_end"] == result[1]["report_end"]:
        raise ValueError("DUPLICATE_REPORT_PERIOD")
    return result


def render_bundle(reports: list[dict[str, Any]]) -> str:
    old, new = reports
    code = new["code"]
    roles = {"022463": "中国股票宽基联接，目标ETF为563220",
             "000032": "主动债券与信用敞口，不等同现金",
             "040046": "海外纳斯达克100指数联接，目标ETF为159632"}
    lines = [f"{code} 外部提供官方PDF离线研究", f"投资角色: {roles[code]}",
             f"报告截至 {new['report_end']}; 报告送出日 {new['published_on']}（封面核验）; "
             f"外部取得 {new['retrieved_at']}; 本次未检查在线更新，最近成功检查未知。",
             f"来源: {new['url']}"]
    for item in reports:
        perf = item["performance_a"]
        if perf:
            difference = Decimal(perf["fund_pct"]) - Decimal(perf["benchmark_pct"])
            lines.append(f"披露 {item['report_end']} A类季度 {perf['fund_pct']}%，基准 "
                         f"{perf['benchmark_pct']}%；计算差 {difference}个百分点 "
                         f"(物理第{perf['page']}页, {item['url']})")
        else:
            lines.append(f"{item['report_end']} A类季度收益: 提取失败，不计算差额。")
    benchmark = new.get("benchmark")
    lines.append(f"基准披露: {benchmark['value']} (物理第{benchmark['page']}页)"
                 if benchmark else "基准: 提取失败。")
    fields = (("fund_pct_total_assets", "基金投资占总资产"),) if code != "000032" else (
        ("government_pct_nav", "国债占净资产"), ("financial_pct_nav", "金融债占净资产"),
        ("bonds_pct_nav", "债券合计占净资产"))
    for field, label in fields:
        before, after = old.get(field), new.get(field)
        if before and after:
            lines.append(f"披露变化 {label}: {before['value']}% → {after['value']}% "
                         f"(上期物理第{before['page']}页、本期物理第{after['page']}页)。")
        else:
            lines.append(f"{label}: 至少一期提取失败，不作变化判断。")
    if code == "000032":
        comment = new.get("manager_commentary")
        if comment:
            lines.append("管理人解释（非独立交易归因）: " + re.sub(r"\s+", "", comment["value"])
                         + f" (物理第{comment['page']}页)。")
        p_old, p_new = old.get("performance_a"), new.get("performance_a")
        if p_old and p_new:
            gap_old = Decimal(p_old["fund_pct"]) - Decimal(p_old["benchmark_pct"])
            gap_new = Decimal(p_new["fund_pct"]) - Decimal(p_new["benchmark_pct"])
            lines.append("收益相对基准差较上期改善。" if gap_new > gap_old
                         else "收益相对基准差未较上期改善。")
        lines += ["判断: 持续研究债券配置；关注利率和信用暴露。",
                  "缺项: 实际有效久期及评级集中度未可靠提取；债券/净资产比例不是久期。",
                  "改变判断的证据: 利率、利差、久期、期货对冲和发行人质量的新披露。"]
    elif code == "022463":
        lines += ["判断: 继续观察宽基跟踪作用；以已提取的季度收益与配置为证据，"
                  "股票市场波动及运作变化需继续观察。",
                  "口径: 季度收益差额不能当作年化跟踪误差。",
                  "缺项: 实际年化跟踪误差和完整费用未从本报告提取。",
                  "改变判断的证据: 长期跟踪误差、费用和目标ETF敞口变化。"]
    else:
        six = new.get("six_month_a")
        if six:
            gap = Decimal(six["fund_pct"]) - Decimal(six["benchmark_pct"])
            lines.append(f"披露本期过去六个月 A类 {six['fund_pct']}%、基准 "
                         f"{six['benchmark_pct']}%，计算差 {gap}个百分点 "
                         f"(物理第{six['page']}页)。")
        for item in reports:
            inception = item.get("inception_a")
            if inception:
                gap = Decimal(inception["fund_pct"]) - Decimal(inception["benchmark_pct"])
                lines.append(f"披露 {item['report_end']} A类转型以来 {inception['fund_pct']}%，"
                             f"基准 {inception['benchmark_pct']}%，计算累计差 {gap}个百分点 "
                             f"(物理第{inception['page']}页, {item['url']})。")
        prior, current = old.get("inception_a"), new.get("inception_a")
        if prior and current:
            before_gap = Decimal(prior["fund_pct"]) - Decimal(prior["benchmark_pct"])
            after_gap = Decimal(current["fund_pct"]) - Decimal(current["benchmark_pct"])
            if after_gap < before_gap:
                lines.append("累计收益差额较上期变得更负；不同截止日累计差不能直接归因成本。")
        lines += ["判断: 继续观察海外指数敞口；不同窗口相对表现需分开看，不能据此归因成本。",
                  "口径: 季度差和累计差均不是年化跟踪误差；基准已按汇率调整。",
                  "缺项: 实际年化跟踪误差、费用与差额归因未从本报告提取。",
                  "改变判断的证据: 目标ETF、汇率、现金、费用和额度对跟踪影响的分解。"]
    lines.append("资产组合是全基金季末快照，非A类单独持仓或当前持仓；收益不是个人收益。")
    return "\n".join(lines)
