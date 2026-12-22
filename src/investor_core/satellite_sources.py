"""Bounded reads of public instruments only. No portfolio or account arguments."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from threading import Lock
from typing import Protocol

import httpx

from investor_core.personal_advice import save_once, version_key
from investor_core.personal_brief import Json, load
from investor_core.personal_discovery import LOCAL
from investor_core.personal_scan import DIRECTORY, F10, _text, families, holdings
from investor_core.research_brief import PublicResearch

# Fixed measurement panel, not a recommendation list.
PANEL = {
    "510300": ("宽基", "沪深300"),
    "510500": ("宽基", "中证500"),
    "588000": ("宽基", "科创50"),
    "512800": ("行业", "银行"),
    "512880": ("行业", "证券"),
    "512010": ("行业", "医药"),
    "512660": ("行业", "军工"),
    "515070": ("主题", "人工智能"),
    "515790": ("主题", "光伏"),
    "512480": ("主题", "半导体"),
    "512890": ("风格", "红利低波"),
    "510880": ("风格", "红利"),
}
REFERENCE = "510300"


class Reader(Protocol):
    def download(self, url: str, params: dict[str, str] | None = None) -> tuple[str, Json]: ...


class Feed:
    """Cache only successful public responses. Refreshes cannot rewrite earlier evidence."""

    def __init__(self, root: Path, client: Reader | None = None, limit: int = 80):
        self.root = root
        self.client = client or PublicResearch()
        self.limit = limit
        self.lock = Lock()
        self.calls = 0
        self.hits = 0
        self.errors: Json = {}
        self.sources: Json = {}
        self.retained: Json = {}

    def read(self, key: str, url: str, params: dict[str, str] | None = None) -> str:
        now = datetime.now(LOCAL)
        path = self.root / "cache" / version_key({"url": url, "params": params})
        # Each resource has its own window; only missing/expired observations are fetched.
        slot = (
            now.strftime("%Y%m%d")
            if key.startswith(("profile", "top", "catalog"))
            else str(int(now.timestamp()) // 900)
        )
        dest = path / (slot + ".json")
        if dest.exists():
            record = load(dest)
            with self.lock:
                self.hits += 1
        else:
            with self.lock:
                if self.calls >= self.limit:
                    raise ValueError("请求额度用尽")
                self.calls += 1
            raw, source = self.client.download(url, params)
            record = save_once(dest, {"source": source, "raw": raw})
        self.sources[key] = record["source"]
        return str(record["raw"])

    def prices(self, code: str, end: date) -> Json:
        prices: dict[str, Json] = {}
        conflicts = []
        # Reuse verified earlier days only. New and overlapping rows are fetched to
        # catch revisions. Never substitute cached closes for a failed live request.
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("非法行情代码")
        base = self.root / "series" / code
        earlier = sorted(p for p in base.glob("*.json") if p.stem < str(end))
        start = end - timedelta(days=210)
        old = load(earlier[-1]) if earlier else {}
        if old.get("rows") and old["code"] == code and len(old["rows"]) >= 60:
            start = max(start, date.fromisoformat(old["rows"][-1]["day"]) - timedelta(days=14))
        for provider in ("sohu", "sina"):
            key = provider + "-" + code
            try:
                if provider == "sohu":
                    raw = self.read(
                        key,
                        "https://q.stock.sohu.com/hisHq",
                        {
                            "code": "cn_" + code,
                            "start": start.strftime("%Y%m%d"),
                            "end": end.strftime("%Y%m%d"),
                            "stat": "0",
                            "order": "D",
                            "period": "d",
                            "rt": "json",
                        },
                    )
                    (result,) = json.loads(raw)
                    if result["code"] != "cn_" + code or result["status"] != 0:
                        raise ValueError("证券代码不符")
                    rows = [(r[0], r[2], r[8]) for r in result["hq"]]
                else:
                    raw = self.read(
                        key,
                        "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
                        {
                            "symbol": ("sh" if code.startswith("5") else "sz") + code,
                            "scale": "240",
                            "ma": "no",
                            "datalen": "120",
                        },
                    )
                    rows = [(r["day"], r["close"], None) for r in json.loads(raw)]
                parsed: Json = {}
                for d, p, amount in rows:
                    observed = date.fromisoformat(d)
                    fetched = datetime.fromisoformat(self.sources[key]["retrieved_at"]).astimezone(
                        LOCAL
                    )
                    if observed > end or (observed == fetched.date() and fetched.hour < 15):
                        continue
                    if d in parsed or not D(p).is_finite() or D(p) <= 0:
                        raise ValueError("重复或无效行情")
                    value = D(amount) * 10000 if amount else None
                    if value is not None and (not value.is_finite() or value < 0):
                        raise ValueError("成交额无效")
                    parsed[d] = {
                        "day": d,
                        "price": str(p),
                        "amount": str(value) if value is not None else None,
                        "known_at": self.sources[key]["retrieved_at"],
                        "source": key,
                    }
                if not parsed:
                    raise ValueError("无日线")
                for day, row in parsed.items():
                    if day in prices and D(prices[day]["price"]) != D(row["price"]):
                        conflicts.append(day)
                    prices.setdefault(day, row)
            except (
                httpx.HTTPError,
                OSError,
                ValueError,
                ArithmeticError,
                TypeError,
                IndexError,
                KeyError,
            ) as exc:
                self.errors[key] = type(exc).__name__
        if prices and old.get("rows") and old["code"] == code:
            for r in old["rows"]:
                day = r["day"]
                if (
                    day < str(start)
                    and day >= str(end - timedelta(days=210))
                    and (day not in prices or D(prices[day]["price"]) == D(r["price"]))
                ):
                    prices[day] = r
                    self.retained[code] = earlier[-1].stem
        result = {
            "calendar": "CN",
            "currency": "CNY",
            "code": code,
            "rows": [prices[d] for d in sorted(prices)],
            "conflicts": sorted(conflicts),
        }

        if prices and not conflicts:
            save_once(base / (str(end) + ".json"), result)
        return result

    def profile(self, code: str) -> str:
        text = _text(self.read("profile-" + code, F10 + f"jbgk_{code}.html"))
        match = re.search(r"跟踪标的\s+([^◆]+?)\s+◆", text)
        if not match or f"({code})" not in text or "成立日期/规模" not in text:
            raise ValueError("无份额跟踪证据")
        target = match[1].strip()
        if "无" in target or "指数" not in target:
            raise ValueError("无跟踪标的")
        return target

    def basket(self, code: str, period: str) -> Json:
        raw = self.read(
            f"top-{code}-{period}",
            F10 + "FundArchivesDatas.aspx",
            {
                "type": "jjcc",
                "code": code,
                "topline": "10",
                "year": period[:4],
                "month": str(int(period[5:7])),
            },
        )
        return {r["code"]: r["pct_nav"] for r in holdings(raw, code, period)}

    def market(self, end: date) -> Json:
        with ThreadPoolExecutor(4) as pool:
            paths = dict(zip(PANEL, pool.map(lambda c: self.prices(c, end), PANEL), strict=True))
        return {
            "mode": "PUBLIC",
            "paths": paths,
            "sources": self.sources,
            "gaps": self.errors,
            "retained": self.retained,
            "basis": "ETF_PRICE_ONLY",
            "calendar_basis": "沪深 300 ETF 有报价的交易日, 未取得独立交易所日历",
            "reference": REFERENCE,
            "calendar": "CN",
            "currency": "CNY",
            "directions": {k: {"category": g, "name": name} for k, (g, name) in PANEL.items()},
        }

    def discover(self, packet: Json, leaders: list[str], end: date) -> None:
        packet["funds"] = []
        packet["directory"] = {}
        try:
            raw = self.read("catalog", DIRECTORY)
            entries = json.loads(raw.split("=", 1)[1].strip().rstrip(";"))
            listing = families(raw)
        except (httpx.HTTPError, OSError, ValueError, IndexError, KeyError, TypeError) as exc:
            self.errors["catalog"] = type(exc).__name__
            return
        periods = sorted(
            str(date(y, m, d))
            for y in range(end.year - 1, end.year + 1)
            for m, d in ((3, 31), (6, 30), (9, 30), (12, 31))
            if date(y, m, d) + timedelta(days=30) <= end
        )
        last, previous = periods[-1], periods[-2]
        shares = {
            c: n
            for c, _, n, k, *_ in entries
            if k == "指数型-股票"
            and re.fullmatch(r"(?:5[168]|15)[0-9]{4}", c)
            and "ETF" in n
            and "联接" not in n
        }
        packet["directory"] = {
            "total": len(entries),
            "listed_equity_etf": len(shares),
            "outside_equity_etf": len(entries) - len(shares),
            "low_vol_families": len(listing["groups"]),
            "known_at": self.sources["catalog"]["retrieved_at"],
            "bias": "现时目录有存续偏差",
            "period": last,
            "previous": previous,
            "counts": {},
        }
        for proxy in leaders:
            name = PANEL[proxy][1]
            matches = sorted(
                (c for c, n in shares.items() if name in n and c != proxy),
                key=lambda c: (not shares[c].startswith(name + "ETF"), c),
            )
            counts: Json = {
                "matched": len(matches),
                "other": len(shares) - len(matches),
                "budget_excluded": max(0, len(matches) - 4),
                "excluded": {},
            }
            packet["directory"]["counts"][proxy] = counts
            try:
                target = self.profile(proxy)
                basket = self.basket(proxy, last)
            except (ValueError, KeyError, IndexError, OSError, httpx.HTTPError) as exc:
                self.errors[proxy] = type(exc).__name__
                counts["excluded"]["方向映射或持仓缺失"] = min(4, len(matches))
                continue
            packet["directions"][proxy].update(target=target, basket=basket)
            for code in matches[:4]:
                try:
                    if self.profile(code) != target:
                        raise ValueError("跟踪标的不符")
                    current = self.basket(code, last)
                    prior = self.basket(code, previous)
                    path = self.prices(code, end)
                    if not path["rows"] or path["conflicts"]:
                        raise ValueError("报价缺失或冲突")
                    packet["paths"][code] = path
                    packet["funds"].append(
                        {
                            "code": code,
                            "name": shares[code],
                            "proxy": proxy,
                            "target": target,
                            "family": code,  # An index alone does not identify a product family.
                            "basket": current,
                            "previous": prior,
                            "known_at": max(
                                self.sources[k]["retrieved_at"]
                                for k in (
                                    "profile-" + code,
                                    "profile-" + proxy,
                                    f"top-{code}-{last}",
                                    f"top-{code}-{previous}",
                                    f"top-{proxy}-{last}",
                                )
                            ),
                            "period": last,
                            "active": True,
                            "venue": "ETF",
                            "terms": None,
                            "source": "profile-" + code,
                        }
                    )
                except (ValueError, KeyError, IndexError, OSError, httpx.HTTPError) as exc:
                    reason = str(exc)[:36] if isinstance(exc, ValueError) else type(exc).__name__
                    errors = counts["excluded"]
                    errors[reason] = errors.get(reason, 0) + 1
        packet["usage"] = {
            "requests": self.calls,
            "hits": self.hits,
            "limit": self.limit,
            "timeout_s": 15,
            "cost": "公开读取, 未购买数据",
            "historical_membership": False,
        }
