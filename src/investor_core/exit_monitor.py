"""On-demand shadow checks of dated positions. No execution, scheduling or budget access."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import httpx

from investor_core.exit_replay import (
    LABELS,
    collect,
    history,
    path_metrics,
    public_series,
    replay,
    review_summary,
    trend_broken,
)
from investor_core.personal_brief import Json, load, money
from investor_core.research_brief import PublicResearch
from investor_core.research_update_sources import parse

QUESTIONS = (
    "我的持仓现在有没有需要卖出的",
    "哪些基金正在发生盈利回吐",
    "华安文体健康当时应该什么时候提醒我",
    "如果之前减仓,现在能相差多少钱",
    "今天有哪些值得警惕的风险",
)

# loss, first activation, trailing width, fraction retained, review horizon
PROFILES = {
    "core": (D(".10"), D(".20"), D(".12"), D(".50"), 365),
    "satellite": (D(".15"), D(".10"), D(".08"), D(".65"), 180),
}


def number(value: object, *, positive: bool = False) -> D:
    x = D(str(value))
    if not x.is_finite() or x < 0 or (positive and x == 0):
        raise ValueError("份额、净值、费用或分配金额无效")
    return x


def _rules(
    role: str, series: list[D], peak: D, days: int, benchmark: D | None, invalid: bool
) -> list[str]:
    loss, arm, trail, keep, horizon = PROFILES[role]
    latest = series[-1]
    reasons = []
    if latest <= 1 - loss:
        reasons.append("初始亏损保护")
    if peak >= 1 + arm:
        if latest <= peak - trail * max(peak / 2, 1 + arm):
            reasons.append("移动止盈")
        if peak >= 1 + 2 * arm:
            keep += D(".15")
        if latest <= 1 + (peak - 1) * keep:
            reasons.append("第二档盈利保护" if peak >= 1 + 2 * arm else "第一档盈利保护")
    if trend_broken(series):
        reasons.append("趋势破坏")
    if invalid:
        reasons.append("投资逻辑失效")
    if days >= horizon:
        reasons.append("期限复核")
        if benchmark is not None and latest + D(".05") <= benchmark:
            reasons.append("机会成本复核")
    return reasons


def _action(reasons: set[str]) -> str:
    if reasons & {"初始亏损保护", "投资逻辑失效", "第二档盈利保护", "趋势破坏"}:
        return "复核全部退出"
    if reasons & {"移动止盈", "第一档盈利保护"}:
        return "复核部分减仓"
    return "复核继续持有的理由" if reasons else "未触发"


def position(item: Json, end: date, previous: Json | None = None) -> Json:
    """Unitize at each close before external flows. Cash distributions are withdrawals."""
    code, role = item["code"], item["role"]
    if not re.fullmatch(r"[0-9]{6}", code) or role not in PROFILES or not item["source"]:
        raise ValueError("需要产品代码、来源与明确仓位类型")
    before = shares = pnl = peak_pnl = D(0)
    peak = index = D(1)
    drawdown = D(0)
    path: dict[date, D] = {}
    series: list[D] = []
    events: list[Json] = []
    missing_fee: date | None = None
    prior: set[str] = set()
    last: date | None = None
    known: date | None = None
    base: D | None = None
    benchmark: D | None = None
    invalid = False
    seen = set((previous or {}).get("seen", []))
    receipts = {r["id"]: r for r in item.get("receipts", []) if r.get("source")}
    seed = hashlib.sha256(f"{code}:{role}".encode())
    batch = seed.copy()
    # Pre-fix receipts used a digest of the whole input, including closed batches.
    legacy = seed.copy()
    aliases = dict((previous or {}).get("legacy_event_ids", {}))

    def has_receipt(key: str, since: date) -> bool:
        return any(
            since <= date.fromisoformat(receipts[k]["on"]) <= end
            for k in (key, *aliases.get(key, []))
            if k in receipts
        )

    for row in item["rows"]:
        day = date.fromisoformat(row["date"])
        if day > end:
            continue
        disclosed = date.fromisoformat(row["known_on"]) if row.get("known_on") else day
        if disclosed < day or (known and disclosed < known) or (last and day <= last):
            raise ValueError("净值日或可知日顺序无效")
        if disclosed > end:
            continue
        if last is None and previous:
            # Recompute overlapping history. Earlier batches may have left the input window.
            for event in previous.get("events", []):
                if date.fromisoformat(event["date"]) < day:
                    archived = {**event, "new": False}
                    since = date.fromisoformat(event.get("known_on") or event["date"])
                    if has_receipt(event["id"], since):
                        archived["status"] = "已提醒"
                    events.append(archived)
        if shares and last and (day - last).days > 11:
            raise ValueError("缺少连续持有路径")
        last, known = day, disclosed
        evidence = json.dumps(row, sort_keys=True).encode()
        legacy.update(evidence)
        nav = number(row["nav"], positive=True)
        buy, sell = number(row.get("buy", 0)), number(row.get("sell", 0))
        fee = number(row["fee"]) if row.get("fee") is not None else None
        split = number(row.get("split", 1), positive=True)
        dividend = number(row.get("dividend", 0))
        if not isinstance(row.get("reinvest", False), bool):
            raise ValueError("分红方式无效")
        if (buy and sell) or (fee and not (buy or sell)):
            raise ValueError("同日买卖或费用归属不明确")
        if not shares:
            if sell:
                raise ValueError("缺少期初份额")
            if not buy:
                continue
            batch = seed.copy()
            path, series, prior = {}, [], set()
            missing_fee = None
            index = peak = D(1)
            pnl = peak_pnl = drawdown = D(0)
            base = number(row["benchmark"], positive=True) if "benchmark" in row else None
            invalid = False
        else:
            income = shares * dividend
            shares *= split
            gain = shares * nav + income - before
            pnl += gain
            index *= 1 + gain / before
            if row.get("reinvest"):
                shares += income / nav
        batch.update(evidence)
        if sell > shares or (fee is not None and fee >= (shares + buy) * nav):
            raise ValueError("赎回超出份额或费用无效")
        if (buy or sell) and fee is None and missing_fee is None:
            missing_fee = day
        if fee:
            index *= 1 - fee / ((shares + buy) * nav)
            pnl -= fee
        shares += buy - sell
        before = shares * nav
        # Keep share accounting for a later close, but never evaluate an unpriced batch.
        if missing_fee:
            continue
        path[day] = index
        series.append(index)
        peak = max(peak, index)
        peak_pnl = max(peak_pnl, pnl)
        drawdown = max(drawdown, 1 - index / peak)
        benchmark = (
            number(row["benchmark"], positive=True) / base if base and "benchmark" in row else None
        )
        if "thesis_invalid" in row:
            if (
                not row.get("thesis_source")
                or not row.get("known_on")
                or not isinstance(row["thesis_invalid"], bool)
            ):
                raise ValueError("缺少论点判断的日期及依据")
            invalid = row["thesis_invalid"]
        reasons = _rules(role, series, peak, (day - next(iter(path))).days, benchmark, invalid)
        if shares and set(reasons) - prior:
            key = batch.hexdigest()
            old_keys = set(aliases.get(key, []))
            if legacy.hexdigest() != key:
                old_keys.add(legacy.hexdigest())
                aliases[key] = sorted(old_keys)
            keys = old_keys | {key}
            delivered = has_receipt(key, disclosed)
            events.append(
                {
                    "id": key,
                    "date": str(day),
                    "known_on": row.get("known_on"),
                    "reasons": reasons,
                    "status": "已提醒" if delivered else "事后可检出",
                    "new": seen.isdisjoint(keys) and not delivered,
                }
            )
            seen.add(key)
        prior = set(reasons)
    if not last:
        raise ValueError("缺少在持批次及净值")
    history_fields = {"code": code, "through": str(last), "events": events, "seen": sorted(seen)}
    if aliases:
        history_fields["legacy_event_ids"] = aliases
    if missing_fee:
        return {**history_fields, "status": "UNKNOWN", "reason": f"{missing_fee} 交易费用未知"}
    if not path:
        raise ValueError("缺少在持批次及净值")
    if not shares:
        return {**history_fields, "status": "CLOSED", "shares": "0", "current": []}
    return {
        **history_fields,
        "role": role,
        "source": item["source"],
        "market_sources": item.get("market_sources", []),
        "evidence_kind": item.get("evidence_kind", "MANUAL_UNVERIFIED"),
        "status": "STALE" if (end - last).days > 4 else "OBSERVED",
        "shares": str(shares),
        "value_cny": money(before),
        "profit_cny": money(pnl),
        "peak_profit_cny": money(peak_pnl),
        "profit_giveback_pct": money(100 * (peak_pnl - pnl) / peak_pnl) if peak_pnl else None,
        "time_weighted": {**path_metrics(path, D(1)), "max_drawdown_pct": money(drawdown * 100)},
        "current": sorted(prior),
        "review": _action(prior) if (end - last).days <= 4 else "无法判定",
        "benchmark_status": "OBSERVED" if benchmark else "UNKNOWN",
        "thesis_status": "INVALID" if invalid else "未证实失效",
    }


def with_public_nav(item: Json, end: date, packet: Json) -> Json:
    """Merge dated share flows with public NAVs, never invent a transaction date."""
    rows, events = public_series(packet, item["code"])
    flows: dict[str, Json] = {}
    for flow in item["rows"]:
        day = flow["date"]
        if date.fromisoformat(day) > end:
            continue
        if day in flows or {"nav", "split", "dividend", "reinvest"} & flow.keys():
            raise ValueError("公开路径不得覆盖净值或重复登记除息与折算")
        flows[day] = flow
    start = min(flows)
    cash = {}
    for event in events:
        day = event["ex_date"]
        if start < day <= str(end):
            if day in cash or not isinstance(item.get("reinvest"), bool):
                raise ValueError("分红日期重复或分红方式未知")
            cash[day] = event["cash_per_unit"]
    merged = []
    for price in rows:
        day = price["day"]
        if start <= day <= str(end):
            merged.append(
                {
                    **flows.pop(day, {}),
                    "date": day,
                    "nav": price["value"],
                    "dividend": cash.pop(day, 0),
                    "reinvest": item.get("reinvest", False),
                }
            )
    if flows or cash:
        raise ValueError("缺少交易日或除息日净值")
    return {**item, "rows": merged}


def monitor(packet: Path, end: date, previous: Path | None) -> list[Json]:
    config = load(packet)
    items = config.get("exit_positions", [])
    prior = load(previous) if previous else {}
    if prior.get("as_of", "") > str(end):
        raise ValueError("不能使用未来检查结果")
    old = {p["code"]: p for p in prior.get("positions", [])}
    known: set[str] = set()
    if config.get("snapshot"):
        snapshot = load(packet.parent / config["snapshot"])
        if snapshot["asof"][:10] <= str(end):
            known = {h["code"] for h in snapshot["holdings"]}
    result: list[Json] = []
    codes = set()
    for item in items:
        code = item["code"]
        if code in codes:
            raise ValueError("持仓代码重复")
        codes.add(code)
        try:
            if item.get("public_nav"):
                source = item["public_nav"]
                raw = (
                    collect(PublicResearch(), code)
                    if source == "online"
                    else load(packet.parent / source)
                )
                item = with_public_nav(item, end, raw)
                item["market_sources"] = [raw[k]["source"] for k in ("nav", "div")]
            result.append(position(item, end, old.get(code)))
        except (ValueError, TypeError, KeyError, ArithmeticError, OSError, httpx.HTTPError) as exc:
            result.append(
                {
                    "code": code,
                    "status": "UNKNOWN",
                    "reason": str(exc),
                    "seen": old.get(code, {}).get("seen", []),
                    "legacy_event_ids": old.get(code, {}).get("legacy_event_ids", {}),
                }
            )
    for code in sorted(known - codes):
        result.append(
            {
                "code": code,
                "status": "UNKNOWN",
                "reason": "缺少在持批次和连续净值",
                "seen": old.get(code, {}).get("seen", []),
                "legacy_event_ids": old.get(code, {}).get("legacy_event_ids", {}),
            }
        )
    return result


def question_index(question: str) -> int | None:
    text = question.strip().rstrip("?\uff1f").replace("\uff0c", ",")
    return QUESTIONS.index(text) if text in QUESTIONS else None


def _product_answer(report: Json, question: int) -> list[str]:
    product = report["product"]
    scenarios = {s["mode"]: s for s in report["scenarios"]}
    lines = [
        f"001532 产品情景 {report['start']} 至 {report['end']}, 假设投入 "
        f"{report['capital']} 元, 退出费率 {report['fee']}, 现金零收益。"
    ]
    if question in (0, 1, 4):
        lines.append(
            f"峰值收益 {product['peak_return_pct']}%, 当前收益 {product['return_pct']}%, "
            f"从峰值回撤 {product['drawdown_pct']}%, 盈利回吐 "
            + (f"{product['giveback_pct']}%" if product["giveback_pct"] else "不适用")
        )
    if question in (0, 4):
        lines.append(
            f"最新净值相对 {product['peak_date']} 峰值的回撤风险需复核。"
            if D(product["drawdown_pct"]) > 0
            else "当前未见峰值回撤。"
        )
        lines.append("需检查赎回限制、持有期费用和投资论点, 历史信号不代表今天仍可按原价退出。")
    modes = (
        ("dynamic", "protect"),
        (),
        ("dynamic", "protect", "trend"),
        ("staged", "dynamic"),
        ("trend", "staged"),
    )[question]
    for mode in modes:
        row = scenarios[mode]
        for order in row["orders"]:
            lines.append(
                f"{LABELS[mode]} {order['signal']['date']} 净值触发, "
                f"假设 {order['nav_day']} 计价退出原份额的 {order['fraction']}。"
            )
        if question == 3:
            lines.append(review_summary(row))
        if row["status"] == "PENDING":
            lines.append(f"{row['signal']['date']} 触发, 尚缺后续净值。")
        lines.append(
            f"{LABELS[mode]}期末 {row['end_cny']} 元, 较持有 {row['vs_hold_cny']} 元"
            + ("。" if row["orders"] else " (未模拟退出)。")
        )
    if modes:
        lines.append(
            "事后可检出。无当时提醒凭证, 披露时间、最早可受理日和实际计价均未核实。"
            "仅假设下一有净值的工作日可退出。"
        )
    return lines


def daily(
    question: int,
    end: date,
    start: date | None,
    packet: Path | None,
    quotes: Path | None,
    previous: Path | None,
) -> Json:
    positions = monitor(packet, end, previous) if packet else []
    lines = ["WARNING 影子研究, 单一公开渠道, 个人实际投资效果未验证。"]
    if not positions:
        lines.append("无法判断个人持仓。缺持仓清单、买卖确认日期和份额、分红折算、费用及提醒回执。")
    for p in positions:
        if p["status"] == "UNKNOWN":
            lines.append(f"{p['code']} 无法判定, {p['reason']}。")
        elif p["status"] == "CLOSED":
            lines.append(f"{p['code']} 已清仓。")
        else:
            giveback = p["profit_giveback_pct"]
            lines.append(
                f"{p['code']} 截至 {p['through']} {p['review']}, "
                f"历史路径末端 {', '.join(p['current']) or '未触发'}, 盈利回吐 "
                + (f"{giveback}%" if giveback else "不适用")
            )
            if p["benchmark_status"] == "UNKNOWN":
                lines.append("缺少同期基准, 无法核实机会成本。")
        events = p.get("events", [])
        delivered = sum(event["status"] == "已提醒" for event in events)
        if delivered:
            lines.append(f"有回执记录的历史提醒 {delivered} 次。")
        for event in events:
            if event["new"]:
                lines.append(f"{event['date']} {event['status']} {', '.join(event['reasons'])}")
    result: Json = {
        "as_of": str(end),
        "positions": positions,
        "personal_effect": "UNVERIFIED",
        "simulation_only": True,
    }
    try:
        raw = load(quotes) if quotes else collect(PublicResearch())
        rows = parse(raw["nav"]["text"].encode(), "channel_nav", "001532")
        through = max(date.fromisoformat(r["day"]) for r in rows if r["day"] <= str(end))
        prices = history(raw, start or date(2025, 1, 2), through)
        report = replay(prices, fee=D(".005"))
        report["sources"] = [raw[k]["source"] for k in ("nav", "div")]
        result["product_replay"] = report
        lines.extend(_product_answer(report, question))
        if through < end:
            lines.append(f"最新可用净值为 {through}, 不推断其后情况。")
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        OSError,
        httpx.HTTPError,
        AttributeError,
    ) as exc:
        result["product_gap"] = type(exc).__name__
        lines.append("001532 缺少可核验的完整产品路径, 无法判定。")
    result["display_text"] = "\n".join(lines)
    return result
