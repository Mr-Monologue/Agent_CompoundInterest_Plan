"""Weekly fund observations using source-bound packets and the disclosure baseline."""
# ruff: noqa: RUF001
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from investor_core.market_observation import ObservationPacket, observe

METHOD = "weekly-022463-v2"


def _value_benchmark(packet: ObservationPacket) -> tuple[Decimal | None, str]:
    """2026-07-27 prospectus, part IX.5.3 and XII.4.10. FX in CNY per HKD."""
    if packet.period_start < date(2026, 7, 27):
        return None, "窗口涉及旧基准，需分段复核。"
    specs = {"csi-000906": ("PRICE_INDEX", "CNY"), "hsi": ("PRICE_INDEX", "HKD"),
             "hkd-cny": ("FX_RATE", "CNY/HKD"), "cba00623": ("PRICE_INDEX", "CNY")}
    values = {s.id: {p.date: p.value for p in s.closes} for s in packet.series
              if specs.get(s.id) == (s.basis, s.currency)}
    days = packet.expected_sessions
    missing = [key for key in specs if not days or not set(days) <= values.get(key, {}).keys()]
    if missing:
        return None, ("正式基准日序列不全或口径不符：" + ", ".join(missing)
                      + "。不能据此判断基金跑赢或跑输。")
    assert days is not None
    csi, hsi, fx, bond = (values[k] for k in specs)
    growth = Decimal(1)
    for a, b in pairwise(days):
        growth *= (Decimal("0.7") * csi[b] / csi[a]
                   + Decimal("0.2") * (hsi[b] * fx[b]) / (hsi[a] * fx[a])
                   + Decimal("0.1") * bond[b] / bond[a])
    pct = (growth - 1) * 100
    return pct, f"按招募说明书逐日复算基准 {pct:+.4f}%（恒指按当日港币中间价折算）。"


