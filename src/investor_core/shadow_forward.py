"""Admission checks for a protected, permissioned normalized feed (not Wind raw data)."""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from investor_core.personal_brief import Json, load
from investor_core.satellite_radar import at_cut, clock, gate, sense
from investor_core.satellite_value import comparison
from investor_core.shadow_quality import calendar


def check_payload(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            name = re.sub("[^a-z]", "", str(key).lower())
            if name.endswith(
                (
                    "token",
                    "password",
                    "apikey",
                    "secret",
                    "authorization",
                    "cookie",
                    "credential",
                    "privatekey",
                )
            ):
                raise ValueError("数据含未批准的认证字段")
            check_payload(item)
    elif isinstance(value, list):
        for item in value:
            check_payload(item)
    elif isinstance(value, str) and re.search(
        r"(?i)^(?:synthetic:|bearer )|[?&](?:key|token|api[_-]?key|signature)=[^\s\x22\x27&]|https?://[^/]+@",
        value,
    ):
        raise ValueError("拒绝样本或带认证资料的来源")


def closing_data(raw: Json, cut: datetime) -> Json:
    """Keep the original packet intact. Only finished CN daily bars enter the journal."""

    def complete(item: Json) -> bool:
        return all(
            item.get(k, True) is True
            for k in ("complete", "is_final", "final", "closed", "close_confirmed")
        ) and item.get("status", "CLOSED") in {"CLOSED", "FINAL", "COMPLETE", "收盘"}

    paths = {}
    for code, series in raw["paths"].items():
        rows = []
        for row in series["rows"]:
            known = clock(row["known_at"])
            if known.date() == date.fromisoformat(row["day"]) and known.hour < 15:
                continue
            if not complete(row) or (
                not complete(series)
                and (row["day"] == str(cut.date()) or series.get("basis") == "UNIT_NAV")
            ):
                continue
            rows.append(row)
        paths[code] = {**series, "rows": rows}

    def instrument(f: Json) -> Json:
        terms = f.get("terms")
        if (
            not f.get("known_at")
            or not at_cut(f, cut)
            or not f.get("source")
            or not terms
            or not terms.get("known_at")
            or not at_cut(terms, cut)
        ):
            return {**f, "terms": None}
        return f

    if "weekly" in raw.get("shadow_plan", {}):
        if raw.get("original") is not None:
            raise ValueError("定投约定重复")
        plan = raw["shadow_plan"]
        legs = [{**leg, "instrument": instrument(leg["instrument"])} for leg in plan["weekly"]]
        return {
            **raw,
            "paths": paths,
            "shadow_plan": {**plan, "weekly": legs},
            "funds": [instrument(f) for f in raw.get("funds", [])],
        }

    return {
        **raw,
        "paths": paths,
        "original": instrument(raw["original"]),
        "funds": [instrument(f) for f in raw.get("funds", [])],
    }


def check_mandate(packet: Json, prior: Json | None) -> None:
    """A market provider cannot choose the initial weekly allocation."""
    plan = packet.get("shadow_plan") or {}
    path = os.getenv("INVESTOR_SHADOW_WEEKLY")
    if not path and ("weekly" not in plan or prior):
        return
    if not path or "weekly" not in plan:
        raise ValueError("缺少已登记的周定投方案")
    try:
        owner = load(Path(path))
        expected = (
            owner["known_at"],
            owner["channel"],
            owner["weekday"],
            tuple(sorted((k, D(str(v))) for k, v in owner["amounts"].items())),
        )
        if weekly_identity(plan) != expected:
            raise ValueError
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError, OSError):
        raise ValueError("周定投与事前登记不一致") from None


def weekly_identity(plan: Json) -> tuple[object, ...]:
    """Lock the budget and share classes. Daily evidence may change, the plan may not."""
    return (
        plan["known_at"],
        plan["weekly_channel"],
        plan["weekly_day"],
        tuple(sorted((leg["instrument"]["code"], D(leg["amount"])) for leg in plan["weekly"])),
    )


def validate_weekly(plan: Json, cut: datetime) -> None:
    if (
        set(plan) != {"known_at", "weekly_channel", "weekly_day", "weekly"}
        or plan["weekly_channel"] != "支付宝"
        or type(plan["weekly_day"]) is not int
        or plan["weekly_day"] != 2
        or clock(plan["known_at"]) >= cut
        or not isinstance(plan["weekly"], list)
        or len(plan["weekly"]) != 4
    ):
        raise ValueError("周定投约定未核实")
    seen = set()
    for leg in plan["weekly"]:
        fund = leg["instrument"]
        code = fund["code"]
        if (
            set(leg) != {"amount", "instrument"}
            or not re.fullmatch(r"[0-9]{6}", code)
            or code in seen
            or fund["venue"] != "OTC"
            or not re.fullmatch(r"[0-9]{1,6}(?:[.][0-9]{1,2})?", str(leg["amount"]))
            or D(str(leg["amount"])) <= 0
        ):
            raise ValueError("周定投标的或预算无效")
        seen.add(code)


