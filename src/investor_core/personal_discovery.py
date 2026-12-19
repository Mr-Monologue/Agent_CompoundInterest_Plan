"""Read-only, on-demand screening. A lead is neither an order nor a strategy change."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from investor_core.personal_advice import version_key
from investor_core.personal_brief import Json, current_quotes, load, money, unique
from investor_core.research_brief import default_start

LOCAL = ZoneInfo("Asia/Shanghai")


def _path(quote: Json, code: str, start: date, end: date) -> dict[str, Decimal]:
    source = quote.get("source")
    if (
        quote.get("code", code) != code
        or not isinstance(source, dict)
        or not isinstance(source.get("url"), str)
        or not source["url"].strip()
    ):
        raise ValueError("缺对应份额的净值来源")
    points: dict[str, Decimal] = {}
    for item in quote.get("observations", []):
        day = date.fromisoformat(item["date"])
        if not start <= day <= end:
            continue
        nav = Decimal(str(item["nav"]))
        if not nav.is_finite() or nav <= 0 or points.setdefault(day.isoformat(), nav) != nav:
            raise ValueError("同日净值冲突或无效")
    return dict(sorted(points.items()))


def _metrics(points: dict[str, Decimal]) -> Json:
    start, last = next(iter(points)), next(reversed(points))
    peak = peak_day = trough = start
    worst = Decimal(0)
    for day, value in points.items():
        if value > points[peak]:
            peak = day
        drawdown = value / points[peak] - 1
        if drawdown < worst:
            peak_day, trough, worst = peak, day, drawdown
    recovery = None
    if worst:
        # A monthly panel may start at a labelled origin, not a calendar string.
        after = list(points)[list(points).index(trough) + 1:]
        recovery = next((day for day in after if points[day] >= points[peak_day]), None)
    return {
        "change_pct": money((points[last] / points[start] - 1) * 100),
        "drawdown_pct": money(worst * 100),
        "peak_on": peak_day if worst else None,
        "trough_on": trough if worst else None,
        "recovered_on": recovery,
        "point_count": len(points),
    }


def _finding(points: dict[str, Decimal], comparison: dict[str, Decimal]) -> Json:
    left, right = _metrics(points), _metrics(comparison)
    edge = Decimal(left["change_pct"]) - Decimal(right["change_pct"])
    cushion = Decimal(left["drawdown_pct"]) - Decimal(right["drawdown_pct"])
    if cushion > 0 and edge < 0:
        clue = "回撤较浅, 但同期涨幅较低或跌幅较大。核查防守的代价"
    elif cushion < 0 and edge > 0:
        clue = "区间变化占优, 但回撤更深。核查承担的额外波动"
    elif cushion >= 0 and edge >= 0 and (cushion or edge):
        clue = "本窗口两项至少一项占优、另一项不差。换窗口并核查分红后再判断"
    elif cushion <= 0 and edge <= 0 and (cushion or edge):
        clue = "本窗口未见优势。核查持仓互补是否足以抵消代价"
    else:
        clue = "按显示精度两项相同。不能由此认定可替代"
    return {
        "candidate": left,
        "reference": right,
        "clue": clue,
        "change_gap_pp": money(edge),
        "drawdown_gap_pp": money(cushion),
    }


def discover(
    path: Path,
    end: date,
    start: date | None,
    extra: list[str],
    replay: Path | None,
    previous: Path | None,
    reference: str | None = None,
) -> Json:
    packet = load(path)
    snapshot = load(path.parent / packet["snapshot"])
    if date.fromisoformat(snapshot["asof"][:10]) > end:
        raise ValueError("Snapshot postdates the observation")
    held = {h["code"]: h for h in unique(snapshot["holdings"], "code")}
    pairs = list(packet.get("research_pairs", []))
    if reference:
        pairs.extend({"candidate": c, "reference": reference} for c in extra)
    codes = set(held).union(extra)
    for pair in pairs:
        if pair["reference"] not in held or pair["candidate"] == pair["reference"]:
            raise ValueError("Each comparison requires a distinct holding as reference")
        codes.add(pair["candidate"])
    if not codes or any(not re.fullmatch(r"[0-9]{6}", c) for c in codes):
        raise ValueError("Expected at least one valid share-class code")
    first = start or default_start(end)
    last = end - timedelta(days=max(0, end.weekday() - 4)) if not start else end
    if first >= last:
        raise ValueError("Observation needs two distinct endpoints")
    prior = load(previous) if previous else {}
    if prior and prior["end"] > end.isoformat():
        raise ValueError("Later observation cannot be the baseline")
    if replay:
        quotes = load(replay)["quotes"]
    else:

        def fetch(code: str) -> Json:
            try:
                return current_quotes(code, first, last, prior.get("quotes", {}))
            except (httpx.HTTPError, OSError, ValueError):
                return {"code": code, "error": "取数失败"}

        with ThreadPoolExecutor(max_workers=4) as pool:
            quotes = dict(zip(sorted(codes), pool.map(fetch, sorted(codes)), strict=True))

    window = [first.isoformat(), last.isoformat()]
    paths: dict[str, dict[str, Decimal]] = {}
    gaps: dict[str, str] = {}
    rows: Json = {}
    lines = [
        f"观察 {first} 至 {last}。快照 {snapshot['asof']}, 仅含可见持仓和指定观察池。",
        "WARNING 单源单位净值, 未复权。回撤只看已取得的收盘点, 不是个人收益或交易信号。",
    ]
    for code in sorted(codes):
        quote = quotes.get(code, {})
        label = "持仓" if code in held else "观察"
        if code in held and held[code].get("role"):
            label += " / " + held[code]["role"]
        try:
            points = _path(quote, code, first, last)
        except (InvalidOperation, KeyError, ValueError, TypeError, AttributeError):
            gaps[code] = "取数或来源缺失、数据冲突或格式无效"
            continue
        if "attempt_error" in quote:
            gaps[code] = "本次取数失败, 旧缓存仅供回读"
            continue
        if any(day not in points for day in window):
            gaps[code] = "缺约定端点, 已有区间 " + (
                f"{min(points)} 至 {max(points)}" if points else "未知"
            )
            continue
        paths[code] = points
        row = _metrics(points)
        rows[code] = {**row, "source": quote["source"], "scope": label}
        note = ""
        if row["trough_on"]:
            recovery = row["recovered_on"] or "区间内未见修复"
            note = f" ({row['peak_on']} 至 {row['trough_on']}, {recovery})"
        lines.append(
            f"{code} {label}: 净值变化 {row['change_pct']}%, "
            f"最大回撤 {row['drawdown_pct']}%{note}, {len(points)} 点。"
        )
    for code, row in rows.items():
        if paths[code][window[1]] >= paths[code][window[0]] and row["trough_on"]:
            lines.append(f"{code} 期末未跌, 但期间出现回撤。核查分红及同期基准, 避免只看终点。")
    leads: list[Json] = []
    known = {lead["id"] for lead in prior.get("discoveries", [])}
    seen: set[tuple[str, str]] = set()
    for pair in pairs:
        code, ref = pair["candidate"], pair["reference"]
        if (code, ref) in seen:
            continue
        seen.add((code, ref))
        if code not in paths or ref not in paths:
            continue
        if paths[code].keys() != paths[ref].keys() or len(paths[code]) < 3:
            gaps[code + "/" + ref] = "观测日期不一致或少于三点, 暂不比较路径"
            continue
        result = _finding(paths[code], paths[ref])
        fact = {
            "basis": "unit_nav_v1",
            "code": code,
            "reference": ref,
            "window": window,
            "paths": {
                c: {k: format(v.normalize(), "f") for k, v in paths[c].items()} for c in (code, ref)
            },
        }
        key = version_key(fact)
        message = (
            f"{code} 对照 {ref}: 区间净值变化差 {result['change_gap_pp']} 个百分点, "
            f"回撤差 {result['drawdown_gap_pp']} 个百分点 (正数较浅)。{result['clue']}。"
        )
        sources = [quotes[c]["source"]["url"] for c in (code, ref)]
        research = {
            "finding": message + "单源未复权 WARNING, 非买入依据。",
            "source": " / ".join(sources),
            "checked_at": datetime.now(LOCAL).isoformat(),
            "observation": fact,
            "observation_id": key,
        }
        state = "已见" if key in known else ("新证据" if previous else "首次观察")
        leads.append({"id": key, "state": state, "research": research, **result})
        lines.append(state + " / " + message)
    if not pairs:
        lines.append("未指定对照关系, 不推定可替代产品。")
    for code, reason in gaps.items():
        lines.append(code + " 待核: " + reason + "。")
    if rows:
        lines.append("来源: " + "; ".join(c + " " + r["source"]["url"] for c, r in rows.items()))
    return {
        "end": end.isoformat(),
        "window": window,
        "quotes": quotes,
        "screen": rows,
        "discoveries": leads,
        "gaps": gaps,
        "display_text": "\n".join(lines),
    }
