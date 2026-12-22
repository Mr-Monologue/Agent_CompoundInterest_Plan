"""Point-in-time market comparison and directory verification for the shadow brief."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal as D
from itertools import pairwise
from statistics import pstdev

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


def candidates(raw: Json, radar: Json, cut: datetime, context: Json) -> Json:
    directory = raw.get("directory", {})
    excluded: Json = {}
    groups: Json = {}
    result: Json = {"admitted": groups, "excluded": excluded}
    if not directory or clock(directory["known_at"]) > cut:
        result["blocked"] = "无时点匹配目录"
        return result
    seen: set[str] = set()
    watch = set(context.get("watch", []))
    for f in sorted(raw["funds"], key=lambda x: (x["code"] in watch, x["code"])):
        c = f["code"]
        try:
            if clock(f["known_at"]) > cut or date.fromisoformat(f["period"]) > cut.date():
                raise ValueError("映射或披露尚不可知")
            if c in seen or f.get("active") is not True or not f["source"]:
                raise ValueError("份额、存续或来源不明")
            seen.add(c)
            proxy = f["proxy"]
            info = raw["directions"][proxy]
            if (
                not f["target"]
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
            if f.get("terms") and (
                not f["terms"].get("known_at") or clock(f["terms"]["known_at"]) > cut
            ):
                f = {**f, "terms": None}
            peers = context.get("baskets", {})
            shared_held = {k: money(overlap(weights, _weights(v))) for k, v in peers.items()}
            outside = c not in context.get("held", []) and c not in context.get("watch", [])
            if c in context.get("held", []) or proxy in context.get("held", []):
                raise ValueError("存量仅预警")
            if any(x["family"] == f["family"] for x in groups.get(proxy, [])):
                raise ValueError("同系列保留首个合格份额")
            groups.setdefault(proxy, []).append(
                {
                    **f,
                    "outside": outside if context else None,
                    "concentration": money(sum(weights.values(), D(0))),
                    "retained_names": stable,
                    "proxy_overlap": money(shared),
                    "held_overlap": shared_held,
                    "personal_eligible": None,
                }
            )
        except (ValueError, KeyError, ArithmeticError) as e:
            excluded[c] = str(e)
    return result
