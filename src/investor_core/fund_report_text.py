"""Conservative extraction of page-numbered 002340 report text excerpts.

The input is a browser text transcript, not a PDF or a verified download.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

LINE = re.compile(r"^L(\d+)@P(\d+)(?:-\d+)?:\s*(.*)$")

_STOCK_COLUMNS = "序号股票代码股票名称数量(股)公允价值(元)占基金资产净值比例(%)"
_STOCK_ROW = re.compile(
    r"(10|[1-9])\s+(\d{5,6})\s+(\S+)\s+(\d{1,3}(?:,\d{3})+|\d+)\s+"
    r"(\d{1,3}(?:,\d{3})+|\d+)\.(\d{2})\s+(\d+(?:\.\d+)?)"
)


def _top_holdings(lines: dict[int, tuple[int, str]], url: str) -> list[dict[str, Any]]:
    """Read contiguous, labelled security rows; page breaks may repeat the header."""
    rows: list[dict[str, Any]] = []
    section = ready = False
    header = ""
    last_line = last_page = 0
    for number, (page, content) in sorted(lines.items()):
        compact = "".join(unicodedata.normalize("NFKC", content).split())
        if not section:
            section = bool(re.fullmatch(r"5\.3\.1报告期末.*前十名股票投资明细", compact))
        else:
            if number != last_line + 1 or page not in (last_page, last_page + 1):
                return []
            if re.match(r"(?:§|\d+\.\d+(?:\.\d+)*\s*[\u4e00-\u9fff])", compact):
                break
            if (not compact or compact.isdigit() or compact in ("续表", "(续表)")
                    or re.fullmatch(r"第\d+页共\d+页", compact)
                    or re.fullmatch(r"富国价值优势混合型证券投资基金.*季度报告", compact)):
                pass
            elif compact.startswith("序号") or header:
                header += compact
                if not _STOCK_COLUMNS.startswith(header):
                    break
                ready = header == _STOCK_COLUMNS
                if ready:
                    header = ""
            elif ready and (match := _STOCK_ROW.fullmatch(content)):
                rank, code, name, quantity, yuan, cents, weight = match.groups()
                rows.append({"rank": int(rank), "code": code, "name": name,
                             "shares": quantity.replace(",", ""),
                             "fair_value_cny": yuan.replace(",", "") + "." + cents,
                             "weight_pct_nav": weight,
                             "page": page, "line": number, "url": url})
            elif compact.startswith("注") or "流通受限" in compact:
                break
            else:
                return []
        last_line, last_page = number, page
    else:
        # The excerpt may stop before the final security of a joint rank.
        return []
    return rows if _complete_top_ten(rows) else []


def _complete_top_ten(rows: list[dict[str, Any]]) -> bool:
    ranks: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        ranks.setdefault(row["rank"], []).append(row)
    if (list(ranks) != list(range(1, 11))
            or [r["rank"] for r in rows] != sorted(r["rank"] for r in rows)
            or len({r["code"] for r in rows}) != len(rows)):
        return False
    # A disclosed joint A/H rank has two security codes and one issuer name.
    return all(len(group) == 1 or (len(group) == 2 and group[0]["name"] == group[1]["name"]
               and {len(r["code"]) for r in group} == {5, 6}) for group in ranks.values())


def parse(path: Path) -> dict[str, Any]:
    return parse_bytes(path.read_bytes())


def parse_bytes(raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8-sig")
    source = re.search(r"https://[^\s)]+\.pdf", text)
    if not source:
        raise ValueError("PDF_SOURCE_MISSING")
    lines: dict[int, tuple[int, str]] = {}
    for line in text.splitlines():
        match = LINE.match(line)
        if match:
            number, page, content = match.groups()
            key = int(number)
            if key in lines and lines[key][1] != content:
                raise ValueError("CONFLICTING_EXCERPT_LINE")
            lines[key] = (int(page) + 1, content.strip())
    if not any("基金主代码 002340" in value for _, value in lines.values()):
        raise ValueError("FUND_IDENTITY_MISSING")

    def field(pattern: str, group: int = 1, after: int = 0,
              before: int = 10**9) -> dict[str, Any] | None:
        found = []
        for number, (page, content) in sorted(lines.items()):
            if not after < number < before:
                continue
            match = re.search(pattern, content)
            if match:
                found.append((number, page, match.group(group)))
        if not found:
            return None
        number, page, value = found[0]
        return {"value": value.strip(), "page": page, "line": number, "url": source.group()}

    report_date = field(r"^(\d{4}\s*年\s*\d+\s*月\s*\d+\s*日)$")
    publication = field(r"报告送出日期[\uFF1A:]\s*(\d+\s*年\s*\d+\s*月\s*\d+\s*日)")
    share_a = field(r"^\uFF081\uFF09.*混合\s*(A)$")
    share_c = field(r"^\uFF082\uFF09.*混合\s*(C)$")
    quarter = None
    benchmark_return = None
    quarter_c = None
    benchmark_c = None
    if share_a and share_c and share_a["line"] < share_c["line"]:
        pattern = r"^过去三个月\s+([-\d.]+)%\s+[-\d.]+%\s+([-\d.]+)%"
        quarter = field(pattern, after=share_a["line"], before=share_c["line"])
        benchmark_return = field(pattern, 2, after=share_a["line"], before=share_c["line"])
        quarter_c = field(pattern, after=share_c["line"], before=share_c["line"] + 8)
        benchmark_c = field(pattern, 2, after=share_c["line"], before=share_c["line"] + 8)
    share_periods: dict[str, dict[str, Any]] = {"A": {}, "C": {}}
    if share_a and share_c:
        next_section = field(r"^(3\.2\.2)\s")
        end = next_section["line"] if next_section else share_c["line"] + 60
        for share, start, stop in (("A", share_a["line"], share_c["line"]),
                                   ("C", share_c["line"], end)):
            for period in ("过去三个月", "过去六个月", "过去一年", "过去三年", "过去五年"):
                row = field(rf"^({period}\s+.*)$", after=start, before=stop)
                values = re.findall(r"[-+]?\d+(?:\.\d+)?%", row["value"]) if row else []
                if row and len(values) >= 6:
                    share_periods[share][period] = {
                        "status": "EXTRACTED", "fund_pct": values[0][:-1],
                        "benchmark_pct": values[2][:-1], "page": row["page"], "url": row["url"]}
                elif row and re.search(r"[\u2014\u2013\uFF0D-]\s+[\u2014\u2013\uFF0D-]",
                                       row["value"]):
                    share_periods[share][period] = {"status": "REPORT_NOT_DISCLOSED",
                                                    "page": row["page"], "url": row["url"]}
                else:
                    share_periods[share][period] = {"status": "EXTRACTION_FAILED"}
    benchmark = field(r"^业绩比较基准\s+(.+)")
    equity = field(r"^其中\uFF1A股票\s+[\d,.]+\s+([\d.]+)$")
    manufacturing = field(r"^C\s+制造业\s+[\d,.]+\s+([\d.]+)$")
    financial = field(r"^J\s+金融业\s+[\d,.]+\s+([\d.]+)$")
    holdings = _top_holdings(lines, source.group())
    top = top_weight = None
    if holdings and holdings[1]["rank"] != 1:
        first = holdings[0]
        location = {k: first[k] for k in ("page", "line", "url")}
        top = dict(location, value=first["name"])
        top_weight = dict(location, value=first["weight_pct_nav"])
    manager = None
    appointment = None
    for number, (page, content) in sorted(lines.items()):
        surrounding = "".join(lines.get(number + i, (0, ""))[1] for i in range(1, 4))
        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", content) and "本基金现任基" in surrounding:
            date_match = re.search(r"(\d{4}-\d{2}-\d{2})\s+[\uFF0D-]", surrounding)
            if date_match:
                manager = {"value": content, "page": page, "line": number, "url": source.group()}
                appointment = {"value": date_match.group(1), "page": page,
                               "line": number + 3, "url": source.group()}
                break
    retrieved = re.search(r"Retrieved (\d{4}-\d{2}-\d{2})", text)
    return {"identity": "002340", "source_kind": "WEB_EXCERPT_NOT_ORIGINAL_PDF",
            "source_url": source.group(), "input_sha256": hashlib.sha256(raw).hexdigest(),
            "excerpt_retrieved_date": retrieved.group(1) if retrieved else None,
            "online_update_status": "NOT_CHECKED",
            "report_date": report_date, "publication": publication, "manager": manager,
            "appointment": appointment, "benchmark_excerpt": benchmark,
            "quarter_return_pct": quarter, "benchmark_return_pct": benchmark_return,
            "quarter_return_c_pct": quarter_c, "benchmark_return_c_pct": benchmark_c,
            "share_periods": share_periods,
            "stock_pct_total_assets": equity, "manufacturing_pct_nav": manufacturing,
            "financial_pct_nav": financial, "largest_holding": top,
            "largest_holding_pct_nav": top_weight, "top_holdings": holdings,
            "limitations": ["浏览工具返回的节选, 非原始PDF; 未自动检查最新披露",
                            "基准字段可能跨行, 必须回看原文",
                            "前十大若节选不完整, 不可据缺失推断退出或卖出"]}


def compare(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    if old["identity"] != new["identity"] or not old["report_date"] or not new["report_date"]:
        raise ValueError("IDENTITY_OR_PERIOD_MISSING")
    def day(report: dict[str, Any]) -> date:
        parts = re.findall(r"\d+", report["report_date"]["value"])
        return date(*(int(part) for part in parts))

    if day(old) > day(new):
        raise ValueError("PERIOD_ORDER_REVERSED")
    changes = []
    for key in ("manager", "appointment", "benchmark_excerpt", "stock_pct_total_assets",
                "manufacturing_pct_nav", "financial_pct_nav", "largest_holding",
                "largest_holding_pct_nav"):
        a, b = old.get(key), new.get(key)
        if a is not None and b is not None and a["value"] != b["value"]:
            changes.append({"field": key, "old": a, "new": b,
                            "status": "REQUIRES_REVIEW" if key == "benchmark_excerpt"
                            else "DISCLOSED_FIELD_DIFFERENCE"})
    result: dict[str, Any] = {
        "changes": changes, "quarter_excess_pp": None,
        "input_change": "SAME_INPUT" if old["input_sha256"] == new["input_sha256"]
                        else "DIFFERENT_INPUT_NOT_PROOF_OF_REPORT_CHANGE",
        "report_change": "DIFFERENT_PERIOD" if day(old) != day(new)
                         else "SAME_PERIOD_CONTENT_NOT_VERIFIED",
        "judgment_change": "UNKNOWN_NO_SAVED_PRIOR_JUDGMENT",
    }
    old_holdings = {item["code"]: item for item in old["top_holdings"]}
    new_holdings = {item["code"]: item for item in new["top_holdings"]}
    complete = _complete_top_ten(old["top_holdings"]) and _complete_top_ten(new["top_holdings"])
    result["holdings_comparison"] = {
        "status": "COMPLETE_TOP_TEN" if complete else "INCOMPLETE_EXCERPT",
        "entered_top_ten": [new_holdings[k] for k in sorted(new_holdings.keys() - old_holdings)]
        if complete else [],
        "left_top_ten": [old_holdings[k] for k in sorted(old_holdings.keys() - new_holdings.keys())]
        if complete else [],
        "warning": "前十名变化不等于买入或卖出; 不代表全部持仓。",
    }
    fund, benchmark = new["quarter_return_pct"], new["benchmark_return_pct"]
    if fund and benchmark:
        result["quarter_excess_pp"] = str(Decimal(fund["value"]) - Decimal(benchmark["value"]))
    essential = ("manager", "appointment", "benchmark_excerpt", "stock_pct_total_assets",
                 "manufacturing_pct_nav", "quarter_return_pct", "benchmark_return_pct")
    missing = [f"{side}.{key}" for side, report in (("previous", old), ("current", new))
               for key in essential if report.get(key) is None]
    result["missing_fields"] = missing
    if missing:
        result["judgment"] = (
            "部分字段不完整; 已提取的数据可单独观察, 缺失字段相关判断暂不可得。"
        )
    elif any(change["status"] == "DISCLOSED_FIELD_DIFFERENCE" for change in changes):
        result["judgment"] = (
            "继续观察主动管理; 披露仓位和同期基准差距值得复核, "
            "但不能据此归因经理能力或判定是否持有。"
        )
    elif changes:
        result["judgment"] = "基准节选存在差异, 需要核对全文后判断; 不能仅凭文本差异下结论。"
    else:
        result["judgment"] = "已提取的字段没有新增影响判断的证据; 未覆盖事项仍需核查。"
    result["support"] = (
        {"text": "两期披露的基金经理和任职日期一致, 为继续观察提供可追溯对象; 不证明能力。",
         "evidence": [old["manager"], old["appointment"], new["manager"], new["appointment"]]}
        if all((old["manager"], old["appointment"], new["manager"], new["appointment"]))
        and old["manager"]["value"] == new["manager"]["value"]
        and old["appointment"]["value"] == new["appointment"]["value"]
        else {"text": "经理连续性证据缺失或变化, 需核对。", "evidence": []}
    )
    result["opposition"] = (
        {"text": "披露的季度基金增长率与基准差额需核查; 不能用来解释持仓贡献。",
         "evidence": [fund, benchmark]}
        if fund and benchmark else {"text": "本期收益比较缺失。", "evidence": []}
    )
    result["basis"] = (
        "披露净值增长率按规则考虑分红, 不含个人交易费用; 基准变化影响尚未分解。"
    )
    industry_change = next((c for c in changes if c["field"] == "manufacturing_pct_nav"), None)
    result["industry_interpretation"] = (
        {"text": "制造业占比变化反映两个报告时点的配置差异; "
                 "不能单独证明主动减仓或解释收益差额。",
         "evidence": [industry_change["old"], industry_change["new"]]}
        if industry_change else None
    )
    result["follow_up"] = (
        "核查基准变更的可比影响、持仓贡献和交易, 以及下一期披露; "
        "若经理变动、基准或持续的风险调整后表现得到新证据, 重新审视判断。"
    )
    return result


def render(previous: dict[str, Any], current: dict[str, Any], analysis: dict[str, Any]) -> str:
    def value(item: dict[str, Any] | None) -> str:
        return (f"{item['value']} (PDF物理第{item['page']}页, {item['url']})"
                if item else "缺失")

    is_pdf = current["source_kind"] == "EXTERNALLY_SUPPLIED_OFFICIAL_PDF"
    title = "002340 离线披露研究 (外部提供的官方PDF, 本系统未联网下载)" if is_pdf else (
        "002340 离线披露研究 (浏览器文本节选, 并非PDF直读)"
    )
    acquired = current.get("saved_at") if is_pdf else current.get("excerpt_retrieved_date")
    lines = [title,
             f"上期截止: {value(previous['report_date'])}",
             f"本期截止: {value(current['report_date'])}",
             f"本期开始: {current.get('report_start', '未提取')}",
             f"本期送出日: {value(current['publication'])}",
             f"本期资料获取时间: {acquired or '未知'}",
             "最近成功检查更新时间: 未记录; 本次更新结果: 未检查。不能断言资料最新。",
             f"输入变化: {analysis['input_change']}; 报告变化: {analysis['report_change']}",
             f"判断变化: {analysis['judgment_change']}",
             f"当前判断: {analysis['judgment']}",
             f"支持: {analysis['support']['text']}"]
    for evidence in analysis["support"]["evidence"]:
        lines.append(f"  证据: {value(evidence)}")
    lines.append(f"反方: {analysis['opposition']['text']}")
    for evidence in analysis["opposition"]["evidence"]:
        lines.append(f"  证据: {value(evidence)}")
    if is_pdf:
        lines.append(f"A类本期增长率: {value(current['quarter_return_pct'])}; "
                     f"同期基准: {value(current['benchmark_return_pct'])}")
        lines.append(f"C类本期增长率: {value(current['quarter_return_c_pct'])}; "
                     f"同期基准: {value(current['benchmark_return_c_pct'])}")
        for share, periods in current.get("share_periods", {}).items():
            for period, data in periods.items():
                if data["status"] == "EXTRACTED":
                    lines.append(f"{share}类 {period}: 基金 {data['fund_pct']}%, "
                                 f"基准 {data['benchmark_pct']}% "
                                 f"(PDF物理第{data['page']}页, {data['url']})")
                else:
                    labels = {"NOT_APPLICABLE": "不适用 (存续期不足)",
                              "REPORT_NOT_DISCLOSED": "报告未披露",
                              "EXTRACTION_FAILED": "解析失败"}
                    extra = (f" (PDF物理第{data['page']}页, {data['url']})"
                             if data.get("page") and data.get("url") else "")
                    lines.append(f"{share}类 {period}: {labels.get(data['status'], data['status'])}"
                                 + extra)
        footnote = current.get("benchmark_change_footnote")
        lines.append(f"基准脚注: {value(footnote)}")
        for report in (previous, current):
            commentary = report.get("manager_commentary")
            if commentary:
                sentences = re.split(r"(?<=。)", commentary["value"])
                selected = [s for s in sentences if ("配置" in s or "表现也弱于市场" in s)
                            and "四季度" not in s]
                lines.append("管理人解释 (非独立归因): " + " ".join(selected[:3]) +
                             f" (PDF物理第{commentary['page']}页, {commentary['url']})")
            else:
                lines.append("管理人解释: 未提取。")
    excess = analysis["quarter_excess_pp"]
    lines.append(f"计算: 本期基金减同期基准 = {excess}个百分点" if excess is not None
                 else "计算: 缺少基金或基准收益, 无法计算差额。")
    lines.append("披露字段差异 (百分比字段分母见字段名, 基准节选须人工复核):")
    labels = {"manager": "基金经理", "appointment": "任职日期", "benchmark_excerpt": "业绩基准",
              "stock_pct_total_assets": "股票占总资产%",
              "manufacturing_pct_nav": "境内制造业占净资产%",
              "financial_pct_nav": "境内金融业占净资产%", "largest_holding": "第一大持仓",
              "largest_holding_pct_nav": "第一大持仓占净资产%"}
    for change in analysis["changes"]:
        lines.append(f"  {labels.get(change['field'], change['field'])} [{change['status']}]: "
                     f"{value(change['old'])} -> {value(change['new'])}")
    if not analysis["changes"]:
        lines.append("  已提取字段无差异; 这不证明缺失字段没有变化。")
    interpretation = analysis["industry_interpretation"]
    if interpretation:
        lines.append(f"解释: {interpretation['text']}")
        for evidence in interpretation["evidence"]:
            lines.append(f"  证据: {value(evidence)}")
    if analysis["missing_fields"]:
        lines.append("缺失字段: " + ", ".join(analysis["missing_fields"]))
    lines.extend([f"前十名比较: {analysis['holdings_comparison']['status']}; "
                  f"{analysis['holdings_comparison']['warning']}",
                  f"口径: {analysis['basis']}", f"后续: {analysis['follow_up']}",
                  ("未完成: 未列期限或提取失败的字段须逐项核验, 当前持仓与定量归因未知; "
                   "在线发现和更新未验证。" if is_pdf else
                   "未完成: 基准跨行全文、节选完整性及原始PDF核验; 当前敞口、归因未知。")])
    for key, label in (("entered_top_ten", "本期进入前十"),
                       ("left_top_ten", "本期未列前十")):
        for item in analysis["holdings_comparison"][key]:
            lines.append(f"  {label}: {item['code']} {item['name']} {item['weight_pct_nav']}% "
                         f"(第{item['page']}页, {item['url']})")
    return "\n".join(lines)
