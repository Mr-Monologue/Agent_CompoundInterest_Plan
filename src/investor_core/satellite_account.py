"""Shared-capital projections of locked S02 instructions. No Core or broker access."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

from investor_core.personal_brief import Json, money
from investor_core.satellite_radar import RULES, gate, lag
from investor_core.satellite_replay import CAPITAL, HORIZON, STAKE, channel_at, experiment, summary

POLICY: Json = {
    "version": "S03.1",
    "rules": RULES,
    "opening_cash": money(CAPITAL),
    "external_flows": [],
    "cash_interest": "0",
    "sequence": ["到账", "已申请计价及确认", "退出", "收盘预留"],
    "allocation": "同工具不叠加, 同级不足则未定, 两种退出路径并列",
    "regular": "按首日已有预算日收盘预留, 下一交易日起按渠道受理",
    "basis": "人民币, 同日收盘市值含应收, 已发生费用, 不扣假想卖费",
}


def terms_on(state: Json, code: str, day: str, default: Json) -> Json:
    changes = state["channels"].get(code, {})
    return channel_at(changes, day, default)


def same_terms(first: Json, second: Json) -> bool:
    """Recapture time is not a channel restriction."""
    return {k: v for k, v in first.items() if k != "known_at"} == {
        k: v for k, v in second.items() if k != "known_at"
    }


def comparable(state: Json, code: str, day: str) -> bool:
    point = state["marks"].get(code, {}).get(day)
    return bool(
        point
        and point.get("basis", "TOTAL_RETURN") == "TOTAL_RETURN"
        and day not in state["invalid"].get(code, [])
        and not any(gap <= day for gap in state.get("calendar_gaps", []))
    )


def entitlement(point: Json, entry: str) -> D:
    """Shares per purchased unit. An ex-date purchase has no right to that dividend."""
    factor = D(1)
    for day, ratio in sorted(point["reinvest"].items()):
        if day > entry:
            factor *= D(ratio)
    return factor


def lot_price(point: Json, entry: str, opening: Json) -> D:
    if "unit_nav" not in point or "unit_nav" not in opening:
        return D(point["price"])
    if "reinvest" in point:
        return D(str(point["unit_nav"])) * entitlement(point, entry)
    # Pre-R2 locked receipts used the journal's total-return scale.
    return D(point["price"]) * D(str(opening["unit_nav"])) / D(opening["price"])


def lot_prices(points: Json, entry: str, opening: Json) -> Json:
    result = {}
    for day, point in points.items():
        if day >= entry:
            price = lot_price(point, entry, opening)
            ratio = price / D(str(point["unit_nav"])) if "unit_nav" in point else D(1)
            result[day] = {**point, "price": str(price), "share_scale": str(ratio)}
    return result


def lot_views(views: Json, path: Json, entry: str) -> Json:
    # A previous decision must use its own factor version, never today's revision.
    result = {}
    for day, view in views.items():
        if entry not in view or day not in path:
            continue
        point = path[day]
        scale = D(1)
        if "reinvest" in point:
            for ex, ratio in sorted(point["reinvest"].items()):
                if ex <= entry:
                    scale *= D(ratio)
        else:
            scale = D(view[entry]) / D(str(path[entry]["unit_nav"]))
        result[day] = {d: str(D(v) / scale) for d, v in view.items() if d >= entry}
    return result


def independent(state: Json, signal: Json) -> Json:
    """Recompute only from the original instruction, never today's admission list."""
    code = signal["code"]
    fund = signal["fund"]
    days = [d for d in state["days"] if d >= signal["day"]]
    marks = state["marks"].get(code, {})
    path = state["fills"].get(code, {})
    # A missing reference can shift any session-based event, even a receipt
    # after a fully priced sale. Advance only through the verified prefix.
    gap = next((d for d in state.get("calendar_gaps", []) if d > signal["day"]), None)
    if gap:
        days = [d for d in days if d < gap]
    end = days[HORIZON] if len(days) > HORIZON else None
    target = end or days[-1]
    control = None
    if target in marks and target > days[0] and target not in state["invalid"].get(code, []):
        start = path.get(days[0], {})
        price = lot_price(marks[target], days[0], start)
        control = money(STAKE * (price / D(str(start.get("unit_nav", signal["start_price"]))) - 1))
    trial: Json = {
        "id": signal["id"],
        "signal": signal,
        "blocked": signal["blocked"],
        "runs": [],
        "control_end": end,
        "through": target,
        "price_only_cny": control,
    }
    if trial["blocked"]:
        return trial
    t = fund["terms"]
    buy = lag(t)
    if len(days) > buy:
        execution = days[buy]
        channel = terms_on(state, code, execution, t)
        block = gate({**fund, "terms": channel}, execution)
        if execution > t.get("until", "9999-12-31"):
            block = "受理条件过期"
        if not block and not same_terms(channel, t):
            block = "渠道条件变化, 原申请待核"
        if block:
            trial.update(blocked=block, cancel_on=execution)
            return trial
    views = state.get("views", {}).get(code, {})
    entry_move = None
    if len(days) > buy and days[buy] in path:
        execution = days[buy]
        opening = path[execution]
        start = path.get(days[0], {})
        entry_move = money(
            STAKE
            * (
                lot_price(opening, days[0], start)
                / D(str(start.get("unit_nav", signal["start_price"])))
                - 1
            )
        )
        if "unit_nav" in opening:
            views = lot_views(views, path, execution)
            marks = lot_prices(marks, execution, opening)
            path = lot_prices(path, execution, opening)
    decisions = set(state["decision_days"].get(code, []))
    for style in RULES["exit"]:
        run = experiment(
            days,
            path,
            fund,
            style,
            decisions=decisions,
            lot_nav=bool(entry_move is not None and "unit_nav" in path[days[buy]]),
            marks=marks,
            views=views,
            channels=state["channels"].get(code, {}),
        )
        if gap and not run["horizon_complete"]:
            run.setdefault("gap_on", gap)
        if run.get("gap_on"):
            trial["gap_on"] = run["gap_on"]
        # An execution price is immutable. Mark-to-market and the post-sale
        # comparison can receive separately versioned corrections.
        for order in run["exits"]:
            start = days.index(order["pricing"])
            window = days[start : start + 21]
            if len(window) == 21 and all(comparable(state, code, d) for d in window):
                # Holding instead of selling starts with the exact shares sold.
                # A revision before this exit cannot change that quantity.
                qty = D(order["units"])
                net = D(order["net"])
                sale = state["fills"][code][window[0]]
                proceeds = D(str(sale.get("unit_nav", sale["price"])))
                held = [lot_price(state["marks"][code][d], window[0], sale) for d in window]
                high = max(held)
                delta = money(net - qty * held[-1])
                order.update(
                    review_on=window[-1],
                    net_vs_hold_cny=delta,
                    wrong_20=D(delta) < 0,
                    missed_cny=money(qty * max(D(0), high - proceeds)),
                )
                order["progress"].update(
                    net_vs_hold_cny=delta, price_rebound_cny=order["missed_cny"]
                )
            elif len(window) == 21:
                order.update(wrong_20=None, review_on=None, net_vs_hold_cny=None, missed_cny=None)
            order["fixed_review_day"] = window[-1] if len(window) == 21 else None
            order["review_status"] = (
                "已评价" if order["review_on"] else "缺数" if len(window) == 21 else "未到期"
            )
        run["wrong_exits"] = (
            sum(o["wrong_20"] is True for o in run["exits"])
            if any(o["review_on"] for o in run["exits"])
            else None
        )
        execution = run["pricing"]
        run["execution"] = {
            "fees": run["fees"],
            "entry_move": entry_move if execution else None,
            "exit_slippage": money(
                sum(
                    (
                        D(o.get("entry_units", o["units"]))
                        * (D(path[o["pricing"]]["price"]) - D(path[o["signal"]]["price"]))
                        for o in run["exits"]
                    ),
                    D(0),
                )
            ),
        }
        if run.get("gap_on"):
            for field in (
                "account_end",
                "net_cny",
                "return_pct",
                "account_return_pct",
                "giveback_pct",
                "profit_retained_pct",
                "days_to_double",
                "mae_pct",
                "mfe_pct",
                "drawdown_pct",
            ):
                run[field] = None
        trial["runs"].append(run)
    return trial


