"""Historical portfolio research from a dated panel of reinvested monthly returns."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path

from investor_core.personal_advice import _required, version_key
from investor_core.personal_brief import Json, load, money
from investor_core.personal_discovery import LOCAL, _metrics

ONE = Decimal(1)


def _growth(factors: list[Decimal]) -> Decimal:
    growth = ONE
    for factor in factors:
        growth *= factor
    return growth


def _summary(months: list[str], factors: list[Decimal]) -> Json:
    path = {"期初": ONE}
    value = ONE
    for m, factor in zip(months, factors, strict=True):
        value *= factor
        path[m] = value
    return {
        **_metrics(path),
        "annualized_pct": money((value ** (Decimal(12) / len(months)) - ONE) * 100),
    }


def _robustness(months: list[str], base: list[Decimal], alternate: list[Decimal]) -> Json:
    relative = _growth(alternate) - _growth(base)
    wins = sum(
        _growth(alternate[i : i + 12]) > _growth(base[i : i + 12]) for i in range(len(months) - 11)
    )
    remove = {}
    for i, month in enumerate(months):
        delta = _growth(alternate[:i] + alternate[i + 1 :]) - _growth(base[:i] + base[i + 1 :])
        if relative and delta * relative <= 0:
            remove[month] = money(delta * 100)
    return {
        "cumulative_gap_pp": money(relative * 100),
        "rolling_12m_wins": wins,
        "windows": len(months) - 11,
        "sensitive_months": remove,
    }


def _series(panel: Json, months: list[str], code: str) -> list[Decimal]:
    result = []
    for month in months:
        raw = panel["returns_pct"][month].get(code)
        if raw is None:
            raise ValueError(f"{code} 缺 {month} 月收益")
        try:
            change = Decimal(str(raw))
        except InvalidOperation as e:
            raise ValueError(f"{code} 无效月收益") from e
        if not change.is_finite() or change <= -100:
            raise ValueError(f"{code} 无效月收益")
        result.append(change / 100)
    return result


def compare_pool(path: Path, end: date, previous: Path | None) -> Json:
    """Replace only the specified sleeve; never infer weights from account screenshots."""
    return compare_panel(load(path), end, previous)


def compare_panel(panel: Json, end: date, previous: Path | None = None) -> Json:
    _required(panel, "source", "basis", "observed_on", "replace")
    observed = date.fromisoformat(panel["observed_on"])
    if panel["basis"] != "reinvested_monthly_pct" or observed > end:
        raise ValueError("Require dated monthly total returns known by the cutoff")
    months = sorted(panel["returns_pct"])
    dates = [date.fromisoformat(m + "-01") for m in months]
    if (
        len(months) < 12
        or dates[-1] >= observed.replace(day=1)
        or any((b.year - a.year) * 12 + b.month - a.month != 1 for a, b in pairwise(dates))
    ):
        raise ValueError("Require at least 12 consecutive complete months")
    final_date = dates[-1].replace(day=monthrange(dates[-1].year, dates[-1].month)[1])
    weights = {c: Decimal(str(v)) for c, v in panel["weights_pct"].items()}
    ref = panel["replace"]
    if (
        ref not in weights
        or not weights[ref]
        or any(not w.is_finite() or w < 0 for w in weights.values())
        or sum(weights.values()) != 100
    ):
        raise ValueError("Expected a positive sleeve and nonnegative weights summing to 100%")
    sleeve = Decimal(str(panel.get("shift_pct", weights[ref])))
    if not sleeve.is_finite() or not 0 < sleeve <= weights[ref]:
        raise ValueError("Shift must fit the original allocation")
    inputs = {c: _series(panel, months, c) for c in weights if weights[c]}
    base = [
        ONE + sum((values[i] * weights[c] / 100 for c, values in inputs.items()), Decimal(0))
        for i in range(len(months))
    ]
    original = _summary(months, base)
    lines = [
        f"{months[0]} 至 {months[-1]} 月末历史模拟, 每月恢复假设权重, 分红再投资。",
        f"仅移动 {ref} 的组合权重 {sleeve} 个百分点。原方案年化 {original['annualized_pct']}%, "
        f"累计 {original['change_pct']}%, 月末最大回撤 {original['drawdown_pct']}%。",
    ]
    prior = load(previous) if previous else {}
    if prior and prior["end"] > end.isoformat():
        raise ValueError("Future study cannot be the baseline")
    known = {r["id"] for r in prior.get("discoveries", [])}
    leads = []
    gaps = {}
    for code in sorted(set(panel["candidates"])):
        if code == ref:
            raise ValueError("Use a distinct replacement")
        try:
            candidate = _series(panel, months, code)
        except ValueError as exc:
            gaps[code] = str(exc)
            lines.append(str(exc) + ", 不作比较。")
            continue
        alternate = [v + (candidate[i] - inputs[ref][i]) * sleeve / 100 for i, v in enumerate(base)]
        metrics = _summary(months, alternate)
        tests = _robustness(months, base, alternate)
        sensitive = "、".join(tests["sensitive_months"])
        stability = (
            f"去掉其中任一月份即可使相对结果变号或持平: {sensitive}。"
            if sensitive
            else "未见剔除单月导致相对结果变号。"
        )
        message = (
            f"{code} 情景: 年化 {metrics['annualized_pct']}%, 月末最大回撤 "
            f"{metrics['drawdown_pct']}%, 累计差 {tests['cumulative_gap_pp']} 个百分点。"
            f"滚动一年领先 {tests['rolling_12m_wins']}/{tests['windows']}。{stability}"
        )
        fact = {
            "basis": "monthly_rebalance_v1",
            "code": code,
            "reference": ref,
            "weights_pct": {c: str(v.normalize()) for c, v in weights.items()},
            "shift_pct": str(sleeve.normalize()),
            "window": [dates[0].isoformat(), final_date.isoformat()],
            "paths": {
                c: {d.isoformat(): str(v.normalize()) for d, v in zip(dates, series, strict=True)}
                for c, series in {**inputs, code: candidate}.items()
            },
        }
        key = version_key(fact)
        research = {
            "source": panel["source"],
            "checked_at": datetime.now(LOCAL).isoformat(),
            "observation": fact,
            "observation_id": key,
            "finding": f"{months[0]} 至 {months[-1]} 月度历史模拟 / "
            + message
            + "WARNING 事后假设, 未核本人可买性与费用。",
        }
        state = "已见" if key in known else ("新证据" if previous else "首次观察")
        leads.append(
            {
                "id": key,
                "state": state,
                "code": code,
                "metrics": metrics,
                "tests": tests,
                "research": research,
            }
        )
        lines.append(state + " / " + message)
    lines.extend(
        [
            f"来源 {panel['source']} (资料日期 {observed})。WARNING 历史样本, 有选择偏差。",
            "滚动窗口重叠, 不是胜率预测。未模拟个人费用、成交限制或日内波动。",
            "复核持仓重合、其他期间和可买条件后再判断。未调整策略或存量。",
        ]
    )
    return {
        "end": end.isoformat(),
        "months": months,
        "original": original,
        "gaps": gaps,
        "discoveries": leads,
        "display_text": "\n".join(lines),
    }
