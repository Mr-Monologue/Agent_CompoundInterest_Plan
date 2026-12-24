"""One isolated satellite allocation per experiment. Never sends an order."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal as D
from statistics import median

from investor_core.exit_replay import trailing_allowance, trend_broken
from investor_core.personal_advice import version_key
from investor_core.personal_brief import Json, money
from investor_core.personal_discovery import LOCAL
from investor_core.personal_execution import _difference
from investor_core.personal_scenarios import _growth
from investor_core.satellite_radar import (
    RULES,
    at_cut,
    candidates,
    clock,
    gate,
    lag,
    portfolio_at,
    price_only,
    signals,
)
from investor_core.satellite_sources import REFERENCE

CAPITAL = D(RULES["principal"])
STAKE = CAPITAL * D(RULES["allocation"])
HORIZON = int(RULES["horizon"])


def redemption_block(terms: Json, units: D, requested: D) -> str | None:
    """A full redemption has no residual position, but still has a minimum order."""
    if not 0 < requested <= units:
        return "赎回份额无效"
    if requested < D(str(terms.get("min_redeem_units", "0"))):
        return "不足最低赎回份额"
    if requested < units and units - requested < D(str(terms.get("min_remaining_units", "0"))):
        return "低于最低剩余份额"
    return None


def compare(days: list[str], old: Json, new: Json, fund: Json, original: Json) -> Json:
    """Value independent alternatives at one endpoint. Never borrow unsettled cash."""
    existing = CAPITAL - STAKE
    start, end = days[0], days[-1]
    outcomes: dict[str, D] = {}
    reasons: dict[str, str] = {}
    dates: Json = {"redeem_on": None, "cash_on": None, "gap_sessions": None}

    def price(path: Json, index: int) -> D:
        if days[index] not in path:
            raise ValueError("缺少报价 " + days[index])
        return D(path[days[index]]["price"])

    def held(amount: D) -> D:
        return amount * _growth([price(old, -1) / price(old, 0)])

    def redeem(amount: D) -> tuple[D, int]:
        block = gate(original, start, amount, redeem=True)
        if block:
            raise ValueError(block)
        t = original["terms"]
        sale = lag(t)
        if sale >= len(days):
            raise ValueError("尚未赎回计价")
        if days[sale] > t.get("until", "9999-12-31"):
            raise ValueError("原品赎回条件过期")
        available = sale + t["confirm"] + t["settle"]
        if available >= len(days):
            raise ValueError("赎回资金尚未到账")
        units = amount / price(old, 0)
        block = redemption_block(t, existing / price(old, 0), units)
        if block:
            raise ValueError(block)
        proceeds = units * price(old, sale) * (1 - D(t["sell_fee"]))
        dates.update(redeem_on=days[sale], cash_on=days[available])
        return proceeds, available

    def purchase(amount: D, available: int) -> D:
        block = gate(fund, start, amount)
        if block:
            raise ValueError(block)
        t = fund["terms"]
        buy = available + lag(t)
        if available:
            dates["gap_sessions"] = buy - days.index(dates["redeem_on"])
        if buy + t["confirm"] > RULES["signal_life"]:
            raise ValueError("工具赶不上")
        if buy + t["confirm"] >= len(days):
            raise ValueError("尚未确认")
        if days[buy] > t.get("until", "9999-12-31"):
            raise ValueError("新工具受理条件过期")
        return amount * (1 - D(t["buy_fee"])) * _growth([price(new, -1) / price(new, buy)])

    def scenario(name: str) -> D:
        if name == "hold":
            return held(existing) + STAKE
        if name == "new_only":
            return held(existing) + purchase(STAKE, 0)
        if name == "exit_cash":
            return STAKE + redeem(existing)[0]
        net, available = redeem(STAKE)
        return held(existing - STAKE) + STAKE + purchase(net, available)

    for name in ("hold", "new_only", "exit_cash", "replace_part"):
        try:
            outcomes[name] = scenario(name)
        except ValueError as exc:
            reasons[name] = str(exc)
    values = {k: money(v) for k, v in outcomes.items()}
    return {
        "status": "条件模拟",
        "start": start,
        "end": end,
        "principal": str(CAPITAL),
        **dates,
        "replacement_gap": reasons.get("replace_part"),
        "best": max(outcomes, key=lambda k: outcomes[k]) if outcomes else None,
        "reasons": reasons,
        "end_cny": values,
        "vs_hold": {k: _difference(v, values.get("hold")) for k, v in values.items()},
    }


def channel_at(changes: Json, day: str, default: Json, *, application: bool = False) -> Json:
    """Date keys lock the first close. ISO timestamps record later receipts.

    A timestamp sorts after its own YYYY-MM-DD key, so it only participates
    on subsequent days. Disclosure time orders eligible versions as before.
    """
    cutoff = datetime.combine(date.fromisoformat(day), time(10) if application else time.max, LOCAL)
    latest = default
    unknown = False
    for observed in sorted(changes):
        if observed > day:
            break
        terms = changes[observed]
        if not terms or not terms.get("known_at"):
            unknown = True
            continue
        stamp = clock(terms["known_at"])
        if stamp <= cutoff and (not latest.get("known_at") or stamp >= clock(latest["known_at"])):
            latest = terms
            unknown = False
    return {} if unknown else latest


def remaining_units(point: Json, purchased: D, unsold: D, exits: list[Json]) -> D:
    """Value an open lot on the supplied receipt or mark's own dividend history."""
    scale = D(point["share_scale"])
    if not unsold or not exits or "reinvest" not in point:
        return unsold * scale
    # Apply corrections before a partial sale to the entire purchase. Subtract
    # exactly the shares sold, including only their *subsequent* distributions.
    balance = purchased * scale
    for sale in exits:
        removed = D(sale["units"])
        for day, ratio in sorted(point["reinvest"].items()):
            if day > sale["pricing"]:
                removed *= D(ratio)
        balance -= removed
    if balance < 0:
        raise ValueError("分红订正与已赎回份额冲突")
    return balance


