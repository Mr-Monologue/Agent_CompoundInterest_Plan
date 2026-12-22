"""One isolated satellite allocation per experiment. Never sends an order."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal as D
from statistics import median

from investor_core.exit_replay import trailing_allowance, trend_broken
from investor_core.personal_advice import sales_blocks, version_key
from investor_core.personal_brief import Json, money
from investor_core.personal_discovery import LOCAL
from investor_core.personal_execution import _difference
from investor_core.personal_scenarios import _growth
from investor_core.satellite_radar import RULES, candidates, clock, signals
from investor_core.satellite_sources import REFERENCE

CAPITAL = D(RULES["principal"])
STAKE = CAPITAL * D(RULES["allocation"])
HORIZON = int(RULES["horizon"])


def gate(f: Json, day: str, amount: D = STAKE) -> str | None:
    t = f.get("terms")
    required = (
        "known_at",
        "cutoff",
        "apply_delay",
        "confirm",
        "settle",
        "buy_fee",
        "sell_fee",
        "minimum",
        "limit",
        "buy",
        "sell",
        "eligible",
        "pricing",
        "dividends",
    )
    if not t or any(t.get(k) is None for k in required):
        return "个人资格、限额、费用或交易周期未知, 仅条件研究"
    if clock(t["known_at"]).date() > date.fromisoformat(day):
        return "渠道资料在当时不可知"
    if t.get("until", "9999-12-31") < day or t["eligible"] is not True:
        return "渠道资格受阻或已过期"
    if t["buy"] is not True or t["sell"] is not True:
        return "申赎受限"
    if not all(type(t[k]) is int and t[k] >= 0 for k in ("apply_delay", "confirm", "settle")):
        return "交易周期未知"
    if not all(D(0) <= D(str(t[k])) < 1 for k in ("buy_fee", "sell_fee")):
        return "费用未知"
    if not 0 <= D(str(t["minimum"])) <= amount <= D(str(t["limit"])):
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
        if blocked:
            return blocked[0]
    else:
        return "工具类型未知"
    if t["dividends"] != "TOTAL_RETURN":
        return "缺少分红复权证据"
    if lag(t) + t["confirm"] > RULES["signal_life"]:
        return "工具赶不上"
    return None


def lag(t: Json) -> int:
    # Decisions use closing information. Requests start at 10:00 the next session.
    return 1 + int(t["apply_delay"]) + int(time.fromisoformat(t["cutoff"]) <= time(10))


def compare(days: list[str], old: Json, new: Json, t: Json, original: Json) -> Json:
    """Same wealth: 80% original plus 20% unallocated. No implicit margin."""
    existing = CAPITAL - STAKE

    def growth(path: Json, start: int) -> D:
        return _growth([D(path[days[-1]]["price"]) / D(path[days[start]]["price"])])

    if not all(d in old and d in new for d in days):
        return {"status": "共同端点或交易路径缺失"}
    first = lag(t)
    sale = lag(original)
    available = sale + original["confirm"] + original["settle"]
    reinvest = available + first
    if first + t["confirm"] >= len(days) or available >= len(days):
        return {"status": "工具赶不上"}
    if days[sale] > original.get("until", "9999-12-31") or days[first] > t.get(
        "until", "9999-12-31"
    ):
        return {"status": "渠道条件已过期"}
    cost = D(t["buy_fee"])
    sale_net = (
        STAKE
        * D(old[days[sale]]["price"])
        / D(old[days[0]]["price"])
        * (1 - D(original["sell_fee"]))
    )
    original_factor = growth(old, 0)
    retained = (existing - STAKE) * original_factor
    outcomes = {
        "hold": existing * original_factor + STAKE,
        "new_only": existing * original_factor + STAKE * (1 - cost) * growth(new, first),
        "exit_cash": STAKE + existing * sale_net / STAKE,
    }
    gap = None
    if (
        reinvest + t["confirm"] < len(days)
        and reinvest + t["confirm"] <= RULES["signal_life"]
        and days[reinvest] <= t.get("until", "9999-12-31")
        and D(t["minimum"]) <= sale_net <= D(t["limit"])
    ):
        outcomes["replace_part"] = retained + STAKE + sale_net * (1 - cost) * growth(new, reinvest)
    else:
        gap = "工具赶不上或再投入超限"
    return {
        "status": "条件模拟",
        "start": days[0],
        "end": days[-1],
        "principal": str(CAPITAL),
        "redeem_on": days[sale],
        "cash_on": days[available],
        "gap_sessions": reinvest - sale,
        "replacement_gap": gap,
        "best": max(outcomes, key=lambda k: outcomes[k]),
        "end_cny": {k: money(x) for k, x in outcomes.items()},
        "vs_hold": {k: _difference(money(x), money(outcomes["hold"])) for k, x in outcomes.items()},
    }


def experiment(days: list[str], path: Json, f: Json, style: str) -> Json:
    """days[0] is the signal. Decisions can only see released observations."""
    t = f["terms"]
    buy = lag(t)
    confirmed = buy + t["confirm"]
    fees = D(0)
    cash = CAPITAL - STAKE
    units = D(0)
    paid = D(0)
    pending: tuple[int, D, str] | None = None
    receivable: dict[int, D] = {}
    series: list[D] = []
    history: list[Json] = []
    exits: list[Json] = []
    high = CAPITAL
    dd = D(0)
    peak = STAKE
    low = STAKE
    doubled = None
    signal_day = days[0]
    wealth = CAPITAL
    cutoff = buy + HORIZON
    last = min(len(days) - 1, cutoff)
    for i, day in enumerate(days):
        cash += receivable.pop(i, D(0))
        action = ""
        if i == 0:
            action = "申请预留"
        if i == buy:
            paid = STAKE * D(t["buy_fee"])
            fees += paid
            units = (STAKE - paid) / D(path[day]["price"])
            action = "买入计价"
        if i == confirmed:
            action = "确认持有"
        price = D(path[day]["price"])
        if pending and i == pending[0] and day > t.get("until", "9999-12-31"):
            action = "渠道过期, 退出未执行"
        elif pending and i == pending[0]:
            _, qty, reason = pending
            gross = qty * price
            fee = gross * D(t["sell_fee"])
            fees += fee
            units -= qty
            net = gross - fee
            release = i + t["confirm"] + t["settle"]
            if release == i:
                cash += net
            else:
                receivable[release] = receivable.get(release, D(0)) + net
            action = "减仓" if units else "退出"
            exits.append(
                {
                    "signal": signal_day,
                    "pricing": day,
                    "reason": reason,
                    "net": money(net),
                    "available": days[release] if release < len(days) else None,
                    "units": str(qty),
                    "fee": money(fee),
                }
            )
            pending = None
        reserved = STAKE if i < buy else D(0)
        wealth = cash + reserved + sum(receivable.values(), D(0)) + units * price
        value = wealth - (CAPITAL - STAKE)
        if i <= last:
            high = max(high, wealth)
            dd = max(dd, 1 - wealth / high)
            low = min(low, value)
            peak = max(peak, value)
            if doubled is None and value >= STAKE * 2:
                doubled = i - buy
        if i >= buy:
            series.append(price)
        if units and pending is None and i >= confirmed:
            # A decision cannot use late pricing. A previously submitted order still settles.
            visible = []
            for offset, observed in enumerate(series):
                if clock(path[days[buy + offset]]["known_at"]).date() > date.fromisoformat(day):
                    break
                visible.append(observed)
            reason = ""
            qty = units
            if i + lag(t) >= cutoff:
                reason = "期限"
            elif visible:
                entry = visible[0]
                top = max(visible)
                band = trailing_allowance(top, entry, D(RULES["arm"]), D(RULES["trail"]))
                if visible[-1] <= entry * (1 - D(RULES["stop"])):
                    reason = "初始止损"
                elif trend_broken(visible):
                    reason = "趋势失效"
                elif top >= entry * (1 + D(RULES["arm"])) and visible[-1] <= top - band:
                    if style == "dynamic" or visible[-1] <= top - 2 * band:
                        reason = "移动止盈"
                    elif not exits:
                        reason = "分批兑现"
                        qty = units / 2
            if reason:
                signal_day = day
                pending = (i + lag(t), qty, reason)
                action = (action + " " + reason + "申请").strip()
        history.append(
            {
                "day": day,
                "action": action or ("持有" if units else "等待到账" if receivable else "空仓"),
                "cash": money(cash),
                "reserved": money(reserved),
                "receivable": money(sum(receivable.values(), D(0))),
                "units": str(units),
                "equity": money(wealth),
                "trade": money(value),
            }
        )
        if i >= cutoff and not units and not receivable:
            break
    for order in exits:
        at = days.index(order["pricing"])
        after = days[at : at + 21]
        qty = D(order["units"])
        net = D(order["net"])
        order["wrong_20"] = (
            D(money(D(path[after[-1]]["price"]) * qty)) > net if len(after) == 21 else None
        )
        order["missed_cny"] = money(max(D(0), max(D(path[d]["price"]) for d in after) * qty - net))
        order["review_on"] = after[-1] if len(after) == 21 else None
    expired = any("渠道过期" in entry["action"] for entry in history)
    final = D(history[last]["trade"])
    return {
        "style": style,
        "ledger": history,
        "exits": exits,
        "fees": money(fees),
        "application": days[1] if len(days) > 1 else None,
        "pricing": days[buy] if len(days) > buy else None,
        "confirmation": days[confirmed] if len(days) > confirmed else None,
        "principal": money(STAKE),
        "account_principal": money(CAPITAL),
        "account_end": history[last]["equity"],
        "horizon_end": days[last],
        "realized_double": final >= 2 * STAKE if len(days) > cutoff and not expired else None,
        "horizon_complete": len(days) > cutoff and not expired,
        "exit_blocked": expired,
        "days_to_double": doubled,
        "max_risk_cny": money(CAPITAL * D(RULES["risk"])),
        "uninvested_cny": money(CAPITAL - STAKE),
        "profit_retained_pct": money(100 * (final - STAKE) / (peak - STAKE))
        if peak > STAKE
        else None,
        "net_cny": money(final - STAKE),
        "return_pct": money(100 * (final / STAKE - 1)),
        "account_return_pct": money(100 * (final - STAKE) / CAPITAL),
        "mae_pct": money(100 * (low / STAKE - 1)),
        "mfe_pct": money(100 * (peak / STAKE - 1)),
        "drawdown_pct": money(100 * dd),
        "giveback_pct": money(100 * (peak - final) / (peak - STAKE)) if peak > STAKE else None,
        "wrong_exits": sum(e["wrong_20"] is True for e in exits)
        if any(e["wrong_20"] is not None for e in exits)
        else None,
        "status": "退出受阻"
        if expired
        else "已退出"
        if exits and not units
        else "待执行"
        if pending
        else "持有"
        if units
        else "待计价",
    }


def evaluate(raw: Json, radar: Json, portfolio: Json) -> Json:
    """Rebuild admission at each signal, not with survivors from the final date."""
    days = radar["sessions"]
    paths = radar["paths"]
    trials: list[Json] = []
    if not days or radar.get("blocked"):
        return {"trials": [], "status": "缺少可比日历"}
    for i in range(20, len(days)):
        d = days[i]
        window = days[i - 20 : i + 1]
        decision = datetime.combine(date.fromisoformat(d), time.max, LOCAL)
        if not raw.get("directory") or clock(raw["directory"]["known_at"]) > decision:
            continue
        day_radar = {"paths": paths, "sessions": window}
        context = portfolio if portfolio.get("asof", "")[:10] <= d else {}
        pool = candidates(raw, day_radar, decision, context)
        for proxy, funds in pool["admitted"].items():
            if not all(x in paths.get(proxy, {}) for x in window):
                continue
            series = [paths[k][x] for k in (proxy, REFERENCE) for x in window]
            if any(clock(r["known_at"]) > decision for r in series):
                continue
            modes = signals(
                [D(paths[proxy][x]["price"]) for x in window],
                [D(paths[REFERENCE][x]["price"]) for x in window],
            )
            if not modes:
                continue
            for fund in funds:
                code = fund["code"]
                block = gate(fund, d)
                evidence = {
                    "code": code,
                    "day": d,
                    "rules": RULES,
                    "basis": series,
                    "tool_quotes": [paths[code][x] for x in window],
                    "fund": fund,
                    "directory_at": raw["directory"]["known_at"],
                    "alternatives": ["breakout", "recovery", "cash"],
                    "modes": modes,
                }
                trial: Json = {
                    "signal": evidence,
                    "id": version_key(evidence),
                    "blocked": block,
                    "cash_control": money(CAPITAL),
                    "runs": [],
                }
                trials.append(trial)
                if block:
                    if len(days) > i + HORIZON and days[i + HORIZON] in paths[code]:
                        change = (
                            D(paths[code][days[i + HORIZON]]["price"]) / D(paths[code][d]["price"])
                            - 1
                        )
                        trial["foregone_gross_cny"] = money(STAKE * change)
                    continue
                remaining = []
                for session in days[i:]:
                    if session not in paths[code]:
                        trial["gap_on"] = session
                        break
                    remaining.append(session)
                if len(remaining) > lag(fund["terms"]) and remaining[lag(fund["terms"])] > fund[
                    "terms"
                ].get("until", "9999-12-31"):
                    trial["blocked"] = "受理时渠道条件已过期"
                    continue
                for style in RULES["exit"]:
                    trial["runs"].append(experiment(remaining, paths[code], fund, style))
                original = raw.get("original")
                if (
                    original
                    and original["code"] in paths
                    and (not portfolio.get("asof") or original["code"] in context.get("held", []))
                ):
                    refusal = gate(original, d, CAPITAL - STAKE)
                    trial["tools"] = (
                        {"status": refusal}
                        if refusal
                        else compare(
                            remaining[: lag(fund["terms"]) + HORIZON + 1],
                            paths[original["code"]],
                            paths[code],
                            fund["terms"],
                            original["terms"],
                        )
                    )
    return {
        "trials": trials,
        "stats": summary(trials),
        "status": "独立信号对照, 重叠窗口不可累加" if trials else "无可验证历史信号",
    }


def summary(trials: list[Json]) -> Json:
    stats: Json = {}
    for mode in ("breakout", "recovery"):
        matches = [t for t in trials if mode in t["signal"]["modes"]]
        for style in RULES["exit"]:
            runs = [r for t in matches for r in t["runs"] if r["style"] == style]
            closed = [r for r in runs if r["horizon_complete"]]
            returns = [D(r["return_pct"]) for r in closed]
            times = [r["days_to_double"] for r in closed if r["days_to_double"] is not None]
            doubles = sum(r["realized_double"] for r in closed)
            stats[mode + "_" + style] = {
                "n": len(closed),
                "unavailable": sum(bool(t["blocked"]) for t in matches)
                + sum(r["exit_blocked"] for r in runs),
                "pending": sum(not r["horizon_complete"] and not r["exit_blocked"] for r in runs),
                "double_pct": money(D(100) * doubles / len(closed)) if closed else None,
                "touched_double": len(times),
                "median_days_to_touch": median(times) if times else None,
                "days_to_double": times,
                "median_pct": money(median(returns)) if returns else None,
                "worst_pct": money(min(returns)) if returns else None,
            }
    return stats
