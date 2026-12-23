"""Read-only comparison port. The host owns MCP authentication and product entitlements."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from investor_core.personal_brief import Json
from investor_core.personal_discovery import LOCAL
from investor_core.shadow_quality import FIELDS, UNIVERSE, compare


class Session(Protocol):
    """Already authenticated by a protected host. Never serialize this session."""

    async def call_tool(self, name: str, arguments: Json) -> object: ...


@dataclass(frozen=True)
class Limits:
    calls: tuple[int, int, int]  # batch, day, month
    fen: tuple[int, int, int]
    ceiling: int | None  # contractual worst case per attempt
    retries: int = 1

    def __post_init__(self) -> None:
        if (
            any(type(x) is not int or x < 0 for x in (*self.calls, *self.fen))
            or len(self.calls) != 3
            or len(self.fen) != 3
            or not 0 <= self.retries <= 2
            or (self.ceiling is not None and (type(self.ceiling) is not int or self.ceiling < 0))
        ):
            raise ValueError("额度无效")


class Meter:
    """Reserve before dispatch. Unreceipted requests keep their upper bound."""

    def __init__(self, path: Path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS hits(day TEXT, count INTEGER)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS usage(day TEXT, cap INTEGER, "
                "cost INTEGER, failed INTEGER)"
            )

    def hits(self, day: str, count: int) -> None:
        if count:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("INSERT INTO hits VALUES (?,?)", (day, count))

    def reserve(self, day: str, policy: Limits, count: int, spent: int) -> int:
        cap = policy.ceiling
        if cap is None:
            raise ValueError("无法核实费用上限")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            totals = [(count, spent)]
            for prefix in (day, day[:7]):
                totals.append(
                    db.execute(
                        "SELECT COUNT(*),COALESCE(SUM(COALESCE(cost,cap)),0) FROM usage "
                        "WHERE day LIKE ?",
                        (prefix + "%",),
                    ).fetchone()
                )
            for i, (n, cost) in enumerate(totals):
                if n >= policy.calls[i] or cost + cap > policy.fen[i]:
                    raise ValueError("调用或费用已达上限")
            cursor = db.execute("INSERT INTO usage VALUES (?,?,NULL,NULL)", (day, cap))
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def finish(self, identifier: int, cost: int | None, failed: bool) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE usage SET cost=?,failed=? WHERE rowid=?", (cost, int(failed), identifier)
            )


class Wind:
    """Only sends fixed public identifiers and dates. No portfolio-shaped argument."""

    def __init__(
        self,
        meter: Meter,
        limits: Limits,
        *,
        session: Session | None = None,
        fixture: Json | None = None,
        cache_allowed: bool = False,
    ):
        self.meter = meter
        self.limits = limits
        self.session = session
        self.fixture = fixture or {"rows": []}
        self.cache_allowed = cache_allowed
        self.cache: dict[tuple[str, str], Json] = {}
        self.lock = asyncio.Lock()
        self.usage: Json = {}

    async def _call(self, code: str, start: date, end: date) -> Json:
        if self.session is None:
            return self.fixture
        # The runtime must bind this alias to an approved read-only tool and
        # normalize its structured result. No inferred Wind URL/auth scheme.
        alias = os.getenv("INVESTOR_WIND_READ_TOOL")
        if (
            not alias
            or os.getenv("CI")
            or os.getenv("GITHUB_ACTIONS")
            or os.getenv("INVESTOR_WIND_LICENSE") != "read-only"
        ):
            raise PermissionError
        reply = await self.session.call_tool(
            alias, {"code": code, "start": str(start), "end": str(end)}
        )
        data = getattr(reply, "structuredContent", None)
        if getattr(reply, "isError", False) or not isinstance(data, dict):
            raise ValueError
        return data

    async def check(
        self, codes: list[str], start: date, end: date, *, public: list[Json] | None = None
    ) -> Json:
        async with self.lock:
            return await self._check(codes, start, end, public or [])

    async def _check(self, codes: list[str], start: date, end: date, public: list[Json]) -> Json:
        now = datetime.now(LOCAL)
        if (
            start > end
            or end > now.date()
            or (end - start).days > 366
            or not set(codes) <= set(UNIVERSE)
        ):
            raise ValueError("仅允许公开抽查清单和已到日期")
        if self.session is not None and (
            os.getenv("CI")
            or os.getenv("GITHUB_ACTIONS")
            or not os.getenv("INVESTOR_WIND_READ_TOOL")
            or os.getenv("INVESTOR_WIND_LICENSE") != "read-only"
        ):
            raise ValueError("禁止真实调用")
        spent = 0
        stats: Json = {
            "mode": "MOCK" if self.session is None else "MCP",
            "calls": 0,
            "hits": len(codes) - len(set(codes)),
            "failed": 0,
            "cost_fen": None,
            "verified_fen": 0,
            "unpriced": 0,
        }
        self.usage = stats
        self.meter.hits(str(now.date()), stats["hits"])
        rows = []
        for code in dict.fromkeys(codes):
            cursor = start
            while cursor <= end and (code, str(cursor)) in self.cache:
                rows.extend(self.cache[code, str(cursor)]["rows"])
                stats["hits"] += 1
                self.meter.hits(str(now.date()), 1)
                cursor += timedelta(days=1)
            if cursor > end:
                continue
            for attempt in range(self.limits.retries + 1):
                identifier = self.meter.reserve(
                    str(datetime.now(LOCAL).date()), self.limits, stats["calls"], spent
                )
                stats["calls"] += 1
                cost = None
                failed = True
                retry = False
                try:
                    response = await asyncio.wait_for(self._call(code, cursor, end), timeout=15)
                    fee = response.get("cost_fen")
                    if type(fee) is int and fee >= 0:
                        cost = fee
                    clean = []
                    for item in response["rows"]:
                        if (
                            item["code"] != code
                            or item["field"] not in FIELDS
                            or not str(cursor) <= item["day"] <= str(end)
                        ):
                            continue
                        if item["basis"] not in {
                            "UNIT_NAV",
                            "PRICE_INDEX",
                            "ETF_PRICE_ONLY",
                            "TOTAL_RETURN",
                            "CNY",
                            "CN",
                            "STATUS",
                        }:
                            continue
                        point = {
                            k: item[k]
                            for k in ("code", "day", "field", "basis", "value", "known_at")
                        }
                        point["source"] = "Wind" if self.session else "模拟Wind"
                        if compare([point], now)["rejected"]:
                            continue
                        # Keep only normalized values; arbitrary provider text,
                        # auth metadata and payloads never enter the cache.
                        if not isinstance(point["value"], (int, float, bool, str)):
                            continue
                        if point["field"] in {
                            "channel",
                            "holdings",
                            "constituents",
                            "industry",
                            "calendar",
                            "buy",
                            "sell",
                        }:
                            point["normalized_digest"] = True

                            point["value"] = hashlib.sha256(
                                str(point["value"]).encode()
                            ).hexdigest()
                        clean.append(point)
                    rows.extend(clean)
                    if self.cache_allowed:
                        for day in {p["day"] for p in clean}:
                            self.cache[code, day] = {"rows": [p for p in clean if p["day"] == day]}
                    failed = False
                except (TimeoutError, ConnectionError):
                    retry = True
                except Exception:
                    pass
                finally:
                    self.meter.finish(identifier, cost, failed)
                    stats["failed"] += int(failed)
                    stats["unpriced"] += int(cost is None)
                    stats["verified_fen"] += cost or 0
                    spent += cost if cost is not None else int(self.limits.ceiling or 0)
                    if not stats["unpriced"]:
                        stats["cost_fen"] = stats["verified_fen"]
                    else:
                        stats["cost_fen"] = None
                if (
                    cost is not None
                    and self.limits.ceiling is not None
                    and cost > self.limits.ceiling
                ):
                    raise ValueError("回执费用超过核准上界")
                if not retry or attempt == self.limits.retries:
                    break
                await asyncio.sleep(0.05 * (attempt + 1))
        return {"usage": stats, "quality": compare(public + rows, now), "admissible": False}