def admit(raw: Json, now: datetime, *, settlement_day: str | None = None) -> Json:
    """Fail closed before archiving. Authentication and rights belong to the host."""
    check_payload(raw)
    cut = clock(raw["captured_at"])
    proof = raw.get("admission", {})
    receipt = settlement_day is not None
    if proof.get("valuation_only", False) is not receipt:
        raise ValueError("仅原账户允许补充估值")
    session = date.fromisoformat(settlement_day) if settlement_day else cut.date()
    if (
        raw.get("mode") != "PUBLIC"
        or raw.get("sample") is not None
        or cut.date() != now.date()
        or cut > now
        or session > cut.date()
        or (session == cut.date() and cut.hour < 15)
        or session.weekday() >= 5
        or str(session) in raw.get("holidays", [])
        or str(session) in calendar(session)["holidays"]
        or proof.get("market_closed", True) is not True
        or proof.get("close_complete", True) is not True
        or proof.get("session_status", "CLOSED") != "CLOSED"
        or not all(
            proof.get(k) is True
            for k in (
                "live",
                "archive_allowed",
                "calendar_verified",
                "channels_verified",
                "disclosures_verified",
            )
        )
        or raw.get("directory", {}).get("bias") == "合成"
        or not raw.get("sources")
        or any(p.get("basis") not in {"UNIT_NAV", "TOTAL_RETURN"} for p in raw["paths"].values())
        or not proof.get("source")
        or not proof.get("known_at")
        or not at_cut(proof, cut)
        or proof.get("conflicts") != []
        or raw.get("gaps")
        or raw.get("basis") != "TOTAL_RETURN"
        or not raw.get("directory", {}).get("known_at")
        or not at_cut(raw["directory"], cut)
        or any(not at_cut(desc, cut) for desc in raw["directions"].values())
    ):
        raise ValueError("未通过当日真实证据及存储许可检查")
    if "weekly" in raw["shadow_plan"]:
        try:
            validate_weekly(raw["shadow_plan"], cut)
        except (KeyError, TypeError, AttributeError, ArithmeticError):
            raise ValueError("周定投约定未核实") from None
    raw = closing_data(raw, cut)
    plan: Json = raw["shadow_plan"]
    if "weekly" in plan:
        locked = plan
    else:
        original = raw["original"]
        regular = plan["regular"]
        if (
            not plan.get("known_at")
            or clock(plan["known_at"]) >= cut
            or regular["code"] != original["code"]
            or not regular["dates"]
            or sorted(set(regular["dates"])) != regular["dates"]
            or D(regular["amount"]) <= 0
        ):
            raise ValueError("事前定投约定未核实")
        locked = {**regular, "instrument": original, "known_at": plan["known_at"]}
    if "weekly" in plan:
        universe = {f["code"]: f for f in raw.get("funds", [])}
        for leg in plan["weekly"]:
            fund = leg["instrument"]
            other = universe.get(fund["code"])
            if other is not None and (
                other.get("terms") != fund.get("terms") or other.get("venue") != fund["venue"]
            ):
                raise ValueError("同一工具的渠道条款冲突")
    radar = sense(raw, cut)
    if (
        radar.get("blocked")
        or set(radar["gaps"]).intersection(raw["directions"])
        or radar["sessions"][-1] != str(session)
        or not radar["all"]
        or radar["coverage"][0] != radar["coverage"][1]
        or radar["amount_coverage"] != radar["coverage"][1]
    ):
        raise ValueError("行情或成交额未通过准入")
    return locked


def dependencies(state: Json, raw: Json, result: Json, day: str) -> set[str]:
    """Freeze dependencies from the decision and ledger, never from a later quote."""
    required: set[str] = set()
    curves = result["projection"]["curves"]
    for route in ("regular", "dynamic", "staged"):
        row = next((r for r in curves[route] if r["day"] == day), None)
        if row:
            required.update(c for c, p in row.get("positions", {}).items() if D(p["units"]))
            if route == "regular" and D(row.get("units", "0")):
                required.add(raw["original"]["code"])
    plan = raw["shadow_plan"]
    if "weekly" in plan:
        if date.fromisoformat(day).weekday() == plan["weekly_day"]:
            for leg in plan["weekly"]:
                fund = leg["instrument"]
                if not gate(fund, day, D(leg["amount"])):
                    required.add(fund["code"])
    elif day in plan["regular"]["dates"] and not gate(
        raw["original"], day, D(plan["regular"]["amount"])
    ):
        required.add(raw["original"]["code"])
    if not curves["regular"] or curves["regular"][-1]["day"] != day:
        from investor_core.satellite_account import regular

        pricing: dict[str, set[str]] = {}
        regular(state, pricing)
        required.update(pricing.get(day, set()))
        if curves["regular"]:
            required.update(curves["regular"][-1].get("positions", {}))
    active = {r["code"] for r in result["brief"]["market"]["all"] if r["signals"]}
    for fund in raw.get("funds", []):
        if fund.get("venue") == "OTC" and fund.get("proxy") in active and not gate(fund, day):
            required.add(fund["code"])
    return required


