"""Normalize private Wind evidence for the existing protected shadow feed."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal as D
from pathlib import Path

from investor_core import wind_alice as wind
from investor_core import wind_window as window
from investor_core.personal_brief import Json
from investor_core.satellite_radar import clock
from investor_core.shadow_entry import action_evidence, check_binding, close_review, review_id
from investor_core.shadow_forward import admit


def _hash(value: Json) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def coverage(root: Path, codes: set[str], cut: datetime) -> dict[str, list[str]]:
    """Read only. No billing or creation of missing evidence directories."""
    days = list(map(str, window.sessions(cut.date())))
    gaps = {}
    for code in sorted(codes):
        if not code.isascii() or len(code) != 6 or not code.isdigit():
            raise ValueError("标的代码异常")
        folder = root / ("isolated-" + code)
        rows = {}
        if folder.exists():
            window._private(folder)
            rows = window._load(folder, _symbol(code), cut=cut)
        gaps[code] = [d for d in days if d not in rows]
    return gaps


def _symbol(code: str) -> str:
    return code + (".SH" if code.startswith("5") else ".SZ")


def _stable(bounds: list[tuple[D, D]]) -> bool:
    # The frozen radar uses turnover only for coverage and a 5+5 display.
    # Extremes bound every combination, including mixed-source days.
    for i in range(9, len(bounds)):
        first = bounds[i - 9 : i - 4]
        last = bounds[i - 4 : i + 1]
        low = sum(a for a, b in last) - sum(b for a, b in first)
        high = sum(b for a, b in last) - sum(a for a, b in first)
        if low <= 0 <= high and low != high:
            return False
    return True


def _known_after_close(point: Json, d: str) -> bool:
    known = clock(point["known_at"])
    return str(known.date()) > d or (str(known.date()) == d and known.hour >= 15)


def verified_etf(series: Json, rows: Json, checks: dict[str, Json], cut: datetime) -> Json:
    """Require full independent close, units and turnover, plus all partial overlaps."""
    code = series["code"]
    days = list(map(str, window.sessions(cut.date())))
    if (
        series["basis"] != "TOTAL_RETURN"
        or series.get("conflicts")
        or [r["day"] for r in series["rows"]] != days
        or not set(checks) <= {"sina", "sohu", "eastmoney", "sse", "tencent"}
        or not set(days) <= rows.keys()
    ):
        raise ValueError("Wind 或独立窗口不完整")
    out = []
    bounds = []
    complete: dict[str, set[tuple[str, str]]] = {
        "close": set(),
        "volume": set(),
        "amount_cny": set(),
    }
    for d, prior in zip(days, series["rows"], strict=True):
        r = rows[d]
        price, volume, amount = (D(str(r[k])) for k in ("close", "volume", "amount_cny"))
        if (
            r["code"] != _symbol(code)
            or r["source"] != "Wind"
            or r["basis"] != "ETF_PRICE_ONLY"
            or price != D(prior["price"])
            or not _known_after_close(prior, d)
            or clock(prior["known_at"]) > cut
            or min(price, volume, amount) <= 0
        ):
            raise ValueError("Wind 标的或收盘冲突")
        amounts = [amount]
        if "amount" in prior:
            amounts.append(D(prior["amount"]))
        for name, ref in checks.items():
            if d not in ref:
                continue
            point = ref[d]
            if (
                point["code"] != r["code"]
                or point["basis"] != r["basis"]
                or point["source"] != name
                or point.get("day", d) != d
                or not _known_after_close(point, d)
                or clock(point["known_at"]) > cut
            ):
                raise ValueError("独立来源、时间或口径异常")
            for key in complete:
                if point.get(key) is None:
                    continue
                value = D(str(point[key]))
                if not value.is_finite() or value <= 0:
                    raise ValueError("无效交叉证据")
                if key == "amount_cny":
                    amounts.append(value)
                elif D(str(r[key])) != value:
                    raise ValueError("收盘或成交量冲突")
                complete[key].add((name, d))
        bounds.append((min(amounts), max(amounts)))
        out.append(
            dict(
                day=d,
                price=str(price),
                volume=str(volume),
                amount=str(amount),
                source="wind-" + code,
                amount_source="wind-" + code,
                known_at=cut.isoformat(),
            )
        )
    if not all(
        any(all((name, d) in seen for d in days) for name in checks) for seen in complete.values()
    ):
        raise ValueError("独立窗口缺失")
    if not _stable(bounds):
        raise ValueError("成交额差异可能影响判断")
    return {**series, "rows": out, "wind_robust": any(a != b for a, b in bounds)}


# Disputed observations require explicit same-date manager evidence. Never copy
# a previous NAV or infer publication from a matching number.
DISPUTED_NAV = frozenset({("014978", "2026-12-29")})


def _nav_clock(fact: Json, day: str, cut: datetime) -> None:
    if not fact.get("known_at") or not _known_after_close(fact, day):
        raise ValueError("缺少实际可知时间")
    known = clock(fact["known_at"])
    retrieved = clock(fact["retrieved_at"]) if fact.get("retrieved_at") else None
    disclosed = clock(fact["disclosed_at"]) if fact.get("disclosed_at") else None
    if known > cut or not (disclosed or retrieved or known) <= (retrieved or known) <= known:
        raise ValueError("净值时间证据不符")
    for stamp in (disclosed, retrieved):
        if stamp and not _known_after_close({"known_at": stamp.isoformat()}, day):
            raise ValueError("估值日尚未收盘")


def nav_path(
    code: str,
    result: Json,
    days: list[date],
    reference: Json,
    actions: tuple[Json, bytes],
    cut: datetime,
) -> Json:
    """Only use disclosed NAVs. Distribution dates require separate per-unit evidence."""
    observed = wind.nav_values(result, days, code)
    receipt, events = action_evidence(code, actions[1], actions[0], cut)
    if (
        code not in wind.WEEKLY_CODES
        or not set(days) <= set(window.sessions(cut.date()))
        or clock(receipt["retrieved_at"]) > cut
        or clock(receipt["retrieved_at"]).date() != cut.date()
    ):
        raise ValueError("净值或分红证据越界")
    cash = {e["ex_date"]: e["cash_per_unit"] for e in events}
    if len(cash) != len(events):
        raise ValueError("分红证据重复")
    rows = []
    for d in sorted(observed):
        other = reference[d]
        # A dated vendor cell is a candidate, never proof of publication.
        manager = other.get("manager")
        # The owner documented a date conflict on this specific vendor observation.
        if (code, d) in DISPUTED_NAV and manager is None:
            raise ValueError("该日净值有争议, 需要管理人同日披露")
        fact = manager if manager is not None else other
        if fact.get("day") != d or fact.get("code") != code or D(fact["nav"]) != D(observed[d]):
            raise ValueError("管理人披露或独立净值日期、标的、金额不符")
        if manager is not None and fact.get("source") != "manager":
            raise ValueError("未确认管理人来源")
        _nav_clock(other, d, cut)
        if manager is not None:
            _nav_clock(manager, d, cut)
        query = other.get("query_date")
        if query and not date.fromisoformat(d) <= date.fromisoformat(query) <= cut.date():
            raise ValueError("查询日与估值日不符")
        if d in cash:
            raise ValueError("非零分红须取得 Wind 每份分配证据")
        distribution = "0"
        if (
            other["code"] != code
            or other.get("day") != d
            or other["source"] != "eastmoney"
            or D(other["nav"]) != D(observed[d])
            or D(other["distribution"]) != D(distribution)
        ):
            raise ValueError("净值或分红冲突")
        rows.append(
            dict(
                day=d,
                price=observed[d],
                distribution=distribution,
                query_date=query,
                disclosed_at=fact.get("disclosed_at"),
                retrieved_at=fact.get("retrieved_at"),
                manager_verified=manager is not None,
                known_at=cut.isoformat(),
                source="wind-" + code,
            )
        )
    return dict(code=code, rows=rows, basis="UNIT_NAV", calendar="CN", currency="CNY", conflicts=[])


def verify_wind(packet: Json) -> None:
    sources = packet["sources"]
    keys = {k for k in sources if k.startswith("wind-")}
    if not keys:
        raise ValueError("正式行情需要 Wind 证据")
    if keys != {"wind-" + c for c in packet["paths"]}:
        raise ValueError("禁止混入非 Wind 行情")
    for code, path in packet["paths"].items():
        key = "wind-" + code
        if path["basis"] == "TOTAL_RETURN":
            if code in wind.WEEKLY_CODES or any("distribution" in row for row in path["rows"]):
                raise ValueError("不得以场内价格替代场外净值")
            if not isinstance(path.get("wind_robust"), bool) or any(
                D(row.get("volume", "0")) <= 0 or D(row.get("amount", "0")) <= 0
                for row in path["rows"]
            ):
                raise ValueError("缺少量额或交叉验证")
        elif (
            path["basis"] != "UNIT_NAV"
            or code not in wind.WEEKLY_CODES
            or any(
                r.get("distribution") is None
                or ((code, r["day"]) in DISPUTED_NAV and r.get("manager_verified") is not True)
                for r in path["rows"]
            )
        ):
            raise ValueError("基金复权依据不全")
        if (
            sources[key]["url"] != wind.FUND_ENDPOINT
            or sources[key]["sha256"] != _hash(path)
            or not path["rows"]
            or path.get("conflicts")
            or any(r["source"] != key or r.get("amount_source", key) != key for r in path["rows"])
        ):
            raise ValueError("Wind 路径与证据不符")


def wind_close(
    draft: Json,
    root: Path,
    checks: dict[str, dict[str, Json]],
    account: str,
    cut: datetime,
    *,
    nav: Json | None = None,
) -> Json:
    """Called by the protected host after prepare_close, before the existing journal."""
    from investor_core.satellite_sources import PANEL
    from investor_core.shadow_archive import checked_sources
    from investor_core.shadow_forward import check_mandate

    check_mandate(draft, None)
    if (
        set(draft["directions"]) != set(PANEL)
        or clock(draft["captured_at"]).date() != cut.date()
        or clock(draft["captured_at"]).hour < 15
        or set(draft["paths"]) != set(PANEL) | {f["code"] for f in draft["funds"]}
        or any("actions-" + code not in draft["sources"] for code in draft["paths"])
    ):
        raise ValueError("行情或复权凭证不完整")
    checked_sources(draft)
    packet = deepcopy(draft)
    if not account or "admission" in draft or not clock(draft["captured_at"]) <= cut <= wind._now():
        raise ValueError("非当时收盘包")
    paths = packet["paths"]
    missing = coverage(root, set(paths), cut)
    if any(missing.values()):
        raise ValueError("Wind 行情缺失: " + ",".join(c for c, gap in missing.items() if gap))
    for code, series in paths.items():
        rows = window._load(root / ("isolated-" + code), _symbol(code), cut=cut)
        paths[code] = verified_etf(series, rows, checks[code], cut)
    weekly = {leg["instrument"]["code"] for leg in packet["shadow_plan"]["weekly"]}
    for code, inputs in (nav or {}).items():
        if code not in weekly or code in paths:
            raise ValueError("未登记的净值")
        paths[code] = nav_path(code, inputs[0], inputs[1], inputs[2], inputs[3], cut)
        packet["sources"]["actions-" + code] = inputs[-1][0]
    packet["captured_at"] = cut.isoformat()
    for code, path in paths.items():
        packet["sources"]["wind-" + code] = dict(
            url=wind.FUND_ENDPOINT, sha256=_hash(path), retrieved_at=cut.isoformat()
        )
    checked_sources(packet)
    verify_wind(packet)
    review = close_review(packet, cut)
    if (
        not review["complete_close"]
        or not review["calendar_verified"]
        or not all(review["disclosures"].values())
        or not review["trades"]
    ):
        raise ValueError("未通过收盘核查")
    # Missing channel terms are recorded as individual blocks by the existing gate.
    expected = {f["code"] for f in packet["funds"]} | weekly
    if weekly != wind.WEEKLY_CODES or set(review["trades"]) != expected:
        raise ValueError("渠道检查未覆盖全部工具")
    packet["admission"] = dict(
        source=_hash(review)[:24],
        known_at=cut.isoformat(),
        live=True,
        archive_allowed=bool(account and all("wind-" + c in packet["sources"] for c in paths)),
        calendar_verified=review["calendar_verified"],
        channels_verified=set(review["trades"]) == expected,
        disclosures_verified=all(review["disclosures"].values()),
        conflicts=[],
    )
    packet["admission"]["close_binding"] = review_id(packet, account)
    check_binding(packet, account)
    admit(packet, wind._now())
    return packet


def wind_confirmation(locked: Json, account: str, cut: datetime, nav: Json) -> Json:
    """Append dated NAV observations without recomputing the original ETF decision."""
    from investor_core.shadow_archive import checked_sources

    verify_wind(locked)
    check_binding(locked, account)
    original = clock(locked["captured_at"])
    if not nav or not original < cut <= wind._now() or locked["admission"].get("valuation_only"):
        raise ValueError("需要已锁定收盘及后续披露")
    packet = deepcopy(locked)
    weekly = {leg["instrument"]["code"] for leg in packet["shadow_plan"]["weekly"]}
    for code, (result, days, reference, actions) in nav.items():
        if code not in weekly or not days or days[-1] != original.date():
            raise ValueError("非本次估值标的或日期")
        current = nav_path(code, result, days, reference, actions, cut)
        packet["paths"][code] = current
        packet["sources"]["actions-" + code] = actions[0]
        packet["sources"]["wind-" + code] = dict(
            url=wind.FUND_ENDPOINT, sha256=_hash(current), retrieved_at=cut.isoformat()
        )
    packet["captured_at"] = cut.isoformat()
    proof = packet["admission"]
    proof.update(valuation_only=True, locked_day=str(original.date()), known_at=cut.isoformat())
    proof["close_binding"] = review_id(packet, account)
    checked_sources(packet)
    check_binding(packet, account)
    admit(packet, wind._now(), settlement_day=str(original.date()))
    return packet
