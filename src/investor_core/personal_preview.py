"""Compare weekly allocations against dated, disclosed portions of a holdings snapshot."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from investor_core.personal_brief import Json, money, unique

ZERO = Decimal(0)
HUNDRED = Decimal(100)


def percent(value: str) -> Decimal:
    number = Decimal(value)
    if not number.is_finite() or not 0 <= number <= HUNDRED:
        raise ValueError("Invalid disclosed percentage")
    return number


def amounts(targets: Json, budget: Decimal, defer: bool, nasdaq: Decimal) -> Json:
    targets = {k: Decimal(str(v)) for k, v in targets.items()}
    if (
        set(targets) != {"022463", "000032", "002340", "nasdaq_shared"}
        or any(v < 0 for v in targets.values())
        or sum(targets.values()) != budget
        or not 0 <= nasdaq <= targets["nasdaq_shared"]
    ):
        raise ValueError("Weekly allocation conflicts with budget or shared Nasdaq allowance")
    targets["002340"] = ZERO if defer else targets["002340"]
    targets["nasdaq_shared"] = nasdaq
    targets["cash"] = budget - sum(targets.values())
    return {k: money(v) for k, v in targets.items()}


def preview(
    root: Path, spec: Json, funds: dict[str, Json], snapshot: Json, records: Json, end: date
) -> Json:
    period = date.fromisoformat(spec["period"])
    checked = date.fromisoformat(spec["checked_on"])
    channel = spec["channel"]
    if not period <= checked <= end or date.fromisoformat(channel["checked_on"]) > end:
        raise ValueError("Preview evidence postdates its cutoff")
    positions: dict[str, dict[str, Decimal]] = defaultdict(dict)
    names: dict[str, str] = {}
    kinds: dict[str, str] = {}
    coverage = {}
    top_weights: dict[str, Decimal] = {}
    holdings = {h["code"]: h for h in unique(snapshot["holdings"], "code")}
    values = {c: Decimal(h["value_cny"]) for c, h in holdings.items()}
    weights = {c: percent(h["weight_pct"]) for c, h in holdings.items()}
    visible_value = sum(values.values(), ZERO)
    page_weight = sum(weights.values(), ZERO)
    unknown = []
    sectors: dict[str, dict[str, Decimal]] = defaultdict(dict)
    sovereign: dict[str, Decimal] = {}
    for c in holdings:
        f = funds[c]
        doc = spec["disclosures"].get(c)
        if not doc or doc["period"] != spec["period"] or f["period"] != spec["period"]:
            unknown.append(c + " 缺同季披露")
            continue
        if hashlib.sha256((root / doc["file"]).read_bytes()).hexdigest() != doc["sha256"]:
            raise ValueError("Preview disclosure checksum mismatch")
        via = f["position_source"] != c
        if via and doc.get("target_code") != f["position_source"]:
            raise ValueError("Target ETF identity mismatch")
        known_factor = not via or doc.get("target_pct_nav") is not None
        factor = percent(doc["target_pct_nav"]) / HUNDRED if via and known_factor else Decimal(1)
        if not known_factor:
            unknown.append(c + " 目标配置比例未知, 穿透证券未计入")
        top = ZERO
        extra = ZERO
        for rows, scale, kind, is_top in (
            (f["positions"] if known_factor else [], factor, "股票", True),
            (doc["direct_equity"], Decimal(1), "股票", True),
            (doc["extra_target_equity"] if known_factor else [], factor, "股票", False),
            (doc["bonds"], Decimal(1), "债券", False),
        ):
            for row in unique(rows, "code"):
                sec = row["code"]
                pct = percent(row["pct_nav"]) * scale
                names[sec] = row["name"]
                if kinds.setdefault(sec, kind) != kind:
                    raise ValueError("Security identity conflict")
                positions[sec][c] = positions[sec].get(c, ZERO) + pct
                if kind == "股票":
                    if is_top:
                        top += pct
                    else:
                        extra += pct
        top_weights[c] = top
        coverage[c] = {
            "top_pct_product_nav": money(top) if known_factor else None,
            "known_top_pct": money(top),
            "extra_equity_pct": money(extra),
            "target_pct_nav": doc.get("target_pct_nav"),
            "source": doc["url"],
            "sections": doc["sections"],
            "target_source": f["sources"][0]["url"] if via else None,
        }
        if "manufacturing_direct" in doc:
            sectors["境内股票制造业"][c] = percent(doc["manufacturing_direct"])
        if "manufacturing_target" in doc and known_factor:
            sectors["境内股票制造业"][c] = sectors["境内股票制造业"].get(
                c, ZERO
            ) + factor * percent(doc["manufacturing_target"])
        if "target_it_gics" in doc and known_factor:
            sectors["目标ETF信息技术(GICS)"][c] = factor * percent(doc["target_it_gics"])
        if "treasury" in doc:
            sovereign[c] = percent(doc["treasury"])

    def contribution(legs: dict[str, Decimal], *, include_visible: bool = False) -> Json:
        cash = sum((values[c] * v / HUNDRED for c, v in legs.items()), ZERO)
        weight = sum((weights[c] * v / HUNDRED for c, v in legs.items()), ZERO)
        result: Json = {
            "cny": money(cash),
            "snapshot_pct": money(weight),
            "funds": {
                c: {"pct_product_nav": str(v), "cny": money(values[c] * v / HUNDRED)}
                for c, v in legs.items()
            },
        }
        if include_visible:
            result["visible_value_pct"] = (
                money(cash / visible_value * HUNDRED) if visible_value else None
            )
        return result

    shared = {
        s: dict(name=names[s], kind=kinds[s], **contribution(legs))
        for s, legs in positions.items()
        if len(legs) > 1
    }
    sums: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for sec in shared:
        for c, w in positions[sec].items():
            sums[kinds[sec]][c] += w
    issuer = {}
    for label, codes in spec["issuer_classes"].items():
        legs: dict[str, Decimal] = defaultdict(Decimal)
        for sec in dict.fromkeys(codes):
            for c, v in positions.get(sec, {}).items():
                legs[c] += v
        if legs:
            issuer[label] = contribution(legs)
    if sovereign:
        issuer["中国国债(按国债类别表)"] = contribution(sovereign)
    sector = {label: contribution(legs) for label, legs in sectors.items()}
    targets = snapshot["whole_week_targets"]
    budget = Decimal(str(records["budget_cny"]))
    cap = Decimal(str(targets["nasdaq_shared"]))
    start = date.fromisoformat(records["week"][1]) + timedelta(days=1)
    week = [start.isoformat(), (start + timedelta(days=6)).isoformat()]
    if week != spec["week"]:
        raise ValueError("Preview is scoped to a different budget week")
    next_check = spec["focus"]
    capacity = channel.get("verified_week_capacity")
    if capacity:
        if (
            capacity["week"] != week
            or not capacity.get("source")
            or date.fromisoformat(capacity["observed_on"]) > end
            or Decimal(str(capacity["cny"])) < 0
        ):
            raise ValueError("Channel capacity lacks evidence for preview week")
        cap = min(cap, Decimal(str(capacity["cny"])))
        next_check = spec["focus_value"]
    scenarios = {
        label: [amounts(targets, budget, defer, x) for x in [ZERO, cap]]
        for label, defer in [("恢复原安排", False), ("暂缓价值新增", True)]
    }
    focus: dict[str, Json] = {}
    effects = {}
    lines = [
        f"下周只读预览 {week[0]} 至 {week[1]}。预算 {money(budget)} 元, 上周留存不结转。",
        f"持仓按 {snapshot['asof']} 的截图金额及页面占比, 套用 {period} 季报的净资产权重。",
        f"{len(holdings)} 只可见基金合计 {money(visible_value)} 元, 占平台持仓页总额的"
        f" {money(page_weight)}% (页面各行四舍五入)。下列穿透占比沿用页面权重。",
        "同一证券按基金分别累计, 同一联接的直接和间接持股合并。金额是截图市值估算。",
    ]
    for c, row in coverage.items():
        lines.append(
            f"{c} 已核股票前十行覆盖净资产 {row['known_top_pct']}%, "
            f"补充股票表 {row['extra_equity_pct']}%。"
            + (
                f"目标ETF占联接净资产 {row['target_pct_nav']}%。"
                if row["target_pct_nav"] is not None
                else ""
            )
        )

    def both_bases(total: Json) -> str:
        visible_share = total["visible_value_pct"]
        page = f"约占平台持仓页总额 {total['snapshot_pct']}%"
        return page + (f", 占可见基金金额 {visible_share}%" if visible_share else "")

    top_total = contribution(top_weights, include_visible=True)
    lines.append(
        f"前十股票表穿透金额约 {top_total['cny']} 元, {both_bases(top_total)}。"
        "其余含债券、现金及其他资产, 无法逐一识别。"
    )
    for s, item in shared.items():
        lines.append(
            f"{item['kind']} {s} {item['name']} 约 {item['cny']} 元 ({item['snapshot_pct']}%)。"
        )
    for label, item in issuer.items():
        lines.append(f"发行人 {label} 约 {item['cny']} 元 ({item['snapshot_pct']}%)。")
    for label, item in sector.items():
        lines.append(f"行业 {label} 约 {item['cny']} 元 ({item['snapshot_pct']}%)。")
    for c in ("002340", "001532"):
        if c not in coverage:
            continue
        marginal = Decimal(str(targets["002340"])) if c == "002340" else values[c]
        detail: list[Json] = [
            {
                "code": s,
                "name": names[s],
                "shared": len(legs) > 1,
                "pct_nav": str(legs[c]),
                "cny": money(marginal * legs[c] / HUNDRED),
            }
            for s, legs in positions.items()
            if c in legs and kinds[s] == "股票"
        ]
        duplicate = sums["股票"].get(c, ZERO)
        listed = sum((Decimal(r["pct_nav"]) for r in detail), ZERO)
        focus[c] = {
            "base": money(marginal),
            "shared": money(marginal * duplicate / HUNDRED),
            "distinct_in_sample": money(marginal * (listed - duplicate) / HUNDRED),
            "outside": money(marginal * (1 - listed / HUNDRED)),
            "positions": detail,
        }
        attribution = focus[c]
        lines.append(
            f"{c} 按 {attribution['base']} 元估算, 已核同股 {attribution['shared']} 元, "
            f"仅在本产品所列股票中出现 {attribution['distinct_in_sample']} 元, "
            f"股票明细以外 {attribution['outside']} 元。"
        )
    shared_totals = {}
    for kind, legs in sums.items():
        total = contribution(legs, include_visible=True)
        lines.append(f"已核重复{kind}合计 {total['cny']} 元, {both_bases(total)}。")
        shared_totals[kind] = total
    summary = [
        lines[0],
        spec["thesis"],
        f"当前订单材料覆盖 {records['week'][0]} 至 {records['week'][1]}。"
        f"方案周 {week[0]} 的剩余可投入额待当期核对。下表列整周目标, 预览尚未获批。",
        "决定当日核本人渠道剩余额度和费用、该周已申请订单 (含在途)及影响建议的新证据。",
    ]
    for label, (lo, hi) in scenarios.items():
        scenario_effects = {}
        for metric, legs in [("重复股票", sums["股票"]), ("境内制造业", sectors["境内股票制造业"])]:
            estimate = sum((Decimal(lo[c]) * legs[c] / HUNDRED for c in legs if c in lo), ZERO)
            scenario_effects[metric] = money(estimate)
        effects[label] = scenario_effects

        summary.append(
            f"{label}。A500 {lo['022463']}, 信用债 {lo['000032']}, "
            f"价值 {lo['002340']}, 纳指共享 0 至 {hi['nasdaq_shared']}, "
            f"对应留存 {lo['cash']} 至 {hi['cash']} 元。"
        )
        summary.append(
            f"以上境内产品新增中可识别的同股 {scenario_effects['重复股票']} 元, "
            f"境内制造业 {scenario_effects['境内制造业']} 元。"
        )
    other = [code for code in holdings if code not in {*targets, "040046"}]
    if other:
        summary.append("两案其余已持产品 " + "、".join(other) + " 新增均为0元。")
    sensitivity = Decimal(str(targets["002340"])) / 10
    summary.append(
        f"恢复方案参与价值选股的后续涨跌。暂缓方案留存现金。"
        f"若价值基金相对现金变动10%, 两案约差 {money(sensitivity)} 元, "
        "仅用于说明金额敏感度, 尚未计入当次渠道费用。"
    )
    lines = [*summary, *lines[1:]]
    lines.extend(
        [
            spec["satellite"],
            channel["checked_on"] + " " + channel["original"] + " " + channel["original_url"],
            channel["alternate"] + " " + channel["alternate_url"],
            "按投入净额近似含费预算估算。费用、市场变化及未披露部分会使实际暴露不同。",
            "同一发行人可有多个证券代码。国债按类别表汇总, 已包含所列同券。",
            "前十表展示持股差异。组合波动或回撤是否下降, 仍需同区间含分红回报和组合对照。",
            "报告中显示0.00%的非零持仓只保留其披露精度。部分同股无法证明产品可互换。",
            "股票、债券、发行人、行业是不同观察口径, 不相加。季报之外的持仓及变化未知。",
            *unknown,
        ]
    )
    return {
        "week": week,
        "period": spec["period"],
        "checked_on": spec["checked_on"],
        "coverage": coverage,
        "portfolio_top": top_total,
        "shared": shared,
        "shared_totals": shared_totals,
        "denominators": {
            "visible_cny": money(visible_value),
            "page_weight_pct": money(page_weight),
        },
        "issuer": issuer,
        "sectors": sector,
        "focus": focus,
        "scenarios": scenarios,
        "effects": effects,
        "recommendation": spec["recommendation"],
        "assessment": [spec["thesis"], spec["satellite"]],
        "channel": channel,
        "unknown": unknown,
        "lines": lines,
        "next_check": next_check,
    }