def experiment(
    days: list[str],
    path: Json,
    f: Json,
    style: str,
    *,
    decisions: set[str] | None = None,
    views: Json | None = None,
    marks: Json | None = None,
    channels: Json | None = None,
    lot_nav: bool = False,
) -> Json:
    """days[0] is the signal. Decisions can only see released observations."""
    t = f["terms"]
    buy = lag(t)
    confirmed = buy + t["confirm"]
    fees = D(0)
    cash = CAPITAL - STAKE
    purchased = units = D(0)
    paid = D(0)
    pending: tuple[int, D, str] | None = None
    sale_terms = t
    refused = None
    receivable: dict[int, D] = {}
    series: list[D] = []
    history: list[Json] = []
    exits: list[Json] = []
    rejected: list[Json] = []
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
        # Finalised receivables are independent of the instrument's later prices.
        # An open position or a new fill still needs its own verified price.
        if decisions is not None and day not in path and (i == buy or units):
            last = min(last, i - 1)
            break
        cash += receivable.pop(i, D(0))
        action = ""
        if i == 0:
            action = "申请预留"
        if i == buy:
            paid = STAKE * D(t["buy_fee"])
            fees += paid
            purchased = units = (STAKE - paid) / D(path[day]["price"])
            action = "买入计价"
        if i == confirmed:
            action = "确认持有"
        price = D(path[day]["price"]) if day in path else D(0)
        current = channel_at(channels, day, t) if channels is not None else t
        if pending and channels is not None and days[i - 1] == signal_day:
            # Only the terms known by submission can set its lag and charges.
            submitted = channel_at(channels, day, sale_terms, application=True)
            # A suspended redemption can reopen before submission. Other
            # missing qualifications at the signal remain disqualifying.
            if (
                sale_terms.get("sell") is False
                and submitted.get("sell") is True
                and sale_terms.get("known_at")
                and clock(submitted["known_at"]) > clock(sale_terms["known_at"])
            ):
                refused = gate(
                    {**f, "terms": {**sale_terms, "sell": True}}, signal_day, redeem=True
                )
            sale_terms = submitted
            refused = refused or gate({**f, "terms": sale_terms}, day, redeem=True)
            if not refused:
                pending = (i - 1 + lag(sale_terms), pending[1], pending[2])
        if pending and i == pending[0]:
            _, qty, reason = pending
            # Model quantities use the entry scale. Channel limits and receipts
            # use real fund units after reinvestment known on the pricing date.
            scale = D(path[day]["share_scale"]) if lot_nav else D(1)
            held = remaining_units(path[day], purchased, units, exits) if lot_nav else units
            requested = held if qty == units else qty * scale
            rejection = refused
            if channels is not None:
                rejection = (
                    rejection
                    or gate({**f, "terms": sale_terms}, day, redeem=True)
                    or gate({**f, "terms": current}, day, redeem=True)
                    or redemption_block(current, held, requested)
                )
            elif day > t.get("until", "9999-12-31"):
                rejection = "渠道过期"
            rejection = rejection or redemption_block(sale_terms, held, requested)
            if rejection:
                rejected.append(
                    {
                        "signal": signal_day,
                        "day": day,
                        "units": str(requested),
                        "reason": rejection,
                        "trigger": reason,
                    }
                )
                action = f"退出受阻, {rejection}"
            else:
                entry_qty = requested / scale if lot_nav else qty
                gross = (
                    requested * D(str(path[day]["unit_nav"]))
                    if lot_nav and "unit_nav" in path[day]
                    else qty * price
                )
                fee = gross * D(sale_terms["sell_fee"])
                fees += fee
                units -= qty
                net = gross - fee
                release = i + sale_terms["confirm"] + sale_terms["settle"]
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
                        **({"entry_units": str(entry_qty)} if scale != 1 else {}),
                        "available": days[release] if release < len(days) else None,
                        "units": str(requested),
                        "fee": money(fee),
                    }
                )
            if channels is not None:
                receipt = rejected[-1] if rejection else exits[-1]
                receipt.update(
                    application=days[days.index(signal_day) + 1],
                    terms=sale_terms,
                    confirmation=days[i + sale_terms["confirm"]]
                    if not rejection and i + sale_terms["confirm"] < len(days)
                    else None,
                )
            pending = None
        reserved = STAKE if i < buy else D(0)
        point = marks.get(day) if marks else None
        mark = D(point["price"]) if point and units else price
        shares, market = units, units * mark
        if lot_nav and units:
            valuation = point or path[day]
            shares = remaining_units(valuation, purchased, units, exits)
            market = shares * D(str(valuation.get("unit_nav", mark)))
        wealth = cash + reserved + sum(receivable.values(), D(0)) + market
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
        # A rejected partial order cannot turn into a sale. Only a separate
        # full-exit trigger on a later day may request the remaining position.
        may_request = not rejected or (
            rejected[-1]["trigger"] == "分批兑现"
            and rejected[-1]["day"] < day
            and rejected[-1]["reason"] != "渠道过期"
        )
        restriction = (
            gate({**f, "terms": current}, day, redeem=True) if channels is not None else None
        )
        delay = lag(current) if not restriction else 1
        if (
            units
            and pending is None
            and i >= confirmed
            and may_request
            and (decisions is None or day in decisions or i + delay >= cutoff)
        ):
            # A decision cannot use late pricing. A previously submitted order still settles.
            visible = []
            if views is not None and day in views:
                view = views[day]
                window = days[buy : i + 1]
                if all(d in view for d in window):
                    visible = [D(view[d]) for d in window]
                    # The first element is the actual entry, not a later mark.
                    visible[0] = series[0]
            else:
                for offset, observed in enumerate(series):
                    if clock(path[days[buy + offset]]["known_at"]).date() > date.fromisoformat(day):
                        break
                    visible.append(observed)
            reason = ""
            qty = units
            if i + delay >= cutoff:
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
                    elif not exits and not rejected:
                        reason = "分批兑现"
                        qty = units / 2
            if reason:
                signal_day = day
                sale_terms = current
                refused = restriction
                pending = (i + delay, qty, reason)
                action = (action + " " + reason + "申请").strip()
        history.append(
            {
                "day": day,
                "action": action or ("持有" if units else "等待到账" if receivable else "空仓"),
                "cash": money(cash),
                "reserved": money(reserved),
                "receivable": money(sum(receivable.values(), D(0))),
                "units": str(shares),
                "equity": money(wealth),
                "trade": money(value),
            }
        )
        if decisions is not None:
            history[-1].update(market=money(market), fees=money(fees))
            if i == 1:
                history[-1]["action"] = "申请 / " + history[-1]["action"]
        if i >= cutoff and not units and not receivable:
            break
    for order in exits:
        at = days.index(order["pricing"])
        after = days[at : at + 21]
        if decisions is not None:
            first_missing = next((n for n, d in enumerate(after) if d not in path), len(after))
            after = after[:first_missing]
        qty = D(order["entry_units"] if "entry_units" in order else order["units"])
        net = D(order["net"])
        order["wrong_20"] = (
            D(money(D(path[after[-1]]["price"]) * qty)) > net if len(after) == 21 else None
        )
        high_value = max(D(path[d]["price"]) for d in after) * qty
        rebound = money(high_value - D(path[after[0]]["price"]) * qty)
        delta = money(net - D(path[after[-1]]["price"]) * qty)
        complete = len(after) == 21
        order.update(
            review_version="S02-R1",
            legacy_version="S02.1",
            legacy_missed_cny=money(max(D(0), high_value - net)),
            missed_cny=rebound if complete else None,
            net_vs_hold_cny=delta if complete else None,
            review_on=after[-1] if complete else None,
            progress={
                "sessions": len(after) - 1,
                "through": after[-1],
                "price_rebound_cny": rebound,
                "net_vs_hold_cny": delta,
            },
        )
    blocked = bool(rejected)
    gap = days[len(history)] if len(history) < len(days) and last < cutoff else None
    complete = last == cutoff and not blocked
    final = D(history[last]["trade"])
    return {
        "style": style,
        "ledger": history,
        "exits": exits,
        "fees": money(fees),
        "application": days[1] if len(days) > 1 else None,
        "pricing": days[buy] if len(history) > buy else None,
        "confirmation": days[confirmed] if len(history) > confirmed else None,
        "principal": money(STAKE),
        "account_principal": money(CAPITAL),
        "account_end": history[last]["equity"],
        "horizon_end": days[last],
        "realized_double": final >= 2 * STAKE if complete else None,
        "horizon_complete": complete,
        **({"gap_on": gap} if gap else {}),
        "exit_blocked": blocked,
        "blocked_orders": rejected,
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
        "status": "分批受阻后另行退出"
        if blocked and not units
        else "退出受阻"
        if blocked
        else "已退出"
        if exits and not units
        else "待执行"
        if pending
        else "持有"
        if units
        else "待计价",
    }


