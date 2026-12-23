"""Admission checks for a protected, permissioned normalized feed (not Wind raw data)."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal as D

from investor_core.personal_brief import Json
from investor_core.satellite_radar import at_cut, clock, gate, sense
from investor_core.satellite_value import comparison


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
        r"(?i)^(?:synthetic:|bearer )|[?&](?:key|token|api[_-]?key|signature)=|https?://[^/]+@",
        value,
    ):
        raise ValueError("拒绝样本或带认证资料的来源")


def admit(raw: Json, now: datetime) -> Json:
    """Fail closed before archiving. Authentication and rights belong to the host."""
    check_payload(raw)
    cut = clock(raw["captured_at"])
    proof = raw.get("admission", {})
    if (
        raw.get("mode") != "PUBLIC"
        or raw.get("sample") is not None
        or cut.date() != now.date()
        or cut > now
        or cut.hour < 15
        or cut.weekday() >= 5
        or str(cut.date()) in raw.get("holidays", [])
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
    plan = raw["shadow_plan"]
    original = raw["original"]
    regular = plan["regular"]
    if (
        not plan.get("known_at")
        or clock(plan["known_at"]) >= cut
        or regular["code"] != original["code"]
        or not regular["dates"]
        or sorted(set(regular["dates"])) != regular["dates"]
        or D(regular["amount"]) <= 0
        or gate(original, str(cut.date()), D(regular["amount"]))
    ):
        raise ValueError("事前定投约定未核实")
    radar = sense(raw, cut)
    if (
        radar.get("blocked")
        or radar["gaps"]
        or radar["sessions"][-1] != str(cut.date())
        or not radar["all"]
        or radar["coverage"][0] != radar["coverage"][1]
        or radar["amount_coverage"] != radar["coverage"][1]
    ):
        raise ValueError("行情或成交额未通过准入")
    for f in [original, *raw.get("funds", [])]:
        code = f["code"]
        if (
            not f.get("known_at")
            or not at_cut(f, cut)
            or not f.get("terms")
            or not at_cut(f["terms"], cut)
            or not f["terms"].get("known_at")
            or not f.get("source")
            or raw["paths"][code].get("basis") not in {"UNIT_NAV", "TOTAL_RETURN"}
            or str(cut.date()) not in radar["paths"][code]
        ):
            raise ValueError("缺少可比报价或渠道时点")
    return {**regular, "instrument": original, "known_at": plan["known_at"]}


def verified(state: Json, result: Json, first: bool, authorized: bool) -> None:
    if not authorized or result["mode"] != "PUBLIC" or not first or result["status"] != "收盘":
        return
    day = result["cutoff"][:10]
    if (
        day != result["valuation"]
        or result["calendar_gaps"]
        or result["calendar_conflicts"]
        or any(row.get("equity") is None for row in result["comparison"]["paths"].values())
    ):
        return
    state.setdefault("verified", {}).setdefault(day, result["evidence_id"])


def four_weeks(state: Json, result: Json) -> Json:
    start = min(state["verified"])
    until = str(date.fromisoformat(start) + timedelta(days=27))
    days = [d for d in state["days"] if start <= d <= until]
    dates = [date.fromisoformat(start) + timedelta(days=i) for i in range(28)]
    expected = {str(d) for d in dates if d.weekday() < 5 and str(d) <= result["cutoff"][:10]} - set(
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
    if result["cutoff"][:10] < until:
        return review
    if gaps or any(d <= until for d in result["calendar_gaps"] + result["calendar_conflicts"]):
        review["status"] = "四周有缺口, 不判胜负"
        return review
    review.update(
        status="四周待独立评价",
        comparison=comparison(result["projection"]["curves"], days[-1], start),
    )
    return review
