"""Weekly evidence for a personal decision. Public conditions never prove account access."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from investor_core.personal_advice import _amount, sales_blocks, version_key
from investor_core.personal_brief import Json, money
from investor_core.personal_scan import adjusted
from investor_core.research_brief import INDEXES


def impact(holdings: list[Json], raw: Json, through: str) -> Json:
    """Replay the snapshot weights with exact endpoints. Do not infer shares."""
    start = str(date.fromisoformat(through) - timedelta(days=7))
    paths = {}
    values = {h["code"]: Decimal(h["value_cny"]) for h in holdings}
    total = sum(values.values(), Decimal(0))
    if not total or len(values) != len(holdings) or min(values.values()) < 0:
        raise ValueError("持仓金额或代码需要核实")
    for code in values:
        try:
            path = adjusted(raw["nav"][code], raw["div"][code])
        except (KeyError, ValueError, ArithmeticError):
            continue
        if start in path:
            paths[code] = path

    def window(day: str) -> Json:
        changes = {
            c: (series[day] / series[start] - 1).quantize(Decimal("1e-16")) + Decimal(0)
            for c, series in paths.items()
            if day in series
        }
        effects = {c: values[c] * move for c, move in changes.items()}
        covered = sum((values[c] for c in changes), Decimal(0))
        return {
            "through": day,
            "missing": sorted(values.keys() - changes.keys()),
            "coverage_pct": money(covered / total * 100),
            "covered_return_pct": money(sum(effects.values()) / covered * 100) if covered else None,
            "contribution_pp": {c: str(round(v / total * 100, 4)) for c, v in effects.items()},
            "moves": {c: money(move * 100) for c, move in changes.items()},
        }

    common = (
        set.intersection(*(set(p) for p in paths.values())) if len(paths) == len(values) else set()
    )
    last = max((day for day in common if start < day <= through), default=None)
    return {"start": start, "week": window(through), "common": window(last) if last else None}


def alternatives(result: Json, facts: Json) -> Json:
    """Re-price only unchosen targets. Never redistribute an unavailable leg to other funds."""
    week = result["application_week"]
    current = [r for r in result["advice_execution"] if r["week"] == week["week"]]
    if (
        not current
        or week["remaining"] is None
        or week["conflict"]
        or any(r["decisions"] or r["actual"]["orders"] for r in current)
    ):
        return {}
    last = current[-1]
    if _amount(last["comparison_cny"]) != _amount(week["remaining"]):
        return {}
    prior = last["allocations"][last["preferred"]]
    if not any(code != "cash" and _amount(amount) for code, amount in prior.items()):
        return {}
    cash = _amount(prior["cash"])
    removed = {}
    kept = {}
    for code, amount in prior.items():
        if code == "cash" or not _amount(amount):
            continue
        reasons = sales_blocks(facts, {code: amount})
        if reasons:
            removed[code] = reasons
            cash += _amount(amount)
        else:
            kept[code] = amount
    return {
        "previous": last["version"],
        "excluded": removed,
        "conditional": {**kept, "cash": money(cash)},
        "cash_only": {"cash": week["remaining"]},
    }


def weekly_brief(result: Json, screen: Json) -> Json:
    facts, raw = screen["facts"], screen["raw"]
    diagnosis = result["diagnosis"]
    exposure = impact(diagnosis["holdings"], raw, facts["through"])
    week = exposure["week"]
    moves = facts["moves"]
    lines = [
        f"{exposure['start']} 至 {facts['through']}, "
        + "、".join(f"{name} {moves.get(code, '待核')}%" for code, name in INDEXES.items()),
        f"按 {diagnosis['snapshot_at'][:10]} 可见产品金额固定权重模拟, "
        f"覆盖 {week['coverage_pct']}%, 覆盖部分收益 {week['covered_return_pct'] or '待核'}%。"
        "不代表实际账户收益。",
        "、".join(f"{c} {v}%" for c, v in week["moves"].items()),
    ]
    if week["missing"]:
        lines.append("缺周末共同净值或分红证据 " + "、".join(week["missing"]))
        if common := exposure["common"]:
            lines.append(
                f"全部可见持仓仅可共同比较到 {common['through']}, "
                f"模拟收益 {common['covered_return_pct']}%。"
            )
    if batch := result["common"]:
        lines.append(
            f"已核回执批次截至 {batch['day']}, 含费收益 {batch['return_pct']}%。"
            + "、".join(
                f"{leg['code']} {leg['day']} {leg['return_pct']}%"
                for leg in result["latest"]
                if leg
            )
        )
        lines.extend(
            f"{item['week'][0]} 记录 / {item['decision']}" for item in diagnosis["decision_review"]
        )
    if common := exposure["common"]:
        effects = common["contribution_pp"]
        ordered = sorted(effects, key=lambda c: Decimal(effects[c]))
        lines.append(
            f"截至 {common['through']} 贡献最高 {ordered[-1]} {effects[ordered[-1]]} "
            f"个百分点, 最低 {ordered[0]} {effects[ordered[0]]} 个百分点。"
        )
    for c in sorted((set(screen["watch"]) | set(screen["new_series"])) - set(screen["held"])):
        name = raw.get("nav", {}).get(c, {}).get("name", "")
        change = moves[c] + "%" if c in moves else "缺共同端点"
        lines.append(f"观察 {name} {c} {change} " + analysis_gap(screen, c))
    for review in result["review_agenda"]:
        if review["status"] != "未到期":
            check = review["reassessment"] or {}
            lines.append(
                f"{review['week'][0]} 申请周 {review['status']}。"
                + check.get("finding", "原论点待核。")
                + check.get("next", review["reconsider_if"])
            )
    lines.append(
        "公开申购状态, 个人渠道另核。"
        + "、".join(f"{c} {v or '待核'}" for c, v in facts["status"].items())
    )
    for code, state in facts["status"].items():
        if state == "限大额":
            cap = facts["terms"].get(code, {}).get("日累计申购限额")
            lines.append(f"{code} 公开单日上限 {cap or '待核'}。")
    for key, stamp in raw.get("retained", {}).items():
        if key.startswith("fees/"):
            lines.append(f"{key[5:]} 沿用 {stamp} 的公开申购条件。")
    if facts["conflicts"]:
        lines.append("公告与渠道冲突, 暂缓 " + "、".join(facts["conflicts"]))
    analysis = screen["analysis"]
    if sleeves := analysis.get("sleeves"):
        lines.append(
            f"{analysis['dates'][0]} 至 {analysis['dates'][-1]} 仅比较主动追加部分, "
            "分红再投, 现金零息, 未扣个人交易费用。"
        )
        for code, row in sleeves.items():
            tests = row["tests"]
            detail = ""
            if code not in ("cash", "002340"):
                detail = (
                    f", 滚动一年领先原基金 {tests['rolling_12m_wins']}/{tests['windows']}, "
                    f"删去单月可逆转结论的月份数 {len(tests['sensitive_months'])}"
                )
            label = "留存现金" if code == "cash" else code
            if Decimal(row["drawdown_pct"]) < 0:
                detail += ", 修复月份 " + (row["recovered_on"] or "区间内未修复")
            lines.append(
                f"{label} 收益 {row['change_pct']}%, 月末最大回撤 {row['drawdown_pct']}%" + detail
            )
    else:
        lines.append("缺共同历史区间, 不能比较主动新增、候选与现金。")
    end = date.fromisoformat(result["end"])
    if end.weekday() >= 5:
        monday = end + timedelta(days=7 - end.weekday())
        lines.append(
            f"周末提交须核对平台申请时间与下一开放日, {monday} 仅为下周一。"
            "以北京时间实际申请周占用一次, 预约未成单另核待扣。"
            "跨周确认不重复扣款, 未用预算不结转。"
        )
    lines.append(
        f"WARNING {screen['state']}, 公开目录 {raw['listing']['listed'] or '待核'} 份额, "
        f"红利低波 {len(raw['listing']['groups'])} 系列。"
        f"取数失败 {len(raw['errors'])} 项, 其中同日沿用 {len(raw.get('retained', {}))} 项。"
    )
    if change := result.get("batch_week"):
        lines.append(
            f"原订单 {change['from']} 至 {change['through']} 损益变化 {change['change_cny']} 元。"
        )
    if batch:
        lines.append(
            f"原批次含费成本 {batch['gross_cost']} 元, 市值 {batch['market_value']} 元, "
            f"累计损益 {batch['pnl']} 元。"
        )
    return {
        "impact": exposure,
        "snapshot_at": diagnosis["snapshot_at"],
        "batch": result["common"],
        "batch_week": result.get("batch_week"),
        "execution": diagnosis["states"],
        "alternatives": alternatives(result, facts),
        "due": [r for r in result["review_agenda"] if r["status"] != "未到期"],
        "sleeves": analysis.get("sleeves", {}),
        "display_text": "\n".join(lines),
    }


def analysis_gap(screen: Json, code: str) -> str:
    gap = screen["analysis"]["gaps"].get(code)
    sector = screen["facts"]["holdings"]["exposures"].get(code)
    if gap:
        return str(gap)
    if not sector:
        return "同季行业穿透待核"
    return f"金融业 {sector['financial_pct']}%, 制造业 {sector['manufacturing_pct']}%"


def integrate(result: Json, screen: Json) -> None:
    weekly = weekly_brief(result, screen)
    result["weekly"] = weekly
    result["screen"] = screen
    research = screen["research"]
    observation = research["observation"]
    observation["weekly"] = weekly
    observation["sales_sources"] = {
        c: v["source"] for c, v in screen["raw"].get("fees", {}).items()
    }
    observation["index_sources"] = {
        c: v["sources"] for c, v in screen["raw"].get("index", {}).items()
    }
    research["observation_id"] = version_key(observation)
    result["display_text"] = weekly["display_text"] + "\n" + result["display_text"]
