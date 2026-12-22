"""Generate an explicitly artificial S02 replay packet; no network or user data."""

import json
import sys
from datetime import date, timedelta

CASES = (
    "protect",
    "loss",
    "late",
    "blocked",
    "flat",
    "recover",
    "double",
    "slow",
    "original",
    "cash",
)


def fixture(case="protect"):
    if case not in CASES:
        raise ValueError(CASES)
    days = []
    day = date(2025, 6, 3)
    while len(days) < 86:
        if day.weekday() < 5 and not date(2025, 10, 1) <= day <= date(2025, 10, 8):
            days.append(str(day))
        day += timedelta(days=1)
    first = days[0] + "T09:00:00+08:00"
    stamp = days[-1] + "T21:00:00+08:00"

    def series(code, values):
        return {
            "code": code,
            "calendar": "CN",
            "currency": "CNY",
            "rows": [
                {
                    "day": d,
                    "price": str(v),
                    "source": "fixture",
                    "amount": str(10000 + i * 100),
                    "known_at": d + "T18:00:00+08:00",
                }
                for i, (d, v) in enumerate(zip(days, values, strict=True))
            ],
        }

    def extend(values):
        return values + [values[-1]] * (len(days) - len(values))

    proxy = [100] * 20 + [110]
    if case == "flat":
        proxy = [100] * 21
    if case == "recover":
        proxy = [100] + [111] * 14 + [105, 110, 110, 110, 103, 110]
    # No prices from this test instrument are used to select the direction.
    future = {
        "loss": [80, 70, 125],
        "original": [94, 90],
        "cash": [80, 70, 60],
        "double": [160, 205, 215, 210],
        "recover": [120, 125, 110, 100],
    }
    values = [100] * 22 + future.get(case, [125, 140, 126, 123, 110, 105, 95, 135])
    weights = {str(i): "4" for i in range(10)}
    terms = {
        "known_at": first,
        "eligible": True,
        "pricing": "NAV",
        "minimum": "10",
        "limit": "10000",
        "buy": True,
        "sell": True,
        "cutoff": "15:00",
        "public_status": "开放申购",
        "confirm": 1,
        "settle": 1,
        "apply_delay": 0,
        "buy_fee": "0.001",
        "sell_fee": "0.005",
        "dividends": "TOTAL_RETURN",
    }
    original = {"code": "000001", "venue": "OTC", "terms": dict(terms)}
    if case == "blocked":
        terms["limit"] = "100"
    if case == "slow":
        terms["confirm"] = 6
    if case == "late":
        terms["cutoff"] = "09:00"
    fund = {
        "code": "900003",
        "proxy": "900002",
        "name": "样本主题联接",
        "target": "样本指数",
        "active": True,
        "family": "样本系列",
        "basket": weights,
        "previous": weights,
        "known_at": first,
        "period": "2025-03-31",
        "venue": "OTC",
        "source": "fixture",
        "terms": terms,
    }
    held = [100] * 22 + [145 if case == "original" else 70 if case == "cash" else 104]
    return {
        "mode": "SYNTHETIC",
        "captured_at": stamp,
        "reference": "510300",
        "sample": {
            "held": ["000001"],
            "watch": ["000002"],
            "baskets": {"000001": {"1": "2"}},
            "holdings": [{"code": "000001", "value_cny": "8000"}],
        },
        "original": original,
        "directory": {"period": "2025-03-31", "known_at": first, "bias": "合成"},
        "sources": {"fixture": {"retrieved_at": stamp, "url": "synthetic:isolated"}},
        "directions": {
            "510300": {"name": "基准", "category": "宽基"},
            "900002": {
                "name": "样本方向",
                "category": "主题",
                "target": "样本指数",
                "basket": weights,
            },
        },
        "paths": {
            "510300": series("510300", extend([100])),
            "900002": series("900002", extend(proxy)),
            "900003": series("900003", extend(values)),
            "000001": series("000001", extend(held)),
        },
        "funds": [fund],
    }


if __name__ == "__main__":
    print(json.dumps(fixture(sys.argv[1])))
