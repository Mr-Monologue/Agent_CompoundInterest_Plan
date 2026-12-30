"""Wind Alice 4.0 gateway. Public probes only, no automatic retries or data cache."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import httpx

from investor_core.personal_brief import Json
from investor_core.personal_discovery import LOCAL
from investor_core.shadow_quality import compare

ENDPOINT = "https://mcp.windalice.com/vserver_wind_tools/mcp/"
FUND_ENDPOINT = "https://mcp.windalice.com/vserver_fund_data/mcp/"
FUND_READS = {
    "etf_daily": "get_fund_kline",
    "unit_nav": "get_fund_performance",
    "nav_series": "get_fund_performance",
}
QUESTIONS = {
    "etf": "银行ETF 512800.SH 最近已收盘交易日的收盘价和成交额, 含日期、币种及单位",
    "nav": "公募基金 001532 最近已披露的单位净值和净值日期",
    "calendar": "上海证券交易所最近交易日和休市日的交易日历",
}
MAX_POINTS = 300
POINT_SCALE = 1_000_000
POINT_SCHEMA = 2
DAILY_SCHEMA = 3
PointValue = int | Decimal


def _units(value: object) -> int:
    """Convert exact decimal points to integer millionths; reject rounding."""
    if type(value) is int and 0 <= value <= MAX_POINTS:
        return value * POINT_SCALE
    if isinstance(value, Decimal) and value.is_finite() and 0 <= value <= MAX_POINTS:
        if value == 0:
            return 0
        if value >= Decimal("0.000001"):
            numerator, denominator = value.as_integer_ratio()
            scaled, remainder = divmod(numerator * POINT_SCALE, denominator)
            if not remainder:
                return scaled
    raise ValueError("积分精度或额度无效")


def _points(units: int) -> int | float:
    """JSON-compatible display only. All accounting operates on integer units."""
    return units // POINT_SCALE if units % POINT_SCALE == 0 else units / POINT_SCALE


def _now() -> datetime:
    return datetime.now(LOCAL)


class Points:
    """Preserve legacy grants. Daily budgets require explicit dated evidence."""

    def __init__(self, path: Path):
        if not path.is_absolute() or not path.is_file():
            raise ValueError("缺少积分账本")
        self.uri = path.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._upgrade(db)
            if version in (0, 1):
                # Old clients interpret writes as whole points. Keep only a read-only view.
                db.execute("ALTER TABLE attempts RENAME TO point_attempts")
                self._mark_schema(db)
            elif version not in (POINT_SCHEMA, DAILY_SCHEMA):
                raise ValueError("积分账本版本不支持")
            if version == DAILY_SCHEMA:
                self._day(db, _now())
            else:
                self._balance(db)

    @staticmethod
    def _upgrade(db: sqlite3.Connection) -> None:
        """Atomically preserve old whole-point grants, reservations and receipts."""
        columns = [("grant_limit", "points"), ("attempts", "reserved"), ("attempts", "actual")]
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_gift'"
        ).fetchone():
            columns.append(("daily_gift", "points"))
        for table, column in columns:
            if db.execute(
                f"SELECT 1 FROM {table} WHERE {column} IS NOT NULL AND "
                f"(typeof({column})!='integer' OR {column}<0 OR {column}>?)",
                (MAX_POINTS,),
            ).fetchone():
                raise ValueError("旧积分账本含非整数或异常金额")
            db.execute(f"UPDATE {table} SET {column}={column}*?", (POINT_SCALE,))

    @staticmethod
    def _mark_schema(db: sqlite3.Connection) -> None:
        db.execute("CREATE VIEW attempts AS SELECT * FROM point_attempts")
        db.execute(f"PRAGMA user_version={POINT_SCHEMA}")

    @classmethod
    def create(cls, path: Path, available: PointValue) -> Points:
        if not path.is_absolute():
            raise ValueError("不可用的积分额度")
        units = _units(available)
        path.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE grant_limit(points INTEGER NOT NULL)")
            db.execute("INSERT INTO grant_limit VALUES (?)", (units,))
            db.execute(
                "CREATE TABLE point_attempts(id TEXT PRIMARY KEY, probe TEXT, started TEXT, "
                "reserved INTEGER NOT NULL, actual INTEGER, ok INTEGER, receipt TEXT UNIQUE)"
            )
            cls._mark_schema(db)
        return cls(path)

    @staticmethod
    def _balance(db: sqlite3.Connection) -> tuple[int, int, int]:
        (limit,) = db.execute("SELECT points FROM grant_limit").fetchall()
        ceiling = limit[0]
        used, held, pending = db.execute(
            "SELECT COALESCE(SUM(actual),0), "
            "COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved END),0), "
            "COUNT(*) - COUNT(actual) FROM attempts"
        ).fetchone()
        if (
            type(ceiling) is not int
            or not 0 <= ceiling <= MAX_POINTS * POINT_SCALE
            or not 0 <= used + held <= ceiling
            or db.execute(
                "SELECT 1 FROM attempts WHERE typeof(reserved)!='integer' "
                "OR reserved NOT BETWEEN 1 AND ? OR (actual IS NOT NULL AND "
                "(typeof(actual)!='integer' OR actual NOT BETWEEN 0 AND reserved))",
                (ceiling,),
            ).fetchone()
        ):
            raise ValueError("积分账本异常")
        return ceiling - used - held, held, pending

    @staticmethod
    def _daily(db: sqlite3.Connection) -> bool:
        return bool(db.execute("PRAGMA user_version").fetchone()[0] == DAILY_SCHEMA)

    @staticmethod
    def _day(db: sqlite3.Connection, now: datetime) -> tuple[int, dict[str, int]]:
        today = now.astimezone(LOCAL).date().isoformat()
        row = db.execute(
            "SELECT points,observed,expires,rates,evidence FROM wind_grants WHERE day=?", (today,)
        ).fetchone()
        if not row:
            return 0, {}
        total, observed, expires, encoded, evidence = row
        rates = json.loads(encoded)
        if (
            type(total) is not int
            or not 0 < total <= MAX_POINTS * POINT_SCALE
            or not re.fullmatch("[a-f0-9]{64}", evidence)
            or not isinstance(rates, dict)
            or not rates
            or not rates.keys() <= FUND_READS.keys()
            or any(type(n) is not int or not 0 < n <= total for n in rates.values())
            or observed[:10] != today
            or expires[:10] != today
        ):
            raise ValueError("当日赠分或计费凭证异常")
        if not datetime.fromisoformat(observed) <= now < datetime.fromisoformat(expires):
            return 0, {}
        left = total
        for probe, bound, actual, ok in db.execute(
            "SELECT probe,reserved,actual,ok FROM attempts WHERE substr(started,1,10)=?", (today,)
        ):
            if (
                probe not in rates
                or bound != rates[probe]
                or (actual is not None and (type(actual) is not int or not 0 <= actual <= bound))
            ):
                raise ValueError("预留或核销异常")
            if ok != 1:
                return 0, {}
            left -= bound if actual is None else actual
        if left < 0:
            raise ValueError("当日积分异常")
        return left, rates

    def authorize_day(
        self,
        points: PointValue,
        observed: datetime,
        expires: datetime,
        ceilings: dict[str, PointValue],
        evidence: str,
    ) -> None:
        """Trusted host only: verified free balance and per-tool maxima, never estimated prices.

        The digest identifies the host's reviewed tariff and entitlement record.
        Switch explicitly on a fresh Shanghai day. Never rewrite existing attempts.
        """
        total = _units(points)
        if (
            not total
            or not ceilings
            or not ceilings.keys() <= FUND_READS.keys()
            or not re.fullmatch("[0-9a-f]{64}", evidence)
            or observed.utcoffset() is None
            or expires.utcoffset() is None
        ):
            raise ValueError("缺少已核实赠分及单次计费上界")
        rates = {k: _units(v) for k, v in ceilings.items()}
        if any(not 0 < n <= total for n in rates.values()):
            raise ValueError("单次积分上限无效")
        observed, expires = observed.astimezone(LOCAL), expires.astimezone(LOCAL)
        today = observed.date().isoformat()
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = _now()
            if (
                observed.date() != expires.date()
                or not observed <= now < expires
                or db.execute(
                    "SELECT 1 FROM attempts WHERE substr(started,1,10)>=?", (today,)
                ).fetchone()
            ):
                raise ValueError("非新赠分日或当日已有请求")
            if not self._daily(db):
                self._balance(db)
                db.execute(
                    "CREATE TABLE wind_grants(day TEXT PRIMARY KEY,points INTEGER,"
                    "observed TEXT,expires TEXT,rates TEXT,evidence TEXT UNIQUE)"
                )
                db.execute(f"PRAGMA user_version={DAILY_SCHEMA}")
            if db.execute(
                "SELECT 1 FROM wind_grants WHERE day>=? OR evidence=?", (today, evidence)
            ).fetchone():
                raise ValueError("重复或逆序的当日证据")
            db.execute(
                "INSERT INTO wind_grants VALUES (?,?,?,?,?,?)",
                (
                    today,
                    total,
                    observed.isoformat(),
                    expires.isoformat(),
                    json.dumps(rates, sort_keys=True),
                    evidence,
                ),
            )

    def status(self) -> Json:
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("BEGIN")
            daily = self._daily(db)
            now = _now()
            if daily:
                remaining, _ = self._day(db, now)
                held, pending = db.execute(
                    "SELECT COALESCE(SUM(reserved),0),COUNT(*) FROM attempts WHERE actual IS NULL"
                ).fetchone()
            else:
                remaining, held, pending = self._balance(db)
            calls, failed, actual = db.execute(
                "SELECT COUNT(*), COUNT(CASE WHEN ok=0 THEN 1 END), COALESCE(SUM(actual),0) "
                "FROM attempts"
            ).fetchone()
            return dict(
                calls=calls,
                failed=failed,
                verified=_points(actual),
                held=_points(held),
                pending=pending,
                available=_points(remaining),
                gift_limit=_points(remaining)
                if daily
                else 0
                if pending
                else _points(min(remaining, self._gift(db, now))),
                spent=None if pending else _points(actual),
            )

    def pending(self) -> Json | None:
        rows = self.outstanding()
        return rows[0] if rows else None

    def outstanding(self) -> list[Json]:
        """Only expose the reservation metadata needed to match a billing receipt."""
        with closing(sqlite3.connect(self.uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT id, probe AS operation, started, reserved, ok FROM point_attempts "
                "WHERE actual IS NULL ORDER BY started,point_attempts.rowid"
            ).fetchall()
            if len(rows) > 1 and not self._daily(db):
                raise ValueError("积分账本异常")
            return [{**dict(row), "reserved": _points(row["reserved"])} for row in rows]

    @staticmethod
    def _settlements(db: sqlite3.Connection) -> None:
        db.execute(
            "CREATE TABLE IF NOT EXISTS settlements "
            "(attempt TEXT PRIMARY KEY, settled TEXT NOT NULL)"
        )

    def observe_gift(self, points: PointValue, observed: datetime, expires: datetime) -> None:
        """Record verified daily gift evidence without increasing the project budget."""
        units = _units(points)
        if (
            not isinstance(observed, datetime)
            or observed.utcoffset() is None
            or not isinstance(expires, datetime)
            or expires.utcoffset() is None
        ):
            raise ValueError("赠分证据不完整")
        observed, expires = observed.astimezone(LOCAL), expires.astimezone(LOCAL)
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = _now()
            if (
                self._daily(db)
                or self._balance(db)[2]
                or not observed <= now < expires
                or observed.date() != expires.date()
            ):
                raise ValueError("赠分日期无效或仍有待核销请求")
            db.execute(
                "CREATE TABLE IF NOT EXISTS daily_gift "
                "(observed TEXT PRIMARY KEY, expires TEXT, points INTEGER, used TEXT)"
            )
            self._settlements(db)
            latest = db.execute(
                "SELECT MAX(t) FROM (SELECT observed AS t FROM daily_gift "
                "UNION ALL SELECT started FROM attempts UNION ALL SELECT settled FROM settlements)"
            ).fetchone()[0]
            if latest and observed <= datetime.fromisoformat(latest):
                raise ValueError("需要更新的赠分证据")
            db.execute(
                "INSERT INTO daily_gift VALUES (?,?,?,NULL)",
                (observed.isoformat(), expires.isoformat(), units),
            )

    @staticmethod
    def _gift(db: sqlite3.Connection, now: datetime) -> int:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_gift'"
        ).fetchone():
            return 0
        row = db.execute(
            "SELECT observed, expires, points, used FROM daily_gift ORDER BY observed DESC LIMIT 1"
        ).fetchone()
        if (
            not row
            or row[3] is not None
            or not datetime.fromisoformat(row[0]) <= now < datetime.fromisoformat(row[1])
        ):
            return 0
        return int(row[2])

    def reserve(self, probe: str, bound: PointValue | None, *, live: bool = False) -> str:
        units = _units(bound)
        if probe not in (*QUESTIONS, *FUND_READS, "price") or units <= 0:
            raise ValueError("未核实工具或单次积分上限")
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = _now().astimezone(LOCAL)
            identifier = uuid.uuid4().hex
            daily = self._daily(db)
            if daily:
                available, rates = self._day(db, now)
                if not live or units != rates.get(probe) or units > available:
                    raise ValueError("未核实本次上界、赠分不足或当日已停止")
            else:
                available, _, pending = self._balance(db)
                if pending or units > available:
                    raise ValueError("积分待核对或额度不足")
            if live and not daily:
                if units > self._gift(db, now):
                    raise ValueError("缺少当日可用赠分或需更新共享余额")
                db.execute(
                    "UPDATE daily_gift SET used=? WHERE observed="
                    "(SELECT MAX(observed) FROM daily_gift)",
                    (identifier,),
                )
            db.execute(
                "INSERT INTO point_attempts VALUES (?,?,?,?,NULL,NULL,NULL)",
                (identifier, probe, now.isoformat(), units),
            )
            return identifier

    def begin_read(
        self, operation: str, args: Json, bound: PointValue | None, server_metered: bool
    ) -> str:
        """For explicitly authorized fund reads, log the attempt without reserving points."""
        if not server_metered:
            return self.reserve(operation, bound, live=True)
        if operation not in FUND_READS or bound is not None or server_metered is not True:
            raise ValueError("服务端计量只适用于无本地预留的只读基金请求")
        identifier = "read-" + uuid.uuid4().hex
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS server_reads("
                "id TEXT PRIMARY KEY, probe TEXT, started TEXT, request_digest TEXT, "
                "ok INTEGER, actual INTEGER, receipt TEXT UNIQUE)"
            )
            db.execute(
                "INSERT INTO server_reads VALUES(?,?,?,?,NULL,NULL,NULL)",
                (
                    identifier,
                    operation,
                    _now().isoformat(),
                    hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest(),
                ),
            )
        return identifier

    def server_status(self) -> Json:
        """Separate server-metered calls from the legacy reservation balance."""
        with closing(sqlite3.connect(self.uri, uri=True)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='server_reads'"
            ).fetchone():
                return dict(calls=0, failed=0, pending=0, spent=None)
            calls, failed, pending, total = db.execute(
                "SELECT COUNT(*),COUNT(CASE WHEN ok=0 THEN 1 END),"
                "COUNT(*)-COUNT(actual),SUM(actual) FROM server_reads"
            ).fetchone()
            return dict(
                calls=calls,
                failed=failed,
                pending=pending,
                spent=None if pending or total is None else _points(total),
            )

    def check_result(self, result: Json, *, server_metered: bool = False) -> None:
        """In daily mode even a transport-successful denial must stop the batch."""
        with closing(sqlite3.connect(self.uri, uri=True)) as db:
            if not server_metered and not self._daily(db):
                return
        try:
            (part,) = result["content"]
            doc = json.loads(part["text"])
            data = doc["data"]
            if (
                part["type"] != "text"
                or doc.get("error")
                or not isinstance(data, dict)
                or data.get("error")
                or not (data.get("rows") or data.get("data"))
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("Wind 拒绝请求或回执不完整, 当日停止") from None

    def finish(self, identifier: str, ok: bool) -> None:
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            if (
                db.execute(
                    "UPDATE server_reads SET ok=? WHERE id=? AND ok IS NULL"
                    if identifier.startswith("read-")
                    else "UPDATE point_attempts SET ok=? WHERE id=? AND ok IS NULL",
                    (int(ok), identifier),
                ).rowcount
                != 1
            ):
                raise ValueError("请求状态异常")

    def reconcile(
        self,
        identifier: str,
        actual: PointValue,
        receipt_digest: str,
        *,
        charged_at: datetime | None = None,
    ) -> None:
        """Use only a matched billing receipt, never the tool payload or balance guess."""
        units = _units(actual)
        if len(receipt_digest) != 64 or not set(receipt_digest) <= set("0123456789abcdef"):
            raise ValueError("回执无效")
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            settled = _now()
            server = identifier.startswith("read-")
            has_server = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='server_reads'"
            ).fetchone()
            if server and not has_server:
                raise ValueError("无此服务端请求")
            if (
                has_server
                and db.execute(
                    "SELECT 1 FROM server_reads WHERE receipt=? UNION ALL "
                    "SELECT 1 FROM attempts WHERE receipt=?",
                    (receipt_digest, receipt_digest),
                ).fetchone()
            ):
                raise sqlite3.IntegrityError("重复积分回执")
            if charged_at is not None:
                row = db.execute(
                    "SELECT started FROM server_reads WHERE id=?"
                    if server
                    else "SELECT started FROM attempts WHERE id=?",
                    (identifier,),
                ).fetchone()
                if (
                    not row
                    or not isinstance(charged_at, datetime)
                    or charged_at.utcoffset() is None
                    or not (datetime.fromisoformat(row[0]) <= charged_at <= settled)
                ):
                    raise ValueError("账单时间无效")
                settled = charged_at.astimezone(LOCAL)
            if server:
                if (
                    db.execute(
                        "UPDATE server_reads SET actual=?, receipt=? WHERE id=? AND actual IS NULL "
                        "AND ok IS NOT NULL",
                        (units, receipt_digest, identifier),
                    ).rowcount
                    != 1
                ):
                    raise ValueError("服务端请求未完成或已核销")
                self._settlements(db)
                db.execute(
                    "INSERT INTO settlements VALUES (?,?)", (identifier, settled.isoformat())
                )
                return
            if (
                db.execute(
                    "UPDATE point_attempts SET actual=?, receipt=? WHERE id=? AND actual IS NULL "
                    "AND ok IS NOT NULL AND reserved>=?",
                    (units, receipt_digest, identifier, units),
                ).rowcount
                != 1
            ):
                raise ValueError("回执超出预留或已核销")
            self._settlements(db)
            db.execute("INSERT INTO settlements VALUES (?,?)", (identifier, settled.isoformat()))
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_gift'"
            ).fetchone():
                db.execute("UPDATE daily_gift SET used=? WHERE used IS NULL", (identifier,))


def _lines(response: httpx.Response) -> Iterator[str]:
    size = 0
    partial = b""
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > 2_000_000:
            raise ValueError("响应超限")
        *lines, partial = (partial + chunk).split(b"\n")
        for line in lines:
            yield line.rstrip(b"\r").decode("utf-8")
    if partial:
        yield partial.decode("utf-8")


def _result(response: httpx.Response, identifier: str) -> Json:
    if response.status_code != 200:
        raise ValueError("Wind HTTP 请求失败")
    stream = "text/event-stream" in response.headers.get("content-type", "")
    lines: list[str] = []
    for line in _lines(response):
        if not stream:
            lines.append(line)
        elif line.startswith("data:"):
            lines.append(line[5:].lstrip())
        elif not line and lines:
            data = json.loads("\n".join(lines))
            if data.get("id") == identifier:
                break
            lines.clear()
    message = json.loads("\n".join(lines))
    result = message.get("result")
    if (
        message.get("jsonrpc") != "2.0"
        or message.get("id") != identifier
        or "error" in message
        or not isinstance(result, dict)
        or result.get("isError", False)
    ):
        raise ValueError("Wind 回执不匹配或工具受限")
    return result


def _credential() -> str:
    key = os.getenv("WIND_API_KEY")
    if (
        not key
        or not re.fullmatch(r"[!-~]+", key)
        or os.getenv("CI")
        or os.getenv("GITHUB_ACTIONS")
    ):
        raise PermissionError("Wind 凭据或运行环境不符")
    return key


def _request(payload: Json, key: str) -> Json:
    # Preserve the host's HTTPS proxy for domain-limited Vault substitution.
    identifier = payload["id"]
    # Only the two documented native reads use the domain endpoint.
    native = payload["params"].get("name") in FUND_READS.values()
    try:
        with (
            httpx.Client(follow_redirects=False, timeout=15) as client,
            client.stream(
                "POST",
                FUND_ENDPOINT if native else ENDPOINT,
                json=payload,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Accept": "application/json, text/event-stream",
                    "User-Agent": "ValueDCA/1.0 Wind-MCP/4.0.0",
                },
            ) as response,
        ):
            result = _result(response, identifier)
            if key in json.dumps(result, ensure_ascii=False):
                raise ValueError
            return result
    except Exception:
        pass
    raise ValueError("Wind 请求失败或回执不可验证")


def capabilities() -> dict[str, bool]:
    """List only gateway capabilities. No tools/call and no raw server text in output."""
    payload = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "tools/list", "params": {}}
    result = _request(payload, _credential())
    tools = result.get("tools")
    if not isinstance(tools, list):
        raise ValueError("无法核实工具目录")
    return {
        name: any(isinstance(t, dict) and t.get("name") == name for t in tools)
        for name in ("market_search_tools", "market_call_tool")
    }


def probe(
    ledger: Points,
    operation: str,
    *,
    verified_bound: PointValue | None = None,
    day: date | None = None,
    start: date | None = None,
    fund: str = "001532",
    server_metered: bool = False,
) -> Json:
    """Run one approved read without any purchase or retry."""
    if fund != "001532" and (fund not in WEEKLY_CODES or operation != "nav_series"):
        raise ValueError("未登记的定投净值请求")
    key = _credential()
    binding = os.getenv("INVESTOR_WIND_LEDGER")
    if (
        os.getenv("INVESTOR_WIND_LICENSE") != "read-only"
        or os.getenv("INVESTOR_WIND_PLAN") != "free-only"
        or not binding
        or not Path(binding).is_absolute()
        or Points(Path(binding)).uri != ledger.uri
    ):
        raise PermissionError("未确认免费只读权限或积分账本")
    if start is not None and operation != "nav_series":
        raise ValueError("仅净值序列支持起始日")
    if operation not in FUND_READS and day is not None:
        raise ValueError("此项不支持指定日期")
    args: Json
    if operation in FUND_READS:
        if operation == "nav_series":
            now = _now()
            if (
                type(start) is not date
                or type(day) is not date
                or not (0 if fund in WEEKLY_CODES else 1) <= (day - start).days <= 6
                or day > now.date()
                or (day == now.date() and now.hour < 15)
            ):
                raise ValueError("净值窗口须已收盘且不超过七个自然日")
        elif type(day) is not date or day >= datetime.now(LOCAL).date():
            raise ValueError("仅允许指定已结束的自然日")
        name = FUND_READS[operation]
        if operation == "nav_series" and start is not None and day is not None:
            args = {
                "question": (
                    f"请按交易日返回{fund}.OF从{_cn_day(start)}至{_cn_day(day)}逐日历史单位净值时间序列,"
                    "日期作行,列为基金代码、净值日期、单位净值(元/份),每个净值日独立一行。"
                    "不要最新快照、成立日期或累计净值。"
                )
            }
        elif operation == "etf_daily":
            # Fund K-lines default to forward adjustment and include suspended days.
            args = dict(
                windcode="512800.SH",
                begin_date=str(day),
                end_date=str(day),
                period="10",
                count=1,
                aftype="2",
                issusp="0",
            )
        else:
            args = {"question": f"基金001532在{day}的单位净值, 仅列代码、净值日期、单位净值及单位"}
    elif operation == "price":
        name = "market_call_tool"
        args = {
            "toolName": "securities_get_price",
            "arguments": '{"windCodes":["512800.SH"]}',
        }
    elif operation in QUESTIONS:
        name = "market_search_tools"
        args = {"question": QUESTIONS[operation], "topK": 1}
    else:
        raise ValueError("不支持的抽查")
    identifier = ledger.begin_read(operation, args, verified_bound, server_metered)
    payload = {
        "jsonrpc": "2.0",
        "id": identifier,
        "method": "tools/call",
        "params": {"name": name, "arguments": args, "_meta": {"clientVersion": "4.0.0"}},
    }
    ok = False
    try:
        result = _request(payload, key)
        ledger.check_result(result, server_metered=server_metered)
        ok = True
        return result
    finally:
        ledger.finish(identifier, ok)


def _daily_values(result: Json, day: date, symbol: str = "512800.SH") -> tuple[str, str | None]:
    """Parse a single ETF day bound to the request by the MCP response ID."""
    try:
        (part,) = result["content"]
        if part["type"] != "text":
            raise ValueError
        document = json.loads(part["text"])
        if document.get("error"):
            raise ValueError
        table = document["data"]
        names = [col["name"].upper() for col in table["columns"]]
        (values,) = table["rows"]
        if len(set(names)) != len(names) or not isinstance(values, list):
            raise ValueError
        row = dict(zip(names, values, strict=True))
        if any(
            value not in (symbol, symbol[:6])
            for container in (document, table, row)
            for key, value in container.items()
            if key.upper() in ("WINDCODE", "WIND_CODE", "CODE", "SYMBOL")
        ):
            raise ValueError
        if not re.fullmatch(
            day.isoformat() + r"(?:[ T]00:00:00(?:\.0+)?(?:\+08:00)?)?", row["TIME"]
        ):
            raise ValueError

        def positive(field: str) -> Decimal:
            value = str(row[field])
            if not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,10})?", value):
                raise ValueError
            number = Decimal(value)
            if number <= 0:
                raise ValueError
            return number

        low, high = positive("LOW"), positive("HIGH")
        close, average = positive("MATCH"), positive("AVPRICE")
        if not all(low <= v <= high for v in (close, positive("OPEN"), average)):
            raise ValueError
        turnover, volume = positive("TURNOVER"), positive("VOLUME")
        # AVPRICE is displayed with provider-specific rounding precision.
        precision = Decimal(1).scaleb(int(average.as_tuple().exponent))
        if abs(turnover / volume - average) > precision / 2:
            raise ValueError
        declarations = [
            value
            for container in (document, table)
            for key, value in container.items()
            if key.lower() == "unit" and value is not None
        ]
        units = [
            value
            for entry in declarations
            if isinstance(entry, dict)
            for field, value in entry.items()
            if field.upper() in ("TURNOVER", "TURNOVER 单位\uff1a")
        ]
        units.extend(
            col["unit"]
            for col in table["columns"]
            if col["name"].upper() == "TURNOVER" and "unit" in col
        )
        confirmed = (
            bool(units)
            and all(isinstance(entry, dict) for entry in declarations)
            and all(unit in ("元", "人民币元", "CNY") for unit in units)
        )
        return str(close), str(turnover) if confirmed else None
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Wind 日线结构、日期或数值无法核实") from None


def check_etf_day(
    ledger: Points, day: date, public: list[Json], *, verified_bound: PointValue | None = None
) -> Json:
    """One on-demand in-memory comparison. Never archive or replace a decision."""
    result = probe(ledger, "etf_daily", day=day, verified_bound=verified_bound)
    now = _now()
    close, amount = _daily_values(result, day)
    rows = [
        r
        for r in public
        if r.get("code") == "512800"
        and r.get("day") == str(day)
        and r.get("source") in ("sina", "eastmoney", "sohu")
        and (r.get("field"), r.get("basis")) in (("close", "ETF_PRICE_ONLY"), ("amount", "CNY"))
    ]
    for field, basis, value in (("close", "ETF_PRICE_ONLY", close), ("amount", "CNY", amount)):
        if value is not None:
            rows.append(
                dict(
                    code="512800",
                    day=str(day),
                    source="Wind",
                    field=field,
                    basis=basis,
                    value=value,
                    known_at=now.isoformat(),
                )
            )
    review = compare(rows, now)
    return dict(
        code="512800",
        day=str(day),
        known_at=now.isoformat(),
        close=close,
        amount_cny=amount,
        checks=review["checks"],
        rejected=review["rejected"],
        conflicts=review["conflicts"],
    )


def _unit_nav(result: Json, day: date) -> str:
    """Allowlist one dated, explicitly denominated NAV. Never expose provider text."""
    try:
        (part,) = result["content"]
        if part["type"] != "text":
            raise ValueError
        document = json.loads(part["text"], parse_float=Decimal)
        envelope = document["data"]
        (table,) = envelope["data"]
        (row,) = table["rows"]
        return _nav_row(document, envelope, table, row, day)
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise ValueError("单位净值标的、日期、数值或单位无法核实") from None


def _nav_row(
    document: Json, envelope: Json, table: Json, row: list[object], day: date, fund: str = "001532"
) -> str:
    if not isinstance(row, list):
        raise ValueError
    columns = table["columns"]
    names = [col["name"].strip().upper() for col in columns]
    if len(set(names)) != len(names):
        raise ValueError
    values = dict(zip(names, row, strict=True))
    codes = {"WIND代码", "基金代码", "证券代码", "代码", "WINDCODE", "WIND_CODE", "CODE", "SYMBOL"}
    days = {"净值日期", "净值日", "日期", "交易日期", "NAV_DATE", "TRADE_DT", "DATE", "TIME"}
    fields = {"单位净值", "基金单位净值", "NAV", "UNIT_NAV", "F_NAV_UNIT"}
    (nav,) = fields.intersection(values)
    (stamp,) = days.intersection(values)
    if not codes.intersection(values):
        raise ValueError
    for container in (document, envelope, table, values):
        if container.get("error") or any(
            v not in (fund, fund + ".OF") for k, v in container.items() if k.upper() in codes
        ):
            raise ValueError
    if not re.fullmatch(
        rf"(?:{day.isoformat()}|{day:%Y%m%d})(?:[ T]00:00:00(?:\.0+)?)?", str(values[stamp])
    ):
        raise ValueError
    unit = columns[names.index(nav)].get("unit")
    accepted = ("元", "人民币元", "元/份", "CNY")
    if unit not in accepted:
        raise ValueError
    for container in (document, envelope, table):
        extra = container.get("unit")
        if extra is not None and (
            not isinstance(extra, dict)
            or any(u not in accepted for k, u in extra.items() if k.upper() in fields)
        ):
            raise ValueError
    number = str(values[nav])
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,10})?", number) or Decimal(number) <= 0:
        raise ValueError
    return number


def check_nav_day(
    ledger: Points, day: date, public: list[Json], *, verified_bound: PointValue | None = None
) -> Json:
    """Compare in memory only, with retrieval time as the earliest proven knowledge."""
    result = probe(ledger, "unit_nav", day=day, verified_bound=verified_bound)
    now = _now()
    nav = _unit_nav(result, day)
    rows = [
        r
        for r in public
        if r.get("code") == "001532"
        and r.get("day") == str(day)
        and r.get("source") == "eastmoney"
        and r.get("field") == "nav"
        and r.get("basis") == "UNIT_NAV"
    ]
    rows.append(
        dict(
            code="001532",
            day=str(day),
            source="Wind",
            field="nav",
            basis="UNIT_NAV",
            value=nav,
            known_at=now.isoformat(),
        )
    )
    review = compare(rows, now)
    return dict(
        code="001532",
        day=str(day),
        known_at=now.isoformat(),
        nav=nav,
        checks=review["checks"],
        rejected=review["rejected"],
        conflicts=review["conflicts"],
    )


def _cn_day(day: date) -> str:
    return f"{day.year}年{day.month}月{day.day}日"


WEEKLY_CODES = frozenset({"022463", "014978", "000032", "002340"})


def nav_values(result: Json, days: list[date], fund: str) -> dict[str, str]:
    if fund not in WEEKLY_CODES | {"001532"} or not days or days != sorted(set(days)):
        raise ValueError("净值标的或日期不符")
    expected = {str(d): d for d in days}
    try:
        (part,) = result["content"]
        if part["type"] != "text":
            raise ValueError
        document = json.loads(part["text"], parse_float=Decimal)
        envelope = document["data"]
        (table,) = envelope["data"]
        cols = table["columns"]
        names = [c["name"].strip().upper() for c in cols]

        def stamp(d: date) -> str:
            return rf"{d.year}年0?{d.month}月0?{d.day}日"

        label = rf"{stamp(days[0])}至{stamp(days[-1])}每日的单位净值"
        metadata = {"证券简称", "基金简称", "单位净值币种"}
        if len(days) == 1 and fund in WEEKLY_CODES:
            label = rf"(?:{label}|{stamp(days[0])}的?单位净值)"
            metadata.add("基金成立日")
        (nav,) = [n for n in names if n == "单位净值" or re.fullmatch(label, n)]
        identifiers = set(names) & {
            "WIND代码",
            "代码",
            "基金代码",
            "证券代码",
            "WINDCODE",
            "WIND_CODE",
        }
        if identifiers != {"WIND代码", "基金代码"} and len(identifiers) != 1:
            raise ValueError
        (day_col,) = set(names) & {"日期", "净值日期", "交易日期"}
        if (
            len(set(names)) != len(names)
            or set(names) - identifiers - {nav, day_col} - metadata
            or not isinstance(table["rows"], list)
        ):
            raise ValueError
        for layer in (document, envelope, table):
            units = layer.get("unit")
            if units is not None and (
                not isinstance(units, dict)
                or units.get(nav, "元") not in ("元", "人民币元", "元/份", "CNY")
            ):
                raise ValueError
        cols[names.index(nav)] = {**cols[names.index(nav)], "name": "单位净值"}
        # _nav_row checks every identifier against the requested share class.
        observed = {}
        for row in table["rows"]:
            if not isinstance(row, list):
                raise ValueError
            values = dict(zip(names, row, strict=True))
            day = values[day_col]
            if (
                day not in expected
                or day in observed
                or values.get("单位净值币种", "人民币元") not in ("人民币元", "CNY", "人民币")
            ):
                raise ValueError
            observed[day] = _nav_row(document, envelope, table, row, expected[day], fund)
        if observed.keys() != expected.keys():
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise ValueError("净值序列的日期、标的、单位或数值未通过核验") from None
    return observed


def check_nav_series(
    ledger: Points,
    days: list[date],
    public: list[Json],
    *,
    verified_bound: PointValue | None = None,
) -> Json:
    """One metered request for an explicit set of expected sessions. No raw cache."""
    if len(days) < 2 or any(type(d) is not date for d in days) or days != sorted(set(days)):
        raise ValueError("须按交易日顺序提供不重复的日期")
    result = probe(ledger, "nav_series", start=days[0], day=days[-1], verified_bound=verified_bound)
    now = _now()
    observed = nav_values(result, days, "001532")
    expected = {str(d): d for d in days}
    rows = [
        r
        for r in public
        if r.get("source") == "eastmoney"
        and r.get("field") == "nav"
        and r.get("basis") == "UNIT_NAV"
        and r.get("code") == "001532"
        and r.get("day") in expected
    ]
    rows.extend(
        dict(
            code="001532",
            day=d,
            source="Wind",
            basis="UNIT_NAV",
            field="nav",
            known_at=now.isoformat(),
            value=n,
        )
        for d, n in observed.items()
    )
    report = compare(rows, now)
    return {k: report[k] for k in ("checks", "conflicts", "rejected")}


if __name__ == "__main__":
    try:
        print(json.dumps(capabilities()))
    except (PermissionError, ValueError) as error:
        raise SystemExit(str(error)) from None
