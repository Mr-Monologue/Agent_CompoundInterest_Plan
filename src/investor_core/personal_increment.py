"""Historical same-cash comparisons. Existing shares cancel from every pair."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from itertools import pairwise
from statistics import correlation, stdev

from investor_core.personal_advice import _amount
from investor_core.personal_brief import Json, money
from investor_core.personal_scan import adjusted
from investor_core.personal_scenarios import ONE, _growth, _robustness, _summary, compare_panel


def _stats(months: list[str], factors: list[Decimal], base: list[Decimal]) -> Json:
    sigma = stdev(factors)
    rho = None
    if sigma and stdev(base):
        rho = round(correlation(list(map(float, factors)), list(map(float, base))), 4)
    return {
        **_summary(months, factors),
        "annual_vol_pct": money(sigma * Decimal(12).sqrt() * 100),
        "corr_original": rho,
    }


def increment(
    months: list[str], factors: dict[str, list[Decimal]], code: str, allocation: Json
) -> Json:
    """Illustrative gross principal including nominal cash. No periodic trading of stock."""
    original = factors["002340"]
    other = factors[code]
    total = _amount(allocation["budget"])
    amount = _amount(allocation["002340"])
    if amount <= 0 or not total:
        raise ValueError("expected positive comparison amount")
    part = _amount(amount / 2)
    ones = [ONE] * len(months)
    midpoint = len(months) // 2
    # Each sleeve grows separately. Averaging each month's returns would rebalance.
    variants = {
        "原安排": [(amount, original)],
        "只换新增": [(amount, other)],
        "各半": [(part, original), (part, other)],
        "留现金": [(amount, ones)],
        "分两次换新增": [(part, other), (part, ones[:midpoint] + other[midpoint:])],
        "分两次原安排": [(part, original), (part, ones[:midpoint] + original[midpoint:])],
    }
    plans: Json = {}
    base: list[Decimal] = []
    for name, sleeve in variants.items():
        legs = [
            (_amount(allocation["022463"]), factors["022463"]),
            (_amount(allocation["000032"]), factors["000032"]),
            (_amount(allocation["cash"]), ones),
            *sleeve,
        ]
        if sum(a for a, _ in legs) != total:
            raise ValueError("unequal comparison principal")
        values = [total]
        for i in range(1, len(months) + 1):
            values.append(sum((n * _growth(series[:i]) for n, series in legs), Decimal(0)))
        path = [b / a for a, b in pairwise(values)]
        if not base:
            base = path
        plans[name] = {
            "end_cny": money(values[-1]),
            "vs_original_cny": money(values[-1] - total * _growth(base))
            if name != "原安排"
            else "0.00",
            **_stats(months, path, base),
        }
    # Reset once at each rolling start. No intermediate rebalance.
    windows = {
        months[i]: money(amount * (_growth(other[i : i + 12]) - _growth(original[i : i + 12])))
        for i in range(len(months) - 11)
    }
    return {
        "plans": plans,
        "start_second_tranche_after": months[midpoint - 1],
        "sleeve": _stats(months, other, original),
        "rolling_12m_cny": windows,
        "staged_gap_cny": money(
            part
            * (
                _growth(other)
                - _growth(original)
                + _growth(other[midpoint:])
                - _growth(original[midpoint:])
            )
        ),
        "tests": _robustness(months, original, other),
    }


def analyse(raw: Json, config: Json, panel: Json, codes: list[str]) -> Json:
    end = date.fromisoformat(raw["end"])
    paths: dict[str, dict[str, Decimal]] = {}
    gaps: Json = {}
    for c, nav in raw.get("nav", {}).items():
        try:
            paths[c] = adjusted(nav, raw["div"][c])
        except (KeyError, ValueError, ArithmeticError) as exc:
            gaps[c] = "分红或除息日缺项 " + str(exc)
    result: Json = {"gaps": gaps, "increment": {}, "rebalanced": None}
    # Use the domestic reference calendar, never a later NAV from another month.
    endpoints = {
        d[:7]: d for d in paths.get("002340", {}) if config["start"] <= d and d[:7] < str(end)[:7]
    }
    dates = list(endpoints.values())
    if (
        len(dates) < 13
        or dates[0][:7] != config["start"][:7]
        or any(
            (int(b[:4]) - int(a[:4])) * 12 + int(b[5:7]) - int(a[5:7]) != 1
            for a, b in pairwise(dates)
        )
        or (end.year - int(dates[-1][:4])) * 12 + end.month - int(dates[-1][5:7]) != 1
    ):
        gaps["calendar"] = "缺完整共同月份"
        return result
    months = list(endpoints)[1:]
    result["dates"] = dates
    factors: dict[str, list[Decimal]] = {}
    for c, path in paths.items():
        missing = [day for day in dates if day not in path]
        if missing:
            gaps[c] = "缺共同月末 " + missing[0]
            continue
        factors[c] = [path[b] / path[a] for a, b in pairwise(dates)]
    updated = {
        m: {c: str((values[i] - 1) * 100) for c, values in factors.items()}
        for i, m in enumerate(months)
    }
    # Compare just the discretionary sleeve, even if a common leg cannot be bought.
    if "002340" in factors:
        amount = _amount(config["allocation"]["002340"])
        base = factors["002340"]
        sleeves = {"cash": [ONE] * len(months), "002340": base}
        sleeves.update({c: factors[c] for c in codes if c in factors})
        result["sleeves"] = {
            c: {
                **_stats(months, path, base),
                "end_cny": money(amount * _growth(path)),
                "vs_cash_cny": money(amount * (_growth(path) - ONE)),
                "vs_original_cny": money(amount * (_growth(path) - _growth(base))),
                "tests": _robustness(months, base, path),
            }
            for c, path in sleeves.items()
        }
    if {"022463", "000032", "002340"} <= factors.keys():
        for c in codes:
            if c in factors:
                result["increment"][c] = increment(months, factors, c, config["allocation"])
    else:
        gaps["increment"] = "缺共同投入的完整净值或分红"
    if set(panel["weights_pct"]) <= factors.keys():
        current = {
            **panel,
            "source": "天天基金净值及分红明细, 人民币, 按除息日再投资",
            "observed_on": str(end),
            "returns_pct": updated,
            "candidates": sorted(set(codes + panel["candidates"])),
        }
        result["rebalanced"] = compare_panel(current, end)
        result["max_archive_diff_pp"] = {
            c: str(
                max(
                    abs(Decimal(updated[m][c]) - Decimal(str(old[c])))
                    for m, old in panel["returns_pct"].items()
                    if m in updated and c in old
                )
            )
            for c in factors
            if any(m in updated and c in old for m, old in panel["returns_pct"].items())
        }
    else:
        gaps["rebalanced"] = "缺原假设组合成分的完整共同区间"
    return result
