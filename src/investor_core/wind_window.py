"""Private, on-demand Wind ETF evidence. No upstream archive or automatic retries."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from investor_core import wind_alice as wind
from investor_core.personal_brief import Json
from investor_core.personal_discovery import LOCAL
from investor_core.shadow_quality import calendar

CODE = "512800.SH"


def sessions(end: date) -> list[date]:
    result: list[date] = []
    while len(result) < 21:
        proof = calendar(end)
        if not proof["source"]:
            raise ValueError("交易日历未核实")
        if end.weekday() < 5 and str(end) not in proof["holidays"]:
            result.append(end)
        end -= timedelta(days=1)
    return result[::-1]


def _args(days: list[date], symbol: str = CODE) -> Json:
    if not re.fullmatch(r"(?:5[0-9]{5}\.SH|1[0-9]{5}\.SZ)", symbol):
        raise ValueError("场内标的与交易所不符")
    return dict(
        windcode=symbol,
        begin_date=str(days[0]),
        end_date=str(days[-1]),
        period="10",
        count=len(days),
        aftype="2",
        issusp="0",
    )


def _private(root: Path) -> None:
    if (
        os.getenv("INVESTOR_WIND_LICENSE") != "personal-local"
        or not root.is_absolute()
        or root.resolve() != root
        or any(
            (p / ".git").is_file() or (p / ".git" / "HEAD").exists() for p in (root, *root.parents)
        )
    ):
        raise PermissionError("需要授权的仓库外本地目录")
    root.mkdir(mode=0o700, exist_ok=True)
    if sys.platform != "win32" and (
        root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077
    ):
        raise PermissionError("目录权限过宽")


def _fetch(
    root: Path,
    ledger: wind.Points,
    days: list[date],
    bound: wind.PointValue | None,
    symbol: str = CODE,
    server_metered: bool = False,
) -> None:
    binding = Path(os.environ.get("INVESTOR_WIND_LEDGER", ""))
    if (
        os.getenv("INVESTOR_WIND_PLAN") != "free-only"
        or not binding.is_absolute()
        or wind.Points(binding).uri != ledger.uri
    ):
        raise PermissionError("免费计划或账本未绑定")
    key = wind._credential()
    args = _args(days, symbol)
    identifier = ledger.begin_read("etf_daily", args, bound, server_metered)
    ok = False
    try:
        payload = dict(
            jsonrpc="2.0",
            id=identifier,
            method="tools/call",
            params=dict(name="get_fund_kline", arguments=args, _meta={"clientVersion": "4.0.0"}),
        )
        result = wind._request(payload, key)
        ledger.check_result(result, server_metered=server_metered)
        # Preserve the original tool result, including the exact content text. No headers.
        body = json.dumps(
            dict(args=args, received=wind._now().isoformat(), result=result), ensure_ascii=False
        ).encode()
        if key.encode() in body:
            raise ValueError("拒绝保存凭据")
        target = root / (hashlib.sha256(body).hexdigest() + ".json")
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        ok = True
    finally:
        ledger.finish(identifier, ok)


def _parse(item: Json, symbol: str = CODE) -> dict[str, Json]:
    args = item["args"]
    end = date.fromisoformat(args["end_date"])
    if type(args["count"]) is not int or not 1 <= args["count"] <= 21:
        raise ValueError("窗口超限")
    days = sessions(end)[-args["count"] :]
    received = datetime.fromisoformat(item["received"])
    if received.utcoffset() is None:
        raise ValueError("缺少采集时区")
    received = received.astimezone(LOCAL)
    if (
        args != _args(days, symbol)
        or received > wind._now()
        or end > received.date()
        or (end == received.date() and received.hour < 15)
    ):
        raise ValueError("日期或请求参数冲突")
    (part,) = item["result"]["content"]
    if part["type"] != "text":
        raise ValueError("非文本回包")
    doc = json.loads(part["text"])
    table = doc["data"]
    columns = table["columns"]
    names = [c["name"].upper() for c in columns]
    if len(names) != len(set(names)) or len(table["rows"]) != len(days):
        raise ValueError("重复列或交易日数量异常")
    rows: dict[str, Json] = {}
    for v in table["rows"]:
        rec = dict(zip(names, v, strict=True))
        day = date.fromisoformat(rec["TIME"][:10])
        if day not in days or str(day) in rows:
            raise ValueError("交易日重复或越界")
        single = {**doc, "data": {**table, "rows": [v]}}
        close, amount = wind._daily_values(
            {"content": [{"type": "text", "text": json.dumps(single)}]}, day, symbol
        )
        rows[str(day)] = dict(
            code=symbol,
            source="Wind",
            basis="ETF_PRICE_ONLY",
            close=close,
            volume=str(rec["VOLUME"]),
            amount_cny=amount,
        )
    explicit = set()
    for field, accepted in (
        ("VOLUME", {"份"}),
        ("MATCH", {"元", "人民币元", "元/份", "CNY"}),
        ("TURNOVER", {"元", "人民币元", "CNY"}),
    ):
        declarations = [c["unit"] for c in columns if c["name"].upper() == field and "unit" in c]
        for container in (doc, table):
            units = container.get("unit") or {}
            declarations.extend(
                v for k, v in units.items() if k.upper() in (field, field + " 单位\uff1a")
            )
        if declarations:
            explicit.add(field)
        if not all(u in accepted for u in declarations):
            raise ValueError(f"{field} 单位未核实")
    if any(r["amount_cny"] is None for r in rows.values()):
        raise ValueError("成交额单位未核实")
    if explicit not in ({"TURNOVER"}, {"TURNOVER", "MATCH", "VOLUME"}):
        raise ValueError("单位声明不完整")
    for row in rows.values():
        if Decimal(row["volume"]) % 1 or Decimal(row["close"]) % Decimal("0.001"):
            raise ValueError("数量或价格精度不符合场内 ETF")
        # Unitless numeric values require evidence outside the Wind response.
        row["price_volume_declared"] = len(explicit) == 3
    return rows


def _load(root: Path, symbol: str = CODE, *, cut: datetime | None = None) -> dict[str, Json]:
    rows: dict[str, Json] = {}
    for path in sorted(root.glob("*.json")):
        if path.is_symlink():
            raise ValueError("不允许链接")
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != path.stem:
            raise ValueError("本地回包摘要不匹配")
        try:
            item = json.loads(body)
            parsed = _parse(item, symbol)
            if cut and datetime.fromisoformat(item["received"]) > cut:
                continue
        except (ArithmeticError, TypeError, KeyError, IndexError, AttributeError, ValueError):
            raise ValueError("隔离回包未通过日线核验, 请先离线复核") from None
        for d, row in parsed.items():
            if rows.setdefault(d, row) != row:
                raise ValueError("同日数据冲突")
    return rows


def collect(
    root: Path,
    ledger: wind.Points,
    *,
    bound: wind.PointValue | None = None,
    symbol: str = CODE,
    server_metered: bool = False,
) -> dict[str, Json]:
    """Replay by default. Fetch at most one missing interval when explicitly enabled."""
    _private(root)
    now = wind._now()
    days = sessions(now.date() - timedelta(days=int(now.hour < 15)))
    rows = _load(root, symbol)
    missing = []
    for day in days:
        if str(day) not in rows:
            missing.append(day)
        elif missing:
            break
    if missing and (bound is not None or server_metered):
        _fetch(root, ledger, missing, bound, symbol, server_metered)
        rows = _load(root, symbol)
    return {str(d): rows[str(d)] for d in days if str(d) in rows}


def crosscheck(rows: dict[str, Json], source: str, reference: dict[str, Json]) -> Json:
    """Compare only unadjusted closes, ETF units and CNY from an independent feed."""
    if source not in {"sina", "sohu", "eastmoney", "sse", "tencent"}:
        raise ValueError("非独立对照来源")
    conflicts = []
    matched = 0
    checked = 0
    missing = []
    fields = ("close", "volume", "amount_cny")
    differences: dict[str, list[str]] = {}
    aligned = {k: 0 for k in fields}
    for day, row in rows.items():
        other = reference.get(day, {})
        if (
            row.get("source") != "Wind"
            or row.get("code") != CODE
            or row.get("basis") != "ETF_PRICE_ONLY"
            or (
                other
                and (
                    other.get("source") != source
                    or other.get("code") != CODE
                    or other.get("basis") != "ETF_PRICE_ONLY"
                )
            )
        ):
            raise ValueError("来源、标的或复权口径不符")
        absent = [k for k in fields if other.get(k) is None]
        different = [
            k for k in fields if k not in absent and Decimal(str(row[k])) != Decimal(str(other[k]))
        ]
        for k in fields:
            if k not in absent and k not in different:
                aligned[k] += 1
        if not any(k in absent or k in different for k in fields[:2]):
            checked += 1
        if absent:
            missing.append(day)
        if different:
            conflicts.append(day)
            differences[day] = different
        if not absent and not different:
            matched += 1
    now = wind._now()
    expected = sessions(now.date() - timedelta(days=int(now.hour < 15)))
    return dict(
        matched=matched,
        differences=differences,
        aligned=aligned,
        units_checked=checked,
        missing=missing,
        conflicts=conflicts,
        complete=matched == 21 and sorted(rows) == list(map(str, expected)),
    )
