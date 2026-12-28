"""Independent checks. No replacement of the strategy's price series or decisions."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import httpx

from investor_core.personal_brief import Json
from investor_core.personal_discovery import LOCAL
from investor_core.research_brief import PublicResearch
from investor_core.satellite_radar import clock

FUNDS = ("022463", "014978", "000032", "002340", "040046", "001532", "007466")
PANEL = {
    "000300": "沪深300",
    "000510": "中证A500",
    "512800": "银行ETF",
    "510880": "红利ETF",
    "512480": "半导体ETF",
}
UNIVERSE = tuple(PANEL) + FUNDS
FIELDS = (
    "close",
    "amount",
    "nav",
    "distribution",
    "total_return",
    "buy",
    "sell",
    "limit",
    "channel",
    "industry",
    "constituents",
    "holdings",
    "calendar",
)
SSE = "https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml"


# Official annual notices. Weekends are handled separately by session checks.
SSE_NOTICES = {
    2026: SSE,
    2027: "https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml",
}
CLOSURES = {
    2026: ((1, 1, 3), (2, 15, 23), (4, 4, 6), (5, 1, 5), (6, 19, 21), (9, 25, 27), (10, 1, 7)),
    2027: ((1, 1, 3), (2, 5, 13), (4, 3, 5), (5, 1, 5), (6, 9, 9), (9, 15, 15), (10, 1, 7)),
}


def calendar(end: date) -> Json:
    return {
        "source": SSE_NOTICES.get(end.year),
        "holidays": [
            str(date(end.year, month, day))
            for month, first, last in CLOSURES.get(end.year, ())
            for day in range(first, last + 1)
        ],
    }


def compare(rows: list[Json], cut: datetime) -> Json:
    """Compare only like-for-like facts. Later revisions supersede their own source."""
    groups: dict[tuple[str, ...], dict[str, tuple[datetime, set[str]]]] = defaultdict(dict)
    rejected = 0
    for r in rows:
        try:
            code, field, day, basis, source = (
                r[k] for k in ("code", "field", "day", "basis", "source")
            )
            known = clock(r["known_at"])
            if (
                code not in UNIVERSE
                or field not in FIELDS
                or not source
                or not basis
                or known > cut
                or date.fromisoformat(day) > known.date()
                or r["value"] is None
            ):
                raise ValueError
            value = str(r["value"])
            if field in {"nav", "close", "amount", "distribution", "limit", "total_return"}:
                number = D(value)
                if (
                    not number.is_finite()
                    or number < 0
                    or (field in {"nav", "close", "total_return"} and not number)
                ):
                    raise ValueError
                value = str(number.normalize())
            elif not r.get("normalized_digest"):
                value = hashlib.sha256(value.encode()).hexdigest()
            group = groups[code, field, day, basis]
            if source not in group or known > group[source][0]:
                group[source] = (known, set())
            if known == group[source][0]:
                group[source][1].add(value)
        except (KeyError, ValueError, ArithmeticError, TypeError):
            rejected += 1
    checks = []
    for (code, field, day, basis), sources in sorted(groups.items()):
        values = set().union(*(v for _, v in sources.values()))
        status = "冲突" if len(values) > 1 else "单源警告" if len(sources) == 1 else "一致"
        checks.append(
            {
                "code": code,
                "field": field,
                "day": day,
                "basis": basis,
                "sources": sorted(sources),
                "known_at": max(k for k, _ in sources.values()).isoformat(),
                "status": status,
            }
        )
    missing = {}
    for code in UNIVERSE:
        required = (
            ("nav", "distribution", "total_return", "buy", "sell", "limit", "channel", "holdings")
            if code in FUNDS
            else ("close", "amount", "industry", "constituents")
        )
        covered = {
            c["field"]
            for c in checks
            if c["code"] == code and c["status"] != "冲突" and c["day"] == str(cut.date())
        }
        missing[code] = sorted(set(required) - covered)
    return {
        "checks": checks,
        "missing": missing,
        "rejected": rejected,
        "conflicts": sum(c["status"] == "冲突" for c in checks),
        "calendar": calendar(cut.date()),
    }


def public_checks(end: date, reader: PublicResearch | None = None) -> Json:
    """Fixed, non-personal public sample. Never emit the downloaded payload."""
    source = reader or PublicResearch()

    def read(code: str) -> list[Json]:
        rows: list[Json] = []

        def add(name: str, day: str, stamp: str, field: str, basis: str, value: Any) -> None:
            if day <= str(end):
                rows.append(
                    dict(
                        code=code,
                        source=name,
                        day=day,
                        known_at=stamp,
                        field=field,
                        basis=basis,
                        value=value,
                    )
                )

        if code in FUNDS:
            result = source.fund(code, end - timedelta(days=45), end)
            if result.get("observations"):
                point = result["observations"][-1]
                add(
                    "eastmoney",
                    point["date"],
                    result["sources"][0]["retrieved_at"],
                    "nav",
                    "UNIT_NAV",
                    point["nav"],
                )
            return rows
        basis = "ETF_PRICE_ONLY" if code.startswith("5") else "PRICE_INDEX"
        try:
            raw, info = source.download(
                "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
                {"symbol": "sh" + code, "scale": "240", "ma": "no", "datalen": "10"},
            )
            latest = max(
                (r for r in json.loads(raw) if r["day"] <= str(end)), key=lambda r: r["day"]
            )
            add("sina", latest["day"], info["retrieved_at"], "close", basis, latest["close"])
        except Exception:
            pass
        try:
            raw, info = source.download(
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                {
                    "secid": "1." + code,
                    "klt": "101",
                    "fqt": "0",
                    "beg": (end - timedelta(days=14)).strftime("%Y%m%d"),
                    "end": end.strftime("%Y%m%d"),
                    "lmt": "10",
                    "fields1": "f1,f2,f3,f4,f5,f6",
                    "fields2": "f51,f52,f53,f54,f55,f56,f57",
                },
            )
            data = json.loads(raw)["data"]
            if data["code"] == code:
                point = data["klines"][-1].split(",")
                add("eastmoney", point[0], info["retrieved_at"], "close", basis, point[2])
                add("eastmoney", point[0], info["retrieved_at"], "amount", "CNY", point[6])
        except Exception:
            pass
        return rows

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = [row for group in pool.map(read, UNIVERSE) for row in group]
    cut = datetime.now(LOCAL)
    return {"cutoff": cut.isoformat(), "public": rows, **compare(rows, cut)}


def supplement(feed: Any, packet: Json, end: date) -> None:
    """Fill panel turnover only at a matching close. Preserve both sources on conflicts."""
    proof = calendar(end)
    if proof["source"]:
        packet.update(holidays=proof["holidays"], calendar_basis=proof["source"])
    if datetime.now(LOCAL).hour < 15:
        return

    def read(code: str) -> None:
        path = packet["paths"][code]
        points = {x["day"]: x for x in path["rows"]}
        if str(end) in points and all(
            points[d].get("amount") is not None for d in sorted(points)[-10:]
        ):
            return
        fill_turnover_window(feed, code, points, end, path["conflicts"])
        if (
            str(end) in points
            and len(points) >= 10
            and all(points[d].get("amount") is not None for d in sorted(points)[-10:])
        ):
            path["rows"] = [points[d] for d in sorted(points)]
            return
        key = "eastmoney-" + code
        try:
            raw = feed.read(
                key,
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                {
                    "secid": "1." + code,
                    "klt": "101",
                    "fqt": "0",
                    "beg": (end - timedelta(days=14)).strftime("%Y%m%d"),
                    "end": end.strftime("%Y%m%d"),
                    "lmt": "10",
                    "fields1": "f1,f2,f3,f4,f5,f6",
                    "fields2": "f51,f52,f53,f54,f55,f56,f57",
                },
            )
            data = json.loads(raw)["data"]
            if data["code"] != code:
                raise ValueError
            for line in data["klines"]:
                fields = line.split(",")
                day = fields[0]
                price, amount = D(fields[2]), D(fields[6])
                if (
                    not price.is_finite()
                    or price <= 0
                    or not amount.is_finite()
                    or amount < 0
                    or date.fromisoformat(day) > end
                ):
                    continue
                prev = points.get(day)
                if prev and D(prev["price"]) != price:
                    path["conflicts"].append(day)
                elif not prev or prev.get("amount") is None:
                    points[day] = {
                        **(prev or {"day": day, "price": str(price), "source": key}),
                        "amount": str(amount),
                        "amount_source": key,
                        "known_at": feed.sources[key]["retrieved_at"],
                    }
            path["rows"] = [points[d] for d in sorted(points)]
        except Exception as exc:
            feed.errors[key] = type(exc).__name__

        if points.get(str(end), {}).get("amount") is not None:
            return
        # The day bar has volume only. Use the independently reported CNY
        # amount in the matching closing tick, checked against rounded 万元.
        symbol = "sh" + code
        key = "tencent-" + code
        try:
            data = json.loads(
                feed.read(
                    key,
                    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                    {"param": f"{symbol},day,,,20,"},
                )
            )["data"][symbol]
            tick = data["qt"][symbol]
            stamp = datetime.strptime(tick[30], "%Y%m%d%H%M%S").replace(tzinfo=LOCAL)
            price, volume, cny = map(D, tick[35].split("/"))
            bar = data["day"][-1]
            day = str(end)
            if (
                tick[2] != code
                or stamp.date() != end
                or stamp.hour < 15
                or stamp > clock(feed.sources[key]["retrieved_at"])
                or day != bar[0]
                or not (price == D(bar[2]) == D(tick[3]) > 0)
                or volume != D(bar[5])
                or not cny.is_finite()
                or cny < 0
                or abs(cny - D(tick[37]) * 10000) > 5000
            ):
                raise ValueError
            if day in points and D(points[day]["price"]) != price:
                path["conflicts"].append(day)
                return
            points[day] = {
                **points.get(day, {"day": day, "price": str(price), "source": key}),
                "amount": str(cny),
                "amount_source": key,
                "known_at": feed.sources[key]["retrieved_at"],
            }
            path["rows"] = [points[d] for d in sorted(points)]
        except Exception as exc:
            feed.errors[key] = type(exc).__name__

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(read, packet["paths"]))


def fill_turnover_window(
    feed: Any, code: str, points: dict[str, Json], end: date, conflicts: list[str]
) -> None:
    """Recover one complete window. Only an unavailable service permits another date range."""
    key = "sohu-" + code
    days = sorted(points)[-10:]
    start = end - timedelta(days=15)
    if (
        key in feed.sources
        or len(days) != 10
        or days[-1] != str(end)
        or days[0] < str(start)
        or conflicts
        or all(points[d].get("amount") is not None for d in days)
    ):
        return
    try:
        first = date.fromisoformat(days[0])
        # All alternatives must cover the same ten dates in one response.
        # Feed.read enforces the shared budget, including unsuccessful attempts.
        # Prefer a weekday boundary to a Sunday start. Keep the three-request
        # ceiling and validate the exact same ten sessions on every attempt.
        if start.weekday() == 6 and start + timedelta(days=1) < first:
            start += timedelta(days=1)
        for since in dict.fromkeys((start, first.replace(day=1), first)):
            try:
                raw = feed.read(
                    key,
                    "https://q.stock.sohu.com/hisHq",
                    {
                        "code": "cn_" + code,
                        "start": since.strftime("%Y%m%d"),
                        "end": end.strftime("%Y%m%d"),
                        "stat": "0",
                        "order": "D",
                        "period": "d",
                        "rt": "json",
                    },
                )
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 503 or "retry-after" in exc.response.headers:
                    return
        else:
            return
        (result,) = json.loads(raw)
        if result["code"] != "cn_" + code or result["status"] != 0:
            return
        stamp = feed.sources[key]["retrieved_at"]
        known = clock(stamp)
        if known.date() != end or known.hour < 15:
            return
        bars = {r[0]: r for r in result["hq"]}
        if len(bars) != len(result["hq"]) or sorted(bars)[-10:] != days:
            return
        changes = {}
        for day in days:
            bar = bars[day]
            price = D(bar[2])
            amount = D(bar[8]) * 10000
            if not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0:
                return
            prev = points[day]
            if price != D(prev["price"]) or (
                prev.get("amount") is not None and D(prev["amount"]) != amount
            ):
                conflicts.append(day)
                return
            if prev.get("amount") is None:
                changes[day] = {
                    **prev,
                    "amount": str(amount),
                    "amount_source": key,
                    "known_at": max(clock(prev["known_at"]), known).isoformat(),
                }
        points.update(changes)
    except (
        ArithmeticError,
        AttributeError,
        IndexError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        httpx.HTTPError,
    ):
        return
