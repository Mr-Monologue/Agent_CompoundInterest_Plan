"""Collect manager product pages with an explicit, local-only evidence cache.

This is a building block, not a complete fund research or report-discovery service.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

PRODUCTS = {
    "022463": "https://www.fullgoal.com.cn/fundDetail/022463/index.html",
    "000032": "https://www.efunds.com.cn/fund/000032.shtml",
    "002340": "https://www.fullgoal.com.cn/fundDetail/002340/index.html",
    "040046": "https://www.huaan.com.cn/funds/040046/index.shtml",
}
MAX_BYTES = 12_000_000


def collect_product(
    code: str, cache: Path, transport: httpx.BaseTransport | None = None
) -> dict[str, Any]:
    """Fetch a fixed official URL; failed refresh never changes the last verified cache."""
    if code not in PRODUCTS:
        raise ValueError("Unsupported fund code")
    directory = cache / code
    meta_path = directory / "product.json"
    old = None
    cache_error = None
    if meta_path.exists():
        try:
            candidate = json.loads(meta_path.read_text(encoding="utf-8"))
            digest = candidate["sha256"]
            if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or candidate["file"] != f"{digest}.html"
                    or candidate["url"] != PRODUCTS[code]
                    or hashlib.sha256((directory / candidate["file"]).read_bytes()).hexdigest()
                    != digest):
                raise ValueError("CACHE_INTEGRITY_FAILED")
            old = candidate
        except (OSError, ValueError, TypeError, KeyError):
            cache_error = "CACHE_INTEGRITY_FAILED"
    checked_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
    result: dict[str, Any] = {
        "code": code, "url": PRODUCTS[code], "previous": old,
        "checked_at": checked_at,
        "last_successful_check_at": old.get("retrieved_at") if old else None,
        "cache_error": cache_error, "report_period": None,
    }
    try:
        with (
            httpx.Client(timeout=15, follow_redirects=False, transport=transport) as client,
            client.stream("GET", PRODUCTS[code], headers={"User-Agent": "Mozilla/5.0"}) as response,
        ):
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise ValueError("SOURCE_TOO_LARGE")
        if not body or code.encode() not in body:
            raise ValueError("PRODUCT_IDENTITY_NOT_FOUND")
        digest = hashlib.sha256(body).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{digest}.html"
        if not path.exists():
            path.write_bytes(body)
        record = {"url": PRODUCTS[code], "sha256": digest,
                  "retrieved_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
                  "file": path.name}
        temporary = directory / "product.tmp"
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(meta_path)
        result.update(status="FETCHED", source=record,
                      changed=None if old is None else old["sha256"] != digest,
                      last_successful_check_at=record["retrieved_at"],
                      change_meaning="页面字节变化需复核; 不等于投资事实或判断变化")
    except (httpx.HTTPError, ValueError, OSError) as exc:
        result.update(status="REFRESH_FAILED", error=type(exc).__name__,
                      changed=None, change_meaning="更新检查失败, 不能推断无变化")
    return result