def row(
    day: str, cash: D = CAPITAL, reserved: D = D(0), due: D = D(0), market: D = D(0), fees: D = D(0)
) -> Json:
    if min(cash, reserved, due, market, fees) < 0:
        raise ValueError("模拟可用资金或持仓为负")
    return {
        "day": day,
        "cash": money(cash),
        "reserved": money(reserved),
        "receivable": money(due),
        "market": money(market),
        "fees": money(fees),
        "equity": money(cash + reserved + due + market),
        "actions": [],
        "positions": {},
    }


def curve(state: Json, trials: list[Json], style: str) -> list[Json]:
    """Only funded lots enter this curve. Strip the isolated control cash once per lot."""
    rows = {d: row(d) for d in state["days"]}
    for trial in trials:
        signal = trial["signal"]
        if signal["allocation"].get(style) != "预留":
            continue
        code = signal["code"]
        run = next((r for r in trial["runs"] if r["style"] == style), None)
        events = {v["day"]: v for v in run["ledger"]} if run else {}
        last = None
        for day, r in rows.items():
            if day < signal["day"]:
                continue
            if not run:
                if day < trial["cancel_on"]:
                    r["cash"] = money(D(r["cash"]) - STAKE)
                    r["reserved"] = money(D(r["reserved"]) + STAKE)
                    r["actions"].append([code, "申请预留", signal["id"]])
                elif day == trial["cancel_on"]:
                    r["actions"].append([code, trial["blocked"], signal["id"]])
                continue
            event = events.get(day)
            if event:
                last = event
            if not last:
                raise ValueError("缺少首日预留")
            if not event and (D(last["units"]) or D(last["reserved"]) or D(last["receivable"])):
                r["missing"] = True
            units = D(last["units"])
            market = D(last["market"])
            # S02 rounds the sum only once. Reconcile component rounding against
            # that total before revaluation, never against spendable cash.
            due = D(last["receivable"])
            residual = D(last["equity"]) - (D(last["cash"]) + D(last["reserved"]) + due + market)
            if abs(residual) > D("0.01"):
                raise ValueError("单笔权益不守恒")
            if due:
                due += residual
            if units:
                mark = state["marks"][code].get(day)
                if not mark or not comparable(state, code, day):
                    r["missing"] = True
                # The ledger already values this lot on its own purchase scale.
            r["cash"] = money(D(r["cash"]) + D(last["cash"]) - CAPITAL)
            if not D(last["receivable"]):
                market += residual
            r["rounding_cny"] = money(D(r.get("rounding_cny", "0")) + residual)
            r["receivable"] = money(D(r["receivable"]) + due)
            for field in ("reserved", "fees"):
                r[field] = money(D(r[field]) + D(last[field]))
            r["market"] = money(D(r["market"]) + market)
            if units or D(last["reserved"]) or D(last["receivable"]):
                r["positions"][code] = {
                    "units": str(units),
                    "value": money(market),
                    "id": signal["id"],
                }
            if event and event["action"] not in {"空仓", "持有", "等待到账"}:
                r["actions"].append([code, event["action"], signal["id"]])
            for order in run["exits"]:
                if order["available"] == day:
                    r["actions"].append([code, "到账 " + order["net"], signal["id"]])
    for r in rows.values():
        if D(r["cash"]) < 0:
            raise ValueError("超出共用本金")
        r["equity"] = (
            None
            if r.get("missing")
            else money(sum(D(r[k]) for k in ("cash", "reserved", "receivable", "market")))
        )
    if state.get("calendar_conflicts"):
        # Keep the posted settlement in the ledger, but quarantine spending
        # until the conflicting calendar can be reconciled.
        rows[state["days"][-1]]["spendable"] = "0.00"
    return list(rows.values())