def unresolved(state: Json, day: str, requirements: Json) -> Json:
    missing = {}
    for code, basis in requirements.items():
        point = state["marks"].get(code, {}).get(day, {})
        if (
            point.get("basis") != "TOTAL_RETURN"
            or day in state["invalid"].get(code, [])
            or (
                basis == "UNIT_NAV"
                and ("unit_nav" not in point or point.get("distribution") is None)
            )
        ):
            missing[code] = basis
    return missing


def verified(
    state: Json, result: Json, first: bool, authorized: bool, raw: Json | None = None
) -> None:
    """Only admitted first decisions create obligations. A receipt never creates a decision."""
    if not authorized or result["mode"] != "PUBLIC":
        return
    routes = ("cash", "regular", "dynamic", "staged")
    if raw is None:
        # Standalone report validation has no authority to settle a journal.
        day = result["cutoff"][:10]
        if (
            first
            and result["status"] == "收盘"
            and day == result["valuation"]
            and not result["calendar_gaps"]
            and not result["calendar_conflicts"]
            and not state.get("admitted_plan")
            and all(
                result["comparison"]["paths"].get(k, {}).get("equity") is not None for k in routes
            )
        ):
            state.setdefault("verified", {}).setdefault(day, result["evidence_id"])
        return
    today = result["cutoff"][:10]
    waiting = state.setdefault("pending_valuation", {})
    tracking = state.setdefault("tracking_nav", {})
    if first and result["status"] == "收盘" and today == result["valuation"]:
        legs = raw["shadow_plan"].get("weekly", [])
        instruments = [leg["instrument"] for leg in legs] or [raw["original"]]
        instruments.extend(f for f in raw.get("funds", []) if f.get("venue") == "OTC")
        required = {f["code"] for f in instruments}
        required.update(c for c, p in raw["paths"].items() if p["basis"] == "UNIT_NAV")
        needed = dependencies(state, raw, result, today)
        required.update(needed)
        waiting[today] = {
            c: raw["paths"].get(c, {}).get("basis", "UNIT_NAV") for c in sorted(required)
        }

        tracking[today] = {c: b for c, b in waiting[today].items() if c not in needed}
        waiting[today] = {c: b for c, b in waiting[today].items() if c in needed}
    for day, optional in list(tracking.items()):
        if missing := unresolved(state, day, optional):
            tracking[day] = missing
        else:
            del tracking[day]
    result["forward"].update(tracking_nav=tracking, dependency_rule="S04-NAV-2")
    curves = result["projection"]["curves"]
    complete = set.intersection(
        *({r["day"] for r in curves[name] if r.get("equity") is not None} for name in routes)
    )
    confirmed = state.setdefault("confirmed_by", {})
    pending: Json = {}
    for day, requirements in list(waiting.items()):
        missing = unresolved(state, day, requirements)
        if (
            missing
            or day not in complete
            or result["calendar_gaps"]
            or result["calendar_conflicts"]
        ):
            pending[day] = missing
            continue
        decision = state["decisions"][day]
        state.setdefault("verified", {})[day] = decision["evidence"]
        confirmed[day] = result["evidence_id"]
        del waiting[day]
    result["forward"].update(pending_valuation=pending, confirmed_by=confirmed)
    if pending:
        result["forward"]["reason"] = "已锁定首判, 待确认净值或四路径估值"


def four_weeks(state: Json, result: Json) -> Json:
    start = min([*state["verified"], *state.get("pending_valuation", {})])
    until = str(date.fromisoformat(start) + timedelta(days=27))
    days = [d for d in state["days"] if start <= d <= until]
    dates = [date.fromisoformat(start) + timedelta(days=i) for i in range(28)]
    through = result["valuation"] if result.get("status") == "估值确认" else result["cutoff"][:10]
    expected = {str(d) for d in dates if d.weekday() < 5 and str(d) <= through} - set(
        state.get("holidays", [])
    )
    gaps = sorted((expected | set(days)) - (set(state["verified"]) & set(days)))
    review: Json = {
        "start": start,
        "through": until,
        "missing": gaps,
        "status": "未满四周",
        "comparison": None,
    }
    if through < until:
        return review
    if gaps or any(d <= until for d in result["calendar_gaps"] + result["calendar_conflicts"]):
        review["status"] = "四周有缺口, 不判胜负"
        return review
    curves = result["projection"]["curves"]
    if any(
        [
            row["day"]
            for row in rows
            if start <= row["day"] <= until and row.get("equity") is not None
        ]
        != days
        for rows in curves.values()
    ):
        review["status"] = "四周估值不可比, 不判胜负"
        return review
    review.update(
        status="四周待独立评价",
        comparison=comparison(curves, days[-1], start),
    )
    return review
