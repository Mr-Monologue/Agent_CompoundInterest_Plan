"""Private, opt-in research baselines and idempotent evidence-change records."""
# ruff: noqa: RUF001
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PARSER_VERSION = "disclosure-2026-11-28-c-applicability-v1"
METHOD_VERSION = "disclosure-2026-11-28-v1"
META = {"input_sha256", "sha256", "source_url", "url", "saved_at", "retrieved_at",
        "online_update_status", "limitations", "excerpt_retrieved_date", "line"}


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in sorted(value.items()) if k not in META}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _paths(before: Any, after: Any, prefix: str = "") -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        paths: list[str] = []
        for key in sorted(before.keys() | after.keys()):
            name = f"{prefix}.{key}" if prefix else key
            if key not in before or key not in after:
                paths.append(name)
            else:
                paths.extend(_paths(before[key], after[key], name))
        return paths
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [p for i, (a, b) in enumerate(zip(before, after, strict=True))
                for p in _paths(a, b, f"{prefix}[{i}]")]
    return [] if before == after else [prefix]


def make_snapshot(code: str, reports: list[dict[str, Any]], judgment: str,
                  follow_up: str, *, parser_version: str = PARSER_VERSION,
                  method_version: str = METHOD_VERSION) -> dict[str, Any]:
    if not re.fullmatch(r"\d{6}", code) or not reports:
        raise ValueError("INVALID_RESEARCH_SNAPSHOT")
    sources = [{"report_period": item.get("report_end", item.get("report_date")),
                "url": item.get("url", item.get("source_url")),
                "sha256": item.get("sha256", item.get("input_sha256")),
                "acquired_at": item.get("retrieved_at", item.get("saved_at"))}
               for item in reports]
    if any(not source["sha256"] for source in sources):
        raise ValueError("SOURCE_HASH_REQUIRED")
    return {"code": code, "generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
            "parser_version": parser_version, "method_version": method_version,
            "sources": sources, "facts": [_clean(item) for item in reports],
            "judgment": judgment, "follow_up": follow_up,
            "interpretation": "本次生成的研究判断, 非历史投资决定"}


def compare_snapshots(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    if old["code"] != new["code"]:
        raise ValueError("FUND_IDENTITY_MISMATCH")
    old_sources = [item["sha256"] for item in old["sources"]]
    new_sources = [item["sha256"] for item in new["sources"]]
    source_changed = old_sources != new_sources
    fact_paths = _paths(old["facts"], new["facts"], "facts")
    parser_changed = old["parser_version"] != new["parser_version"]
    method_changed = old["method_version"] != new["method_version"]
    judgment_changed = old["judgment"] != new["judgment"]
    follow_up_changed = old["follow_up"] != new["follow_up"]
    changes: list[str] = []
    if fact_paths:
        if source_changed and parser_changed:
            changes.append("SOURCE_AND_PARSER_CHANGED_ATTRIBUTION_UNCERTAIN")
        elif source_changed:
            changes.append("NEW_SOURCE_FACT_CHANGE")
        else:
            changes.append("PARSER_RESULT_CHANGE_SAME_SOURCE")
    if judgment_changed:
        if method_changed and (fact_paths or source_changed):
            changes.append("METHOD_AND_EVIDENCE_CHANGED_ATTRIBUTION_UNCERTAIN")
        elif method_changed:
            changes.append("METHOD_JUDGMENT_CHANGE")
        elif fact_paths or source_changed:
            changes.append("JUDGMENT_CHANGE_WITH_INPUT_OR_PARSER")
        else:
            changes.append("UNEXPLAINED_JUDGMENT_CHANGE")
    if follow_up_changed:
        changes.append("FOLLOW_UP_CHANGED")
    message = ("没有新增影响判断的证据 (仅比较已提供资料)" if not changes
               else "研究资料或结果发生变化, 需复核归因")
    return {"changes": changes, "fact_paths": fact_paths, "source_changed": source_changed,
            "parser_version_changed": parser_changed, "method_version_changed": method_changed,
            "message": message}


def _semantic(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in snapshot.items() if k != "generated_at"}


def format_result(result: dict[str, Any]) -> str:
    labels = {"PARSER_RESULT_CHANGE_SAME_SOURCE": "同一原件的解析结果变化",
              "NEW_SOURCE_FACT_CHANGE": "新资料带来的提取事实变化",
              "SOURCE_AND_PARSER_CHANGED_ATTRIBUTION_UNCERTAIN": "资料与解析同时变化，原因待区分",
              "SOURCE_CHANGED_NO_EXTRACTED_FACT_CHANGE": "原件变化但已提取事实未变",
              "METHOD_JUDGMENT_CHANGE": "分析方法变化带来的判断变化",
              "METHOD_AND_EVIDENCE_CHANGED_ATTRIBUTION_UNCERTAIN": "方法与资料同时变化，原因待区分",
              "JUDGMENT_CHANGE_WITH_INPUT_OR_PARSER": "伴随资料或解析变化的判断变化",
              "UNEXPLAINED_JUDGMENT_CHANGE": "判断变化原因待查",
              "FOLLOW_UP_CHANGED": "待核查事项变化"}
    if not result.get("changes"):
        return str(result["message"])
    text = "；".join(labels.get(change, change) for change in result["changes"])
    paths = result.get("fact_paths", [])
    return text + ("。变化字段: " + ", ".join(paths[:12]) if paths else "")


def save_and_compare(directory: Path, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Keep the first baseline; record each transition once by content fingerprint."""
    code = snapshot["code"]
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("INVALID_FUND_CODE")
    directory.mkdir(parents=True, exist_ok=True)
    baseline_path = directory / f"{code}.baseline.json"
    current_path = directory / f"{code}.current.json"
    if not baseline_path.exists():
        with baseline_path.open("x", encoding="utf-8") as handle:
            json.dump(snapshot, handle, ensure_ascii=False, indent=2)
        current_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        return {"status": "BASELINE_CREATED", "message": "已保存本次研究基线, 不代表历史决定。",
                "baseline_path": str(baseline_path), "event_created": False}
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    current = json.loads(current_path.read_text(encoding="utf-8"))
    result = compare_snapshots(current, snapshot)
    result["baseline_comparison"] = compare_snapshots(baseline, snapshot)
    result["baseline_path"] = str(baseline_path)
    result["status"] = "CHANGED" if result["changes"] else "UNCHANGED"
    result["event_created"] = False
    if result["changes"]:
        events = directory / "events"
        events.mkdir(exist_ok=True)
        key = _fingerprint({"previous": _semantic(current), "next": _semantic(snapshot)})
        event_path = events / f"{code}-{key}.json"
        try:
            with event_path.open("x", encoding="utf-8") as handle:
                json.dump({"recorded_at": snapshot["generated_at"], "comparison": result,
                           "previous": current, "current": snapshot},
                          handle, ensure_ascii=False, indent=2)
            result["event_created"] = True
        except FileExistsError:
            pass
    if _semantic(current) != _semantic(snapshot):
        temporary = current_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(current_path)
    return result
