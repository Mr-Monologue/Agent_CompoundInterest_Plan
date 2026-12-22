"""Synthetic consecutive close packets for the S03 daily command."""

import json
import sys
from copy import deepcopy

from s02_sample import fixture


def packet(i, case="protect", count=1, priority=True):
    raw = fixture(case)
    rows = raw["paths"]["510300"]["rows"]
    raw["captured_at"] = rows[20 + i]["known_at"]
    raw["sources"]["fixture"]["retrieved_at"] = raw["captured_at"]
    raw["shadow_plan"] = {
        "known_at": raw["directory"]["known_at"],
        "regular": {
            "amount": "1000",
            "code": "000001",
            "dates": [r["day"] for r in rows[20::5]][:10],
        },
    }
    for path in raw["paths"].values():
        path["rows"] = path["rows"][: 21 + i]
    for k in range(1, count):
        code = str(900003 + k)
        raw["funds"].append(dict(deepcopy(raw["funds"][0]), code=code, family=code))
        raw["paths"][code] = dict(deepcopy(raw["paths"]["900003"]), code=code)
    if priority:
        raw["shadow_plan"]["priority"] = [f["code"] for f in raw["funds"]]
    return raw


if __name__ == "__main__":
    print(json.dumps(packet(int(sys.argv[1]), *sys.argv[2:3])))
