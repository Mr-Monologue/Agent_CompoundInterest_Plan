"""Point-in-time market comparison and directory verification for the shadow brief."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from itertools import pairwise
from statistics import pstdev

from investor_core.personal_advice import sales_blocks
from investor_core.personal_brief import Json, money
from investor_core.personal_discovery import LOCAL, _finding
from investor_core.personal_scan import adjusted
from investor_core.satellite_sources import REFERENCE

RULES: Json = {
    "version": "S02.1",
    "reference": REFERENCE,
    "windows": [5, 20],
    "signal_life": 5,
    "horizon": 60,
    "stop": "0.15",
    "arm": "0.20",
    "trail": "0.10",
    "allocation": "0.20",
    "risk": "0.03",
    "principal": "10000",
    "entry": ["breakout", "recovery", "cash"],
    "invalidate": "two closes under MA20",
    "exit": ["dynamic", "staged"],
}


def clock(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.utcoffset() is None:
        raise ValueError("时间必须含时区")
    return value.astimezone(LOCAL)


def visible(raw: Json, cut: datetime) -> tuple[dict[str, Json], Json]:
    paths: dict[str, Json] = {}
    gaps: Json = {}
    for code, series in raw["paths"].items():
        if series["code"] != code or series["calendar"] != "CN" or series["currency"] != "CNY":
            gaps[code] = "跨市场、币种或份额不符"
            continue
        conflicts = [d for d in series.get("conflicts", []) if d <= cut.date().isoformat()]
        if conflicts:
            gaps[code] = "来源冲突"
            if code == REFERENCE:
                continue
        points: Json = {}
        for row in series["rows"]:
            day = row["day"]
            if conflicts and day >= min(conflicts):
                continue
            if date.fromisoformat(day) > cut.date() or clock(row["known_at"]) > cut:
                continue
            v = D(str(row["price"]))
            if (
                not v.is_finite()
                or v <= 0
                or day in points
                or not row.get("source")
                or date.fromisoformat(day) > clock(row["known_at"]).date()
            ):
                gaps[code] = "价格或时点无法核实"
                points = {}
                break
            points[day] = row
        if points and series.get("basis") == "UNIT_NAV":
            # Require a per-observation dividend record, including explicit zeros.
            missing = [d for d, row in points.items() if row.get("distribution") is None]
            if missing:
                gaps[code] = "分红证据缺失"
                points = {d: row for d, row in points.items() if d < min(missing)}
            dividends = [
                {"ex_date": d, "cash_per_unit": str(row["distribution"])}
                for d, row in points.items()
                if D(str(row["distribution"])) != 0
            ]
            reinvested = adjusted(
                {
                    "observations": [
                        {"date": d, "nav": str(row["price"])} for d, row in points.items()
                    ]
                },
                {"events": dividends},
            )
            points = {
                d: {**row, "unit_nav": row["price"], "price": str(reinvested[d])}
                for d, row in points.items()
            }
        if points:
            paths[code] = dict(sorted(points.items()))
        else:
            gaps.setdefault(code, "截止时无报价")
    return paths, gaps


def prices(points: Json, days: list[str]) -> dict[str, D]:
    return {d: D(str(points[d]["price"])) for d in days}


def signals(values: list[D], ref: list[D]) -> list[str]:
    if (
        len(values) < 21
        or values[-1] <= values[-21]
        or values[-1] * ref[-6] <= ref[-1] * values[-6]
    ):
        return []
    out = []
    if values[-1] > max(values[-21:-1]):
        out.append("breakout")
    if (
        values[-2] * 5 < sum(values[-6:-1])
        and values[-1] * 5 > sum(values[-5:])
        and values[-1] > values[-2]
    ):
        out.append("recovery")
    return out


def sense(raw: Json, cut: datetime) -> Json:
    paths, gaps = visible(raw, cut)
    sessions = list(paths.get(REFERENCE, {}))
    result: Json = {"paths": paths, "gaps": gaps, "sessions": sessions, "all": [], "leaders": []}
    if any(
        (date.fromisoformat(b) - date.fromisoformat(a)).days > 11
        for a, b in pairwise(sessions[-21:])
    ):
        result["blocked"] = "基准日历缺口"
        return result
    if len(sessions) < 21 or (cut.date() - date.fromisoformat(sessions[-1])).days > 4:
        result["blocked"] = "基准过期或不足 21 个交易日"
        return result
    days = sessions[-21:]
    base = prices(paths[REFERENCE], days)
    rows: list[Json] = []
    for code, desc in raw["directions"].items():
        points = paths.get(code, {})
        if not all(d in points for d in days):
            gaps.setdefault(code, "共同交易日不足")
            continue
        series = prices(points, days)
        values = list(series.values())
        short = _finding(dict(list(series.items())[-6:]), dict(list(base.items())[-6:]))
        long = _finding(series, base)
        amount = [points[d].get("amount") for d in days[-10:]]
        turnover = None
        if all(x is not None and D(str(x)) >= 0 for x in amount):
            amounts = [D(str(x)) for x in amount]
            if sum(amounts[:5]):
                turnover = money(100 * (sum(amounts[5:], D(0)) / sum(amounts[:5], D(0)) - 1))
        gap = D(short["change_gap_pp"])
        rows.append(
            {
                "code": code,
                "name": desc["name"],
                "category": desc["category"],
                "strength": "走强" if gap > 0 else "转弱" if gap < 0 else "持平",
                "return5": short["candidate"]["change_pct"],
                "return20": long["candidate"]["change_pct"],
                "edge5": str(gap),
                "edge20": long["change_gap_pp"],
                "turnover_pct": turnover,
                "volatility_pct": money(pstdev([100 * (b / a - 1) for a, b in pairwise(values)])),
                "drawdown_pct": long["candidate"]["drawdown_pct"],
                "counter": long["clue"],
                "signals": signals(values, list(base.values())),
                "through": days[-1],
                "sources": sorted({points[d]["source"] for d in days}),
            }
        )
    ranked = sorted(
        (r for r in rows if r["code"] != REFERENCE), key=lambda r: (-D(r["edge5"]), r["code"])
    )
    # Keep both tails in view, with one slot for a signal outside the extremes.
    leaders = ranked[:1]
    if len(ranked) > 2:
        leaders.append(next((r for r in ranked[1:-1] if r["signals"]), ranked[1]))
    if len(ranked) > 1:
        leaders.append(ranked[-1])
    result.update(
        all=rows,
        amount_coverage=sum(r["turnover_pct"] is not None for r in rows),
        leaders=leaders,
        window=[days[0], days[-6], days[-1]],
        breadth=sum(D(r["return5"]) > 0 for r in rows),
        coverage=[len(rows), len(raw["directions"])],
    )
    return result


def _weights(data: Json) -> dict[str, D]:
    basket = {k: D(str(v)) for k, v in data.items()}
    if (
        not basket
        or any(not v.is_finite() or v <= 0 for v in basket.values())
        or sum(basket.values()) > 100
    ):
        raise ValueError("持仓权重缺失或无效")
    return basket


def overlap(left: dict[str, D], right: dict[str, D]) -> D:
    return sum((min(v, right.get(k, D(0))) for k, v in left.items()), D(0))


def at_cut(item: Json, cut: datetime) -> bool:
    for field in ("asof", "known_at"):
        stamp = item.get(field)
        if not stamp:
            continue
        if len(stamp) == 10:
            if date.fromisoformat(stamp) > cut.date():
                return False
        elif clock(stamp) > cut:
            return False
    return True


def portfolio_at(portfolio: Json, cut: datetime) -> Json:
    if not at_cut(portfolio, cut) or any(not at_cut(h, cut) for h in portfolio.get("holdings", [])):
        return {}
    if portfolio.get("baskets_at") and not at_cut({"known_at": portfolio["baskets_at"]}, cut):
        return {**portfolio, "baskets": {}}
    return portfolio


def price_only(raw: Json, code: str) -> bool:
    return "ETF_PRICE_ONLY" in (raw.get("basis"), raw["paths"].get(code, {}).get("basis"))


def gate(f: Json, day: str, amount: D | None = None, *, redeem: bool = False) -> str | None:
    if amount is None:
        amount = D(RULES["principal"]) * D(RULES["allocation"])
    if f.get("price_only"):
        return "仅价格行情, 分红及总回报无法核实"
    if f.get("public_only"):
        return "公开源未核实个人资格, 仅条件研究"
    t = f.get("terms")
    required: tuple[str, ...] = (
        "known_at",
        "cutoff",
        "apply_delay",
        "confirm",
        "settle",
        "sell_fee",
        "sell",
        "eligible",
        "pricing",
        "dividends",
    )
    if not redeem:
        required += ("buy_fee", "minimum", "limit", "buy")
    if not t or any(t.get(k) is None for k in required):
        return "个人资格、限额、费用或交易周期未知, 仅条件研究"
    if clock(t["known_at"]).date() > date.fromisoformat(day):
        return "渠道资料在当时不可知"
    if t.get("until", "9999-12-31") < day or t["eligible"] is not True:
        return "渠道资格受阻或已过期"
    if (not redeem and t["buy"] is not True) or t["sell"] is not True:
        return "申赎受限"
    if not all(type(t[k]) is int and t[k] >= 0 for k in ("apply_delay", "confirm", "settle")):
        return "交易周期未知"
    if not all(
        D(0) <= D(str(t[k])) < 1 for k in (("sell_fee",) if redeem else ("buy_fee", "sell_fee"))
    ):
        return "费用未知"
    if not redeem and not 0 <= D(str(t["minimum"])) <= amount <= D(str(t["limit"])):
        return "低于最低额或超过渠道限额"
    if f["venue"] == "ETF":
        if (
            t["pricing"] != "EXCHANGE_CLOSE"
            or t.get("premium") is None
            or D(str(t["premium"])) > D(".01")
        ):
            return "场内价格或溢价不满足假设"
    elif f["venue"] == "OTC":
        if t["pricing"] != "NAV":
            return "场外计价未知"
        blocked = sales_blocks(
            {"status": {f["code"]: t.get("public_status")}}, {f["code"]: str(amount)}
        )
        if not redeem and blocked:
            return blocked[0]
    else:
        return "工具类型未知"
    if t["dividends"] != "TOTAL_RETURN":
        return "缺少分红复权证据"
    if not redeem and lag(t) + t["confirm"] > RULES["signal_life"]:
        return "工具赶不上"
    return None


def lag(t: Json) -> int:
    # Decisions use closing information. Requests start at 10:00 the next session.
    return 1 + int(t["apply_delay"]) + int(time.fromisoformat(t["cutoff"]) <= time(10))


def earliest_pricing(day: date, terms: Json) -> date:
    """Lower bound using only the decision date and the known channel delay.

    Do not inspect future market rows. A holiday can only delay actual pricing,
    which the replay checks separately against the observed session.
    """
    remaining = lag(terms)
    while remaining:
        day += timedelta(days=1)
        if day.weekday() < 5:
            remaining -= 1
    return day


def candidates(
    raw: Json, radar: Json, cut: datetime, context: Json, *, approved_feed: bool = False
) -> Json:
    directory = raw.get("directory", {})
    excluded: Json = {}
    groups: Json = {}
    tools: Json = {}
    result: Json = {"admitted": groups, "excluded": excluded, "tools": tools}
    if not directory or not directory.get("known_at") or not at_cut(directory, cut):
        result["blocked"] = "无时点匹配目录"
        return result
    seen: set[str] = set()
    watch = set(context.get("watch", []))
    for f in sorted(raw["funds"], key=lambda x: (x["code"] in watch, x["code"])):
        c = f["code"]
        try:
            if (
                not f.get("known_at")
                or not at_cut(f, cut)
                or date.fromisoformat(f["period"]) > cut.date()
            ):
                raise ValueError("映射或披露尚不可知")
            if c in seen or f.get("active") is not True or not f["source"]:
                raise ValueError("份额、存续或来源不明")
            seen.add(c)
            proxy = f["proxy"]
            info = raw["directions"][proxy]
            if (
                not at_cut(info, cut)
                or not f["target"]
                or f["target"] != info["target"]
                or f["period"] != directory["period"]
            ):
                raise ValueError("跟踪标的或报告期不匹配")
            if (cut.date() - date.fromisoformat(f["period"])).days > 190:
                raise ValueError("持仓陈旧")
            weights = _weights(f["basket"])
            prior = _weights(f["previous"])
            shared = overlap(weights, _weights(info["basket"]))
            stable = len(weights.keys() & prior.keys())
            if shared <= 0 or stable * 2 < len(weights) or max(weights.values()) > 30:
                raise ValueError("暴露不足、集中或风格漂移待复核")
            if not all(
                d in radar["paths"].get(c, {}) and clock(radar["paths"][c][d]["known_at"]) <= cut
                for d in radar["sessions"][-21:]
            ):
                raise ValueError("工具缺少同步报价")
            if f.get("venue") == "ETF" and raw["paths"][c].get("basis") == "UNIT_NAV":
                raise ValueError("场内工具缺少交易价格")
            if f.get("terms") and (not f["terms"].get("known_at") or not at_cut(f["terms"], cut)):
                f = {**f, "terms": None}
            peers = context.get("baskets", {})
            shared_held = {k: money(overlap(weights, _weights(v))) for k, v in peers.items()}
            outside = c not in context.get("held", []) and c not in context.get("watch", [])
            if c in context.get("held", []) or proxy in context.get("held", []):
                raise ValueError("存量仅预警")
            family = f.get("family")
            if not family or family == f["target"]:
                family = c
            offer: Json = {
                **f,
                "family": family,
                "price_only": price_only(raw, c),
                "public_only": raw["mode"] == "PUBLIC" and not approved_feed,
                "outside": outside if context else None,
                "concentration": money(sum(weights.values(), D(0))),
                "retained_names": stable,
                "proxy_overlap": money(shared),
                "held_overlap": shared_held,
                "personal_eligible": None,
            }
            block = gate(offer, str(cut.date()))
            earliest = str(earliest_pricing(cut.date(), offer["terms"])) if not block else None
            if earliest and earliest > offer["terms"].get("until", "9999-12-31"):
                block = "受理时渠道条件已过期"
            tools[c] = {
                "family": family,
                "proxy": proxy,
                "admitted": True,
                "earliest_pricing": earliest,
                "blocked": block,
                "selected": False,
            }
            groups.setdefault(proxy, []).append(offer)
        except (ValueError, KeyError, ArithmeticError) as e:
            excluded[c] = str(e)
            tools.setdefault(c, {"admitted": False, "blocked": str(e), "selected": False})
    for proxy, offers in groups.items():
        families = set()
        selected = []
        for offer in sorted(offers, key=lambda x: bool(tools[x["code"]]["blocked"])):
            code = offer["code"]
            if offer["family"] in families:
                excluded[code] = "同系列已选优先可行份额"
                continue
            families.add(offer["family"])
            tools[code]["selected"] = True
            selected.append(offer)
        groups[proxy] = selected
    return result
