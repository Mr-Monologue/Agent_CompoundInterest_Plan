"""Historical exit experiments. No Core, portfolio, order or strategy access."""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise

from investor_core.personal_brief import Json, money
from investor_core.personal_scan import adjusted
from investor_core.research_brief import PublicResearch
from investor_core.research_update_sources import parse

CODE = "001532"
NAV = f"https://fund.eastmoney.com/pingzhongdata/{CODE}.js"
DIV = f"https://fundf10.eastmoney.com/fhsp_{CODE}.html"
LABELS = {
    "hold": "持续持有",
    "fixed": "固定止盈",
    "dynamic": "动态止盈",
    "protect": "盈利保护",
    "combined": "两者先触发",
    "staged": "分批减仓",
    "trend": "趋势退出",
    "reference": "指定日期退出",
}


def _urls(code: str) -> tuple[tuple[str, str], tuple[str, str]]:
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError("基金代码无效")
    return ("nav", NAV.replace(CODE, code)), ("div", DIV.replace(CODE, code))


def collect(client: PublicResearch, code: str = CODE) -> Json:
    packet: Json = {"code": code}
    for key, url in _urls(code):
        text, source = client.download(url)
        packet[key] = {
            "source": source,
            "text": text,
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
    return packet


def public_series(packet: Json, code: str) -> tuple[list[Json], list[Json]]:
    if packet["code"] != code:
        raise ValueError(f"需要 {code} 同份额净值")
    for key, url in _urls(code):
        entry = packet[key]
        if (
            entry["source"]["url"] != url
            or hashlib.sha256(entry["text"].encode()).hexdigest() != entry["text_sha256"]
        ):
            raise ValueError("来源或快照摘要不一致")
    rows = parse(packet["nav"]["text"].encode(), "channel_nav", code)
    events = parse(packet["div"]["text"].encode(), "channel_div", code)
    if "暂无拆分信息" not in packet["div"]["text"]:
        raise ValueError("拆分记录未核实, 无法按原份额回放")
    return rows, events


def history(packet: Json, start: date, end: date) -> dict[date, Decimal]:
    if start >= end:
        raise ValueError("需要递增的起止日期")
    rows, events = public_series(packet, CODE)
    prices = adjusted(
        {
            "observations": [
                {"date": r["day"], "nav": r["value"]}
                for r in rows
                if str(start) <= r["day"] <= str(end)
            ]
        },
        {"events": [e for e in events if str(start) < e["ex_date"] <= str(end)]},
    )
    path = {date.fromisoformat(d): v for d, v in prices.items()}
    if start not in path or end not in path:
        raise ValueError("起止日均须有准确净值, 不沿用相邻报价")
    if any((b - a).days > 11 for a, b in pairwise(path)):
        raise ValueError("净值间隔超过 11 天, 无法核实期间触发情况")
    return path


def _review(path: dict[date, Decimal], sold: date, cash: Decimal) -> list[Json]:
    rows = []
    for days in (30, 90, 180):
        target = sold + timedelta(days=days)
        endpoint = next((d for d in path if d >= target), None)
        if endpoint is None or (endpoint - target).days > 10:
            rows.append({"days": days, "status": "PENDING" if endpoint is None else "UNKNOWN"})
            continue
        values = [v for d, v in path.items() if sold <= d <= endpoint]
        rows.append(
            {
                "days": days,
                "status": "OBSERVED",
                "date": str(endpoint),
                "vs_hold_cny": money(cash - path[endpoint]),
                "avoided_loss_cny": money(max(Decimal(0), cash - min(values))),
                "missed_gain_cny": money(max(Decimal(0), max(values) - cash)),
            }
        )
    return rows


def trend_broken(series: list[Decimal]) -> bool:
    """Two successive closes below their respective trailing 20-point means."""
    return len(series) >= 21 and all(
        series[i - 1] * 20 < sum(series[i - 20 : i]) for i in (len(series) - 1, len(series))
    )


def path_metrics(path: dict[date, Decimal], basis: Decimal | None = None) -> Json:
    start = basis if basis is not None else path[min(path)]
    high_day = max(path, key=lambda d: path[d])
    high = max(start, path[high_day])
    current = path[max(path)]
    return {
        "peak_date": str(high_day) if path[high_day] >= start else None,
        "peak_return_pct": money((high / start - 1) * 100),
        "return_pct": money((current / start - 1) * 100),
        "giveback_pct": money((high - current) * 100 / (high - start)) if high > start else None,
        "drawdown_pct": money((1 - current / high) * 100),
    }


def trailing_allowance(peak: Decimal, capital: Decimal, arm: Decimal, trail: Decimal) -> Decimal:
    return trail * max(peak / 2, capital * (1 + arm))


def _scenario(
    mode: str,
    path: dict[date, Decimal],
    capital: Decimal,
    arm: Decimal,
    trail: Decimal,
    retain: Decimal,
    fee: Decimal,
    reference: date | None,
) -> Json:
    remaining = Decimal(1)
    cash = fees = Decimal(0)
    orders: list[Json] = []
    executions: list[tuple[date, Decimal, Decimal]] = []
    pending = Decimal(0)
    peak = capital
    high_water = capital
    profit_peak = capital
    series: list[Decimal] = []
    peak_day = next(iter(path))
    signal: Json | None = None
    sold = None
    wealth = capital
    drawdown = Decimal(0)
    floor = Decimal(0)
    for day, value in path.items():
        series.append(value)
        if day == reference:
            pending = remaining
        if pending and day.weekday() < 5:
            # Only apply the fraction decided before this NAV became available.
            gross = value * pending
            net = gross * (1 - fee)
            fees += gross * fee
            cash += net
            remaining -= pending
            executions.append((day, pending, net))
            orders.append(
                {
                    "signal": signal,
                    "fraction": str(pending),
                    "nav_day": str(day),
                    "net_cny": money(net),
                    "fee_cny": money(gross * fee),
                }
            )
            pending = Decimal(0)
        wealth = cash + value * remaining
        high_water = max(high_water, wealth)
        drawdown = max(drawdown, 1 - wealth / high_water)
        if not remaining:
            sold = day
            break
        profit_peak = max(profit_peak, wealth)
        if value > peak:
            peak, peak_day = value, day
        if pending or mode in {"hold", "reference"}:
            continue
        if mode != "trend" and peak < capital * (1 + arm):
            continue
        # Tighten the peak-relative band as the gain grows, down to half its width.
        allowance = trailing_allowance(peak, capital, arm, trail)
        levels = {
            "dynamic": peak - allowance,
            "protect": capital + (peak - capital) * retain,
        }
        if mode == "trend":
            if not trend_broken(series):
                continue
            reasons = ["trend"]
            floor = sum(series[-20:], Decimal(0)) / 20
        elif mode == "staged":
            # First breach sells half, deeper breach sells the balance.
            # A gap through both levels produces just one full exit.
            floor = levels["dynamic"] - (allowance if orders else 0)
            reasons = ["staged"] if value <= floor else []
        elif mode == "fixed":
            floor = capital * (1 + arm)
            reasons = ["fixed"]
        else:
            rules = levels if mode == "combined" else {mode: levels[mode]}
            floor = max(rules.values())
            reasons = [k for k, level in rules.items() if value <= level]
        if reasons:
            pending = remaining
            if mode == "staged" and not orders and value > peak - 2 * allowance:
                pending = Decimal("0.5")
            signal = {
                "known_at": None,
                "earliest_accepted_on": None,
                "actual_pricing": None,
                "date": str(day),
                "reasons": reasons,
                "value_cny": money(value),
                "peak_date": str(peak_day),
                "peak_cny": money(peak),
                "floor_cny": money(floor),
            }
    # No subsequent observation is inspected for review until all decisions are final.
    rebound = Decimal(0)
    for order, (execution_day, fraction, proceeds) in zip(orders, executions, strict=True):
        order["review"] = _review(
            {d: v * fraction for d, v in path.items()}, execution_day, proceeds
        )
        window = order["review"][1]
        if window["status"] == "OBSERVED":
            endpoint = date.fromisoformat(window["date"])
            best = max(v for d, v in path.items() if execution_day <= d <= endpoint)
            opportunity = fraction * (best - path[execution_day])
            order["missed_rebound_90d_cny"] = money(opportunity)
            rebound += opportunity
    reviews = [order["review"][1] for order in orders]
    evaluated = [r for r in reviews if r["status"] == "OBSERVED"]
    return {
        "orders": orders,
        "remaining_fraction": str(remaining),
        "evaluated_exits_90d": len(evaluated),
        "pending_exits_90d": sum(r["status"] == "PENDING" for r in reviews),
        "missing_exits_90d": sum(r["status"] == "UNKNOWN" for r in reviews),
        "wrong_exits_90d": sum(Decimal(r["vs_hold_cny"]) < 0 for r in evaluated)
        if evaluated
        else None,
        "unrated_exits_90d": len(reviews) - len(evaluated),
        "missed_rebound_90d_cny": money(rebound) if evaluated else None,
        "mode": mode,
        "signal": signal,
        "exit_fee_cny": money(fees) if orders else None,
        "profit_cny": money(wealth - capital),
        "peak_profit_retained_pct": (
            money(100 * (wealth - capital) / (profit_peak - capital))
            if profit_peak > capital
            else None
        ),
        "exit_date": str(sold) if sold else None,
        "status": "EXITED"
        if sold
        else "PENDING"
        if pending
        else "PARTIAL"
        if orders
        else "ARMED"
        if floor
        else "HOLD",
        "floor_cny": money(floor) if floor else None,
        "end_cny": money(wealth),
        "return_pct": money((wealth / capital - 1) * 100),
        "max_drawdown_pct": money(drawdown * 100),
        "vs_hold_cny": money(wealth - path[max(path)]),
        "review": orders[-1]["review"] if orders else [],
    }


def replay(
    prices: dict[date, Decimal],
    *,
    capital: Decimal = Decimal("10000"),
    arm: Decimal = Decimal("0.20"),
    trail: Decimal = Decimal("0.10"),
    retain: Decimal = Decimal("0.60"),
    fee: Decimal = Decimal(0),
    reference: date | None = None,
) -> Json:
    if len(prices) < 2 or any(not p.is_finite() or p <= 0 for p in prices.values()):
        raise ValueError("需要至少两条有效净值")
    if not all(v.is_finite() for v in (capital, arm, trail, retain, fee)) or not (
        capital > 0 and arm > 0 and 0 < trail < 1 and 0 < retain < 1 and 0 <= fee < 1
    ):
        raise ValueError("无效本金、阈值或费率")
    start, end = min(prices), max(prices)
    if reference and (reference not in prices or reference <= start or reference.weekday() >= 5):
        raise ValueError("指定退出日需有持有期内工作日净值")
    path = {d: capital * prices[d] / prices[start] for d in sorted(prices)}
    scenarios = [
        _scenario(
            mode, path, capital, arm, trail, retain, fee, reference if mode == "reference" else None
        )
        for mode in LABELS
        if mode != "reference" or reference
    ]
    return {
        "code": CODE,
        "quality": "WARNING",
        "simulation_only": True,
        "start": str(start),
        "end": str(end),
        "points": len(path),
        "capital": str(capital),
        "arm": str(arm),
        "trail": str(trail),
        "retain": str(retain),
        "fee": str(fee),
        "scenarios": scenarios,
        "product": {**path_metrics(path), "max_drawdown_pct": scenarios[0]["max_drawdown_pct"]},
        "execution_basis": "NEXT_WEEKDAY_OBSERVATION_ASSUMED",
        "personal_effect": "UNVERIFIED",
    }


def review_summary(row: Json) -> str:
    wrong = row["wrong_exits_90d"]
    errors = "错误退出未判定" if wrong is None else f"错误退出 {wrong} 次"
    return (
        f"90 日复盘 已评价 {row['evaluated_exits_90d']} 次, "
        f"未到期 {row['pending_exits_90d']} 次, 缺数 {row['missing_exits_90d']} 次, "
        f"{errors}, 错过反弹 (不含费) {row['missed_rebound_90d_cny'] or '不适用'}"
    )


def render(report: Json) -> str:
    lines = [
        f"001532 历史退出模拟 {report['start']} 至 {report['end']} 共 {report['points']} 个净值",
        "WARNING 单一渠道, 分红再投, 假设一次投入, 触发后下一工作日有报价时模拟退出。",
        "不核实赎回资格或实际成交, 退出后现金零收益。仅供研究。",
        f"本金 {report['capital']} 元, 启动收益率 {report['arm']}, 初始回撤率 {report['trail']}, "
        f"盈利保留比例 {report['retain']}, 退出费率 {report['fee']}。",
    ]
    product = report["product"]
    lines.append(
        f"产品峰值收益 {product['peak_return_pct']}%, 当前盈利回吐 "
        + (f"{product['giveback_pct']}%" if product["giveback_pct"] else "不适用")
    )
    lines.append("事后检出。披露时间、最早受理日和真实计价未验证。个人效果未验证。")
    for row in report["scenarios"]:
        signal = row["signal"]
        detail = ""
        if signal:
            reasons = "、".join(LABELS[k] for k in signal["reasons"])
            detail = (
                f"峰值 {signal['peak_cny']} 元, {signal['date']} 触发{reasons}"
                f" (阈值 {signal['floor_cny']} 元), "
            )
        elif row["floor_cny"]:
            detail = f"已启动, 当前阈值 {row['floor_cny']} 元, "
        outcome = row["exit_date"] or {"PENDING": "等待后续净值", "PARTIAL": "部分持有"}.get(
            row["status"], "持有至期末"
        )
        lines.append(
            f"{LABELS[row['mode']]} | {detail}{outcome}, 期末 {row['end_cny']} 元, "
            f"较持有 {row['vs_hold_cny']} 元, 最大回撤 {row['max_drawdown_pct']}%"
        )
        for order in row["orders"]:
            if order["signal"]:
                lines.append(f"  净值触发日 {order['signal']['date']}")
            lines.append(
                f"  {order['nav_day']} 模拟退出原份额的 {order['fraction']}, "
                f"净收 {order['net_cny']} 元"
            )
        lines.append("  " + review_summary(row))
        if row["peak_profit_retained_pct"] is not None:
            lines.append(
                f"  净收益 {row['profit_cny']} 元, 相对峰值盈利保留 "
                f"{row['peak_profit_retained_pct']}% (已扣退出费 {row['exit_fee_cny'] or '0'} 元)"
            )
        for order in row["orders"]:
            lines.append(f"  {order['nav_day']} 退出部分复盘")
            for review in order["review"]:
                summary = {"PENDING": "窗口未满", "UNKNOWN": "缺少端点"}.get(review["status"])
                if not summary:
                    summary = (
                        f"{review['date']} 较持有 {review['vs_hold_cny']} 元, "
                        f"区间最多避损 {review['avoided_loss_cny']} 元, "
                        f"最多错过 {review['missed_gain_cny']} 元"
                    )
                lines.append(f"  {review['days']} 天 | {summary}")
    return "\n".join(lines)