def evaluate(raw: Json, radar: Json, portfolio: Json, cut: datetime) -> Json:
    """Rebuild admission at each signal, not with survivors from the final date."""
    days = radar["sessions"]
    paths = radar["paths"]
    trials: list[Json] = []
    if not days or radar.get("blocked"):
        return {"trials": [], "status": "缺少可比日历"}
    for i in range(20, len(days)):
        d = days[i]
        window = days[i - 20 : i + 1]
        decision = min(cut, datetime.combine(date.fromisoformat(d), time.max, LOCAL))
        day_radar = {"paths": paths, "sessions": window}
        context = portfolio_at(portfolio, decision)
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
                block = pool["tools"][code]["blocked"]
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
                original = raw.get("original")
                if (
                    original
                    and at_cut(original, decision)
                    and (not portfolio or original["code"] in context.get("held", []))
                    and raw["mode"] != "PUBLIC"
                ):
                    old_code = original["code"]
                    old_terms = original.get("terms")
                    if old_terms and not at_cut(old_terms, decision):
                        old_terms = None
                    old = {**original, "terms": old_terms, "price_only": price_only(raw, old_code)}
                    t = fund.get("terms")
                    delay = (
                        lag(t) if t and t.get("apply_delay") is not None and t.get("cutoff") else 1
                    )
                    trial["tools"] = compare(
                        days[i : i + delay + HORIZON + 1],
                        paths.get(old_code, {}),
                        paths[code],
                        fund,
                        old,
                    )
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
    return {
        "trials": trials,
        "stats": summary(trials),
        "status": "独立信号对照, 重叠窗口不可累加" if trials else "无可验证历史信号",
    }