def allocate(state: Json, trials: list[Json], style: str) -> None:
    available = [t["signal"] for t in trials if style not in t["signal"]["allocation"]]
    if not available:
        return
    opening = curve(state, trials, style)[-1]
    cash = D(opening["spendable"] if "spendable" in opening else opening["cash"])
    ranks = state["policy"]["priority"]
    groups: dict[int, list[Json]] = {}
    for s in available:
        c = s["code"]
        reason = s["blocked"]
        if opening.get("missing"):
            reason = reason or "持仓估值断档"
        if c in opening["positions"]:
            reason = reason or "已有资金占用"
        if reason:
            s["allocation"][style] = reason
        else:
            groups.setdefault(ranks.index(c) if c in ranks else len(ranks), []).append(s)
    for rank in sorted(groups):
        group = groups[rank]
        need = STAKE * len(group)
        funded = cash >= need
        for s in group:
            s["allocation"][style] = (
                "预留" if funded else "资金不足" if cash < STAKE else "并列分配未定"
            )
        if funded:
            cash -= need


def regular(state: Json, pricing: dict[str, set[str]] | None = None) -> list[Json]:
    """The locked recurring program spends from its own identical opening cash."""
    spec = state["policy"]["dca"] or state.get("admitted_plan")
    if not spec:
        return []
    weekly = "weekly" in spec
    legs = spec["weekly"] if weekly else [spec]
    cash = CAPITAL
    fees = D(0)
    lots: dict[str, list[tuple[str, D]]] = {leg["instrument"]["code"]: [] for leg in legs}
    days = [d for d in state["days"] if d >= spec.get("start", "")]
    orders: list[Json] = []
    rows: list[Json] = []
    for i, day in enumerate(days):
        if any(d <= day for d in state.get("calendar_gaps", [])):
            break
        actions = []
        for order in orders:
            fund = order["instrument"]
            code = fund["code"]
            amount = order["amount"]
            prefix = code + " " if weekly else ""
            if order.get("cancelled"):
                continue
            if i == order["apply"]:
                if weekly and i < order["price"]:
                    terms = terms_on(state, code, day, order["terms"])
                    reason = gate({**fund, "terms": terms}, day, amount)
                    if reason or not same_terms(order["terms"], terms):
                        order["cancelled"] = True
                        actions.append(prefix + (reason or "条款变化"))
                        continue
                actions.append(prefix + "申请")
            if i == order["price"]:
                terms = terms_on(state, code, day, order["terms"])
                reason = gate({**fund, "terms": terms}, day, amount)
                if reason or not same_terms(order["terms"], terms):
                    order["cancelled"] = True
                    actions.append(prefix + (reason or "条款变化"))
                    continue
                if pricing is not None:
                    pricing.setdefault(day, set()).add(code)
                point = state["fills"].get(code, {}).get(day)
                if not point or not comparable(state, code, day):
                    if pricing is not None:
                        # Identify other live orders at this same pricing endpoint.
                        for pending in orders:
                            if pending.get("cancelled") or pending["price"] != i:
                                continue
                            instrument = pending["instrument"]
                            terms = terms_on(state, instrument["code"], day, pending["terms"])
                            if same_terms(pending["terms"], terms) and not gate(
                                {**instrument, "terms": terms}, day, pending["amount"]
                            ):
                                pricing[day].add(instrument["code"])
                    return rows
                fee = amount * D(terms["buy_fee"])
                lots[code].append(
                    (day, (amount - fee) / D(str(point.get("unit_nav", point["price"]))))
                )
                cash -= amount
                fees += fee
                actions.append(prefix + "定投计价")
            if i == order["confirm"] and not order.get("cancelled"):
                actions.append(prefix + "确认")
        reserved = sum(
            (o["amount"] for o in orders if o["price"] > i and not o.get("cancelled")), D(0)
        )
        due = (
            date.fromisoformat(day).weekday() == spec["weekly_day"]
            if weekly
            else day in spec["dates"]
        )
        if due:
            eligible: list[Json] = []
            for leg in legs:
                fund = leg["instrument"]
                code = fund["code"]
                amount = D(str(leg["amount"]))
                prefix = code + " " if weekly else ""
                t = terms_on(state, code, day, fund.get("terms") or {})
                reason = gate({**fund, "terms": t}, day, amount)
                if state.get("admitted_plan") and day not in state["decision_days"].get(code, []):
                    reason = "无按时定投收盘证据, 不补申请"
                if reason:
                    actions.append(prefix + reason)
                    continue
                price = i + lag(t)
                eligible.append(
                    dict(
                        apply=i + 1,
                        price=price,
                        confirm=price + t["confirm"],
                        terms=t,
                        instrument=fund,
                        amount=amount,
                    )
                )
            required = sum((o["amount"] for o in eligible), D(0))
            if required > cash - reserved:
                actions.append("资金不足")
            else:
                orders.extend(eligible)
                reserved += required
                for o in eligible:
                    actions.append((o["instrument"]["code"] + " " if weekly else "") + "定投预留")
        market = D(0)
        positions = {}
        missing = False
        for code, entries in lots.items():
            mark = state["marks"].get(code, {}).get(day)
            units = sum(
                (
                    qty * entitlement(mark, entry) if mark and "reinvest" in mark else qty
                    for entry, qty in entries
                ),
                D(0),
            )
            value = units * D(str(mark.get("unit_nav", mark["price"]))) if mark else D(0)
            market += value
            if units:
                valid = comparable(state, code, day)
                missing = missing or not valid
                positions[code] = {"units": str(units), "value": money(value) if valid else None}
        r = row(day, cash - reserved, reserved, market=D(money(market)), fees=fees)
        if missing:
            r.update(equity=None, missing=True)
        if weekly:
            r["positions"] = positions
        else:
            r["units"] = str(units)
        r["actions"] = actions
        rows.append(r)
    return rows