def study(path: Path, state_dir: Path, expected_code: str | None = None) -> dict[str, Any]:
    envelope = json.loads(path.read_text(encoding="utf-8-sig"))
    packet = ObservationPacket.model_validate(envelope["observation"])
    context = envelope["context"]
    if expected_code is not None and context["code"] != expected_code:
        raise ValueError("WEEKLY_IDENTITY_MISMATCH")
    if context["code"] in {"000032", "002340", "040046"}:
        return _other_study(envelope, packet, state_dir)
    if context["code"] != "022463" or context["benchmark"] != "CSI_A500_95_CASH_5":
        raise ValueError("UNSUPPORTED_WEEKLY_STUDY")
    source_ids = {source.id for source in packet.sources}
    baseline_path = state_dir / "022463.baseline.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    if baseline.get("code") != "022463":
        raise ValueError("BASELINE_IDENTITY_MISMATCH")
    report = observe(packet)
    by_id = {row.id: row for row in report.results}
    fund = by_id.get("fund-022463")
    index = by_id.get("csi-000510")
    if ((fund and fund.basis != "UNIT_NAV") or (index and index.basis != "PRICE_INDEX")):
        raise ValueError("WEEKLY_SERIES_BASIS_MISMATCH")
    dividend_clear = (context.get("dividend_status") == "NO_DISTRIBUTION_FOUND"
                      and context.get("dividend_source_id") in source_ids)
    rate_value = context.get("cash_proxy_annual_pct")
    cash_rate = Decimal(rate_value) if rate_value is not None else None
    if cash_rate is not None and (not cash_rate.is_finite() or not 0 <= cash_rate <= 100):
        raise ValueError("INVALID_CASH_PROXY_RATE")
    if context.get("cash_proxy_source_id") not in source_ids:
        cash_rate = None
    reference = None
    gap = None
    price_gap = None
    direction = None
    if (fund and index and fund.period_return_pct is not None
            and index.period_return_pct is not None and dividend_clear):
        # Recompute from unrounded endpoint values, not the displayed rounded return.
        items = {item.id: {close.date: close.value for close in item.closes}
                 for item in packet.series}
        f = items[fund.id][packet.period_end] / items[fund.id][packet.period_start] - 1
        i = items[index.id][packet.period_end] / items[index.id][packet.period_start] - 1
        direction = ("方向一致" if f * i > 0 else "方向不同" if f * i < 0 else "至少一方持平")
        price_gap = str(((f - i) * 100).quantize(Decimal("0.0001")))
    if price_gap is not None and cash_rate is not None:
        # Explicit proxy: annual rate in percent, seven calendar days, 365-day simple accrual.
        days = Decimal((packet.period_end - packet.period_start).days)
        approximate = i * Decimal("0.95") + (cash_rate / 100) * days / 365 * Decimal("0.05")
        reference = str((approximate * 100).quantize(Decimal("0.01")))
        gap = str(((f - approximate) * 100).quantize(Decimal("0.01")))
    if gap is None:
        judgment = "比较所需端点、分红或利率证据不足，不能形成基金相对基准的判断。"
    elif direction == "方向一致":
        judgment = ("本周基金与中证A500同期方向一致，近似复合基准比较支持短期跟踪观察；"
                    "一周不能证明长期跟踪质量或归因超额。")
    else:
        judgment = (f"本周基金与中证A500同期{direction}，需要核查数据及跟踪原因；"
                    "一周不能证明长期跟踪质量或归因超额。")
    lines = [f"022463 本周研究: {packet.period_start} 收盘至 {packet.period_end} 收盘",
             "资料采集及整理: " + context.get("collector", "未知") + "; 程序未自行联网。",
             "资料获取时间: " + context.get("access_time", "未知"),
             report.display_text,
             "分红核查: " + (context.get("dividend_note", "缺少分红证据")
                           if dividend_clear else "分红未可靠核实，不能计算可比收益差。"),
             (f"基金减中证A500价格指数 {price_gap}个百分点；价格指数不含股息再投资，"
              "这不是管理超额收益。" if price_gap is not None else
              "基金对价格指数的比较：端点或分红证据不足。"),
             (f"按95%指数及5%活期近似复合基准 {reference}%; "
              f"基金减近似基准 {gap}个百分点。"
              f"假设活期年利率 {cash_rate}%、按自然日/365单利计算；"
              "基准实际采用的利率及日度复利口径尚未核实，此值不是官方精确基准收益。"
              if gap is not None else "复合基准比较：资料不足，未计算。"),
             "费用口径: 基金单位净值已反映计提的持续费用，不再重复扣除。",
             "本次研究判断: " + judgment,
             "与季度基线: 补充了本周价格跟踪证据，季末配置和长期跟踪判断并未由此证明改变。",
             "后续: 核查基准完整日序列、现金利率、官方基准值和长期跟踪误差。"]
    facts = {"period_start": str(packet.period_start), "period_end": str(packet.period_end),
             "series": [{"id": series.id, "basis": series.basis,
                          "closes": [{"date": str(close.date), "value": str(close.value)}
                                     for close in series.closes]}
                         for series in packet.series],
             "dividend_status": context.get("dividend_status", "UNKNOWN"),
             "cash_proxy_annual_pct": str(cash_rate) if cash_rate is not None else None,
             "method": METHOD,
             "judgment": judgment}
    fingerprint = hashlib.sha256(json.dumps(facts, sort_keys=True, ensure_ascii=False,
                                            separators=(",", ":")).encode("utf-8")).hexdigest()
    weekly_dir = state_dir / "weekly"
    weekly_dir.mkdir(parents=True, exist_ok=True)
    record_path = weekly_dir / f"022463-{packet.period_end}-{fingerprint}.json"
    record = {"generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
              "baseline_path": str(baseline_path), "baseline_judgment": baseline["judgment"],
              "facts": facts, "packet": envelope, "judgment": judgment,
              "next_checks": "官方复合基准、银行活期利率、完整指数日序列和长期跟踪误差"}
    created = False
    try:
        with record_path.open("x", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, indent=2)
        created = True
    except FileExistsError:
        pass
    event_text = "已保存本周新观察。" if created else "本周事实未变，复用已有观察。"
    lines.append("研究事件: " + event_text)
    return {"display_text": "\n".join(lines), "facts": facts, "reference_pct": reference,
            "price_gap_pp": price_gap,
            "gap_pp": gap, "event_created": created, "record_path": str(record_path)}