def summary(trials: list[Json]) -> Json:
    stats: Json = {}
    for mode in ("breakout", "recovery"):
        # Revisions of one signal count once per mode. Different days remain independent.
        matches = list(
            {
                (t["signal"]["day"], t["signal"]["code"], t["signal"]["fund"]["proxy"]): t
                for t in trials
                if mode in t["signal"]["modes"]
            }.values()
        )
        for style in RULES["exit"]:
            runs = [
                {**r, "gap": bool(r.get("gap_on", t.get("gap_on")))}
                for t in matches
                for r in t["runs"]
                if r["style"] == style
            ]
            closed = [r for r in runs if r["horizon_complete"]]
            returns = [D(r["return_pct"]) for r in closed]
            times = [r["days_to_double"] for r in closed if r["days_to_double"] is not None]
            doubles = sum(r["realized_double"] for r in closed)
            stats[mode + "_" + style] = {
                "n": len(closed),
                "unavailable": sum(bool(t["blocked"]) for t in matches)
                + sum(r["exit_blocked"] for r in runs),
                "pending": sum(
                    not r["horizon_complete"] and not r["exit_blocked"] and not r["gap"]
                    for r in runs
                ),
                "missing": sum(
                    not r["horizon_complete"] and not r["exit_blocked"] and r["gap"] for r in runs
                ),
                "double_pct": money(D(100) * doubles / len(closed)) if closed else None,
                "touched_double": len(times),
                "median_days_to_touch": median(times) if times else None,
                "days_to_double": times,
                "median_pct": money(median(returns)) if returns else None,
                "worst_pct": money(min(returns)) if returns else None,
            }
    return stats