def metrics(rows: list[Json], end: str, opening: D = CAPITAL) -> Json:
    if not rows or rows[-1]["day"] != end or rows[-1]["equity"] is None:
        return {"end": end, "equity": None, "reason": "缺少同端点估值或事前定投条件"}
    high = opening
    drawdown = D(0)
    for r in rows:
        if r["equity"] is None:
            continue
        value = D(r["equity"])
        high = max(value, high)
        drawdown = max(drawdown, 1 - value / high)
    last = rows[-1]
    return {
        **last,
        "end": end,
        "net_cny": money(value - opening),
        "return_pct": money(100 * (value / opening - 1)),
        "drawdown_pct": None if any(r["equity"] is None for r in rows) else money(100 * drawdown),
        "invested_pct": money(100 * D(last["market"]) / value),
        "occupied": money(D(last["reserved"]) + D(last["receivable"])),
    }


def project(state: Json) -> Json:
    days = state["days"]
    if not days:
        return {}
    trials = [independent(state, s) for s in state["signals"]]
    curves = {"cash": [row(d) for d in days], "regular": regular(state)}
    for style in RULES["exit"]:
        allocate(state, trials, style)
        curves[style] = curve(state, trials, style)
    funded: Json = {}
    for style in RULES["exit"]:
        lots = [t for t in trials if t["signal"]["allocation"][style] == "预留"]
        funded[style] = {
            "admitted": len(lots),
            "not_allocated": len(trials) - len(lots),
            "by_entry": {k: v for k, v in summary(lots).items() if k.endswith("_" + style)},
        }
    return {"curves": curves, "independent": trials, "stats": summary(trials), "funded": funded}