def _other_study(envelope: dict[str, Any], packet: ObservationPacket,
                 state_dir: Path) -> dict[str, Any]:
    """Reuse source validation and path calculations; annotations remain human-authored."""
    context = envelope["context"]
    code = context["code"]
    baseline_path = state_dir / f"{code}.baseline.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    if baseline.get("code") != code:
        raise ValueError("BASELINE_IDENTITY_MISMATCH")
    fund = next((item for item in packet.series if item.id == f"fund-{code}"), None)
    if fund is None or fund.basis != "UNIT_NAV":
        raise ValueError("WEEKLY_SERIES_BASIS_MISMATCH")
    report = observe(packet)
    lines = [f"{code} 本周观察（人工作来源核验与分析，程序计算）：",
             "采集: " + context.get("collector", "未知"),
             "获取时间: " + context.get("access_time", "未知"), report.display_text]
    if "overseas_observation" in envelope:
        overseas = ObservationPacket.model_validate(envelope["overseas_observation"])
        if overseas.as_of != packet.as_of:
            raise ValueError("OBSERVATION_CUTOFF_MISMATCH")
        lines.extend(["海外市场独立日历（日期不与基金净值强行对齐）:",
                      observe(overseas).display_text])
        if code == "040046":
            lines.extend(_nasdaq_common_windows(packet, overseas))
    if code == "000032":
        rate = context.get("yield_comparison")
        if rate and rate.get("source_id") in {s.id for s in packet.sources}:
            start, end = Decimal(rate["start_pct"]), Decimal(rate["end_pct"])
            if not start.is_finite() or not end.is_finite():
                raise ValueError("INVALID_YIELD")
            bp = ((end - start) * 100).quantize(Decimal("0.01"))
            lines.append(f"{rate['label']}: {start}% → {end}%，变动 {bp} 基点；"
                         "收益率不等于债券指数收益，不能单独解释基金净值。")
    benchmark_pct = None
    if code == "002340":
        benchmark_pct, explanation = _value_benchmark(packet)
        lines.append(explanation)
        nav = {p.date: p.value for p in fund.closes}
        if (benchmark_pct is not None and fund.currency == "CNY"
                and packet.period_start in nav and packet.period_end in nav):
            nav_pct = (nav[packet.period_end] / nav[packet.period_start] - 1) * 100
            lines.append(f"A类单位净值区间变化减复算基准 {nav_pct - benchmark_pct:+.4f} 个百分点。")
    for item in context.get("annotations", []):
        if not set(item.get("source_ids", [])).issubset({s.id for s in packet.sources}):
            raise ValueError("UNKNOWN_ANNOTATION_SOURCE")
        lines.append("人工分析: " + item["text"])
    method = "002340-daily-benchmark-v2" if code == "002340" else "weekly-source-bound-v1"
    facts = {"method": method, "observation": packet.model_dump(mode="json"), "context": context,
             "overseas_observation": envelope.get("overseas_observation")}
    identity = {"method": facts["method"], "code": code,
                "period_start": str(packet.period_start), "period_end": str(packet.period_end),
                "series": packet.model_dump(mode="json")["series"],
                "yield_comparison": context.get("yield_comparison"),
                "annotations": context.get("annotations", []),
                "overseas_series": (overseas.model_dump(mode="json")["series"]
                                    if "overseas_observation" in envelope else None)}
    if code == "002340":
        identity["expected_sessions"] = packet.model_dump(mode="json")["expected_sessions"]
        facts["reconstructed_benchmark_pct"] = (
            str(benchmark_pct) if benchmark_pct is not None else None
        )
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False,
                                            separators=(",", ":")).encode("utf-8")).hexdigest()
    weekly_dir = state_dir / "weekly"
    weekly_dir.mkdir(parents=True, exist_ok=True)
    record_path = weekly_dir / f"{code}-{packet.period_end}-{fingerprint}.json"
    record = {"generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
              "baseline_path": str(baseline_path), "baseline_judgment": baseline["judgment"],
              "packet": envelope, "facts": facts}
    created = False
    try:
        with record_path.open("x", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, indent=2)
        created = True
    except FileExistsError:
        pass
    lines.append("研究事件: " + ("已保存本周新观察。" if created else
                              "本周事实未变，复用已有观察。"))
    return {"display_text": "\n".join(lines), "facts": facts,
            "event_created": created, "record_path": str(record_path)}


def _nasdaq_common_windows(
    fund_packet: ObservationPacket, overseas: ObservationPacket,
) -> list[str]:
    """Match valuation-date NAVs and index closes, without carrying a US holiday forward."""
    def values(
        packet: ObservationPacket, key: str, basis: str, currency: str,
    ) -> dict[date, Decimal]:
        for s in packet.series:
            if (s.id, s.basis, s.currency) == (key, basis, currency):
                return {p.date: p.value for p in s.closes
                        if packet.period_start <= p.date <= packet.period_end}
        return {}

    fund = values(fund_packet, "fund-040046", "UNIT_NAV", "CNY")
    target = values(fund_packet, "fund-159632", "UNIT_NAV", "CNY")
    ndx = values(overseas, "nasdaq100", "PRICE_INDEX", "USD")
    fx = values(overseas, "usd-cny", "FX_RATE", "CNY/USD")
    start = fund_packet.period_start
    lines = []
    for label, reference in (
        ("目标ETF人民币份额净值", target),
        ("按估值中间价折算的纳指100价格指数", {d: ndx[d] * fx[d] for d in ndx.keys() & fx.keys()}),
    ):
        common = fund.keys() & reference.keys()
        if start not in common or max(common) == start:
            lines.append(label + "缺少共同估值端点。")
            continue
        end = max(common)
        fund_pct = (fund[end] / fund[start] - 1) * 100
        ref_pct = (reference[end] / reference[start] - 1) * 100
        lines.append(f"{start} 至 {end} 共同区间：联接 {fund_pct:+.4f}%，"
                     f"{label} {ref_pct:+.4f}%，相差 {fund_pct - ref_pct:+.4f} 个百分点。")
    return lines
