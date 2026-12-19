"""Narrow, on-request discovery using public listings. No account or strategy writes."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from html import unescape

import httpx

from investor_core.personal_brief import Json
from investor_core.personal_discovery import LOCAL
from investor_core.research_brief import INDEXES, PublicResearch
from investor_core.research_update_sources import parse

DIRECTORY = "https://fund.eastmoney.com/js/fundcode_search.js"
F10 = "https://fundf10.eastmoney.com/"


def families(raw: str) -> Json:
    entries = json.loads(raw.split("=", 1)[-1].strip().rstrip(";"))
    if not entries:
        raise ValueError("empty product directory")
    groups: Json = {}
    for code, _, name, kind, *_ in entries:
        match = re.fullmatch(r"(.+中证红利低波(?:动)?(?:ETF联接|指数))([A-Z])", name)
        if (
            match
            and kind == "指数型-股票"
            and re.fullmatch(r"\d{6}", code)
            and not re.search("美元|港币|QDII|增强|人民币以外", name)
        ):
            shares = groups.setdefault(match[1], {})
            if shares.setdefault(match[2], code) != code:
                raise ValueError("ambiguous share class")
    return {"listed": len(entries), "groups": groups}


def _text(raw: str) -> str:
    return " ".join(unescape(re.sub("<[^>]*>", " ", raw)).split())


def fees(raw: str, code: str) -> Json:
    if not re.search(r"<title>[^<]*\(" + re.escape(code) + r"\)", raw):
        raise ValueError("share class not verified")
    text = _text(raw)
    fields = {}
    for name in (
        "申购状态",
        "定投状态",
        "申购起点",
        "定投起点",
        "日累计申购限额",
        "管理费率",
        "托管费率",
        "销售服务费率",
        "购买手续费\uff1a",
    ):
        pattern = r"([\d.]+%(?:\s+[\d.]+%)?)" if name.endswith("\uff1a") else r"([^ \uff08]+)"
        match = re.search(
            ("交易状态 " if name == "申购状态" else "") + name + r"\s+" + pattern, text
        )
        fields[name] = match[1] if match else None
    if fields["申购状态"] is None:
        raise ValueError("unrecognized sales terms")
    return fields


def holdings(raw: str, code: str, period: str) -> list[Json]:
    for table in raw.split("<h4")[1:]:
        header = table.split("</h4>", 1)[0]
        if f"/{code}.html" not in header or period not in header:
            continue
        block = table.split("</tbody>")[0]
        if "股票代码" not in block or "占净值" not in block:
            break
        rows: list[Json] = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", block, re.S):
            cells = [_text(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if not cells:
                continue
            if (
                len(cells) < 6
                or cells[0] != str(len(rows) + 1)
                or not re.fullmatch(r"[\d.]+%", cells[-3])
            ):
                raise ValueError("holding columns changed")
            rows.append({"code": cells[1], "name": cells[2], "pct_nav": cells[-3][:-1]})
            if len(rows) == 10 and len({x["code"] for x in rows}) == 10:
                return rows
    raise ValueError("incomplete same-quarter holdings")


def collect(config: Json, end: date, client: PublicResearch) -> Json:
    if end != datetime.now(LOCAL).date():
        raise ValueError("非当日发现须用当时采集包回放, 不能倒用当前目录或渠道")
    start = date.fromisoformat(config["start"])
    period = date.fromisoformat(config["period"])
    errors: Json = {}
    listing: Json = {"groups": {}, "listed": None}
    try:
        raw, source = client.download(DIRECTORY)
        listing = {**families(raw), "source": source}
    except (ValueError, httpx.HTTPError, OSError) as exc:
        errors["directory"] = type(exc).__name__
    groups = listing["groups"].values()
    shares = {code for g in groups for code in g.values()}
    codes = set(config["held"]) | set(config["watch"]) | {g["A"] for g in groups if "A" in g}
    tasks = [(key, code) for code in sorted(codes) for key in ("nav", "div")]
    tasks.extend(("fees", code) for code in sorted(shares | codes))
    targets = {row["target"] for row in config["reports"].values() if row.get("target")}
    targets.update(config.get("targets", []))
    tasks.extend(
        ("top", code) for code in sorted((codes | targets) - {"000032", "040046", "016452"})
    )
    tasks.extend(("index", symbol) for symbol in INDEXES)
    result: Json = {"end": end.isoformat(), "listing": listing, "errors": errors}

    def fetch(task: tuple[str, str]) -> Json:
        key, code = task
        try:
            if key == "index":
                data = client.index(code, end - timedelta(days=16), end)
            elif key == "nav":
                data = client.fund(code, start, end)
            else:
                if key == "top":
                    raw, src = client.download(
                        F10 + "FundArchivesDatas.aspx",
                        {
                            "type": "jjcc",
                            "code": code,
                            "topline": "10",
                            "year": str(period.year),
                            "month": str(period.month),
                        },
                    )
                    return {
                        "source": src,
                        "period": str(period),
                        "rows": holdings(raw, code, str(period)),
                    }
                page = "fhsp" if key == "div" else "jjfl"
                raw, src = client.download(F10 + f"{page}_{code}.html")
                if key == "fees":
                    return {"source": src, "terms": fees(raw, code)}
                events = parse(raw.encode(), "channel_div", code)
                return {
                    "source": src,
                    "events": [e for e in events if str(start) < e["ex_date"] <= str(end)],
                }
            if not data.get("observations"):
                return {"error": data.get("error", "missing observations")}
            return data
        except httpx.HTTPStatusError as exc:
            return {"error": f"HTTP {exc.response.status_code}"}
        except (ValueError, KeyError, IndexError, OSError, ArithmeticError, httpx.HTTPError) as exc:
            return {"error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}

    with ThreadPoolExecutor(max_workers=6) as pool:
        for (key, code), data in zip(tasks, pool.map(fetch, tasks), strict=True):
            if "error" in data:
                errors[key + "/" + code] = data["error"]
            else:
                result.setdefault(key, {})[code] = data
    result["checked_at"] = datetime.now(LOCAL).isoformat()
    return result


def adjusted(nav: Json, div: Json) -> dict[str, Decimal]:
    """Reinvest on exact ex-dates. Reject unknown actions instead of interpolating."""
    cash: dict[str, Decimal] = {}
    for event in div["events"]:
        day, amount = event["ex_date"], Decimal(event["cash_per_unit"])
        if day in cash or amount <= 0:
            raise ValueError("duplicate or invalid dividend")
        cash[day] = amount
    factor = Decimal(1)
    points: dict[str, Decimal] = {}
    for row in sorted(nav["observations"], key=lambda r: r["date"]):
        day, price = row["date"], Decimal(row["nav"])
        if price <= 0 or not price.is_finite() or day in points:
            raise ValueError("invalid price or duplicate date")
        if day in cash:
            factor *= 1 + cash.pop(day) / price
        points[day] = price * factor
    if cash:
        raise ValueError("missing ex-date NAV")
    return points
