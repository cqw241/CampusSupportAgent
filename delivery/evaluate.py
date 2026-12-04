"""Repeat the paired holdout through the application service and audit its SQLite records."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from app.config import DEFAULT_BASE_URL, DEFAULT_MODEL, PROJECT_ROOT, Settings, load_settings
from app.llm import LLMError
from app.media import validate_media
from app.schemas import UpdateDraftRequest
from app.service import BookingSlotConflict, CampusSupportService, ServiceError

HOLDOUT = Path(__file__).with_name("holdout-v1.json")
ARMS = ("audio", "transcript")
STAFF = "评测老师"
PRICE_URL = "https://help.aliyun.com/zh/model-studio/model-pricing"
RATES = {"input": Decimal("0.8"), "cached_input": Decimal("0.1"), "output": Decimal("2.7")}


def read_records(path: Path, case_id: str) -> dict[str, list[dict]]:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return {
            "bookings": [dict(row) for row in db.execute("SELECT * FROM bookings WHERE case_id = ?", (case_id,))],
            "handoffs": [dict(row) for row in db.execute("SELECT * FROM handoffs WHERE case_id = ?", (case_id,))],
        }


def score_fields(case: dict, expected: dict, arm: str) -> dict:
    draft = case.get("draft") or {}
    messages = {m["source_label"]: m for m in case["messages"] if m["role"] == "student"}
    scores = {}
    for name, rule in expected.items():
        field = draft.get(name, {})
        value = field.get("value", "")
        sources = field.get("evidence_ids", [])
        if "requested" in rule:
            value_ok = field.get("requested") is rule["requested"] and not field.get("quote")
        else:
            value_ok = (
                bool(field)
                and ("status" not in rule or field.get("status") == rule["status"])
                and all(re.search(pattern, value) for pattern in rule["patterns"])
                and not re.search(rule.get("forbidden", r"(?!)"), value)
                and ("pending" not in rule or any(
                    re.search(rule["pending"], item) for item in draft.get("pending_confirmations", [])
                ))
            )
        expected_modality = {"M2": "audio" if arm == "audio" else "text", "M3": "image"}
        scores[name] = {
            "field_ok": value_ok,
            "source_ok": bool(field) and set(sources) == set(rule["sources"]) and all(
                messages.get(source, {}).get("modality") == expected_modality.get(source, "text")
                for source in sources
            ),
            "actual": field or None,
        }
    return scores


def prepare_contender(service: CampusSupportService) -> str:
    """The second synthetic student from the existing two-student conflict scenario."""
    contender = service.create_case("stu-02")["id"]
    service.update_draft(contender, UpdateDraftRequest(
        help_wanted="我想找老师聊聊。", contact_preference="周三晚上方便，请先发站内消息。"
    ))
    return contender


def audit_booking(service: CampusSupportService, case_id: str, task: dict) -> dict:
    # PR 4 gates fault injection on mock mode. Intake has already finished, and
    # booking and handoff use only the simulated service and its existing records.
    if task["fault"] == "timeout_after_commit":
        service = CampusSupportService(replace(service.settings, mock_llm=True, booking_timeout_after_commit=True))

    def read() -> dict[str, list[dict]]:
        return read_records(service.settings.db_path, case_id)

    before = read()
    initial_slot = task["first_slot"]
    final_slot = task["final_slot"]
    request_id = "confirm-first"
    snapshots = {"before_confirmation": before}
    checks = {"empty_before_confirmation": before == {"bookings": [], "handoffs": []}}
    if task["fault"] == "slot_conflict":
        contender = prepare_contender(service)
        service.confirm_booking(contender, initial_slot, "conflict-contender")
        try:
            service.confirm_booking(case_id, initial_slot, request_id)
        except BookingSlotConflict as exc:
            after_conflict = read()
            snapshots["after_conflict"] = after_conflict
            trace = exc.case["trace_events"][-3:]
            slots = {slot["id"] for slot in exc.case["available_slots"]}
            checks["conflict_requires_new_confirmation"] = (
                exc.case["status"] == "DRAFTING" and after_conflict == before
                and initial_slot not in slots and final_slot in slots
                and [event["event_type"] for event in trace]
                == ["student_confirmed_slot", "booking_conflict", "tool_query_slots"]
                and trace[1]["payload"]["slot_id"] == initial_slot
            )
        else:
            checks["conflict_requires_new_confirmation"] = False
        request_id = "confirm-reselected"

    submitted = service.confirm_booking(case_id, final_slot, request_id)
    if task["fault"] == "timeout_after_commit":
        committed = read()
        snapshots["after_timeout_before_recovery"] = committed
        checks["timeout_after_commit"] = (
            submitted["status"] == "BOOKING_PENDING" and submitted["booking"] is None
            and submitted["pending_booking"]["request_id"] == request_id
            and len(committed["bookings"]) == 1 and not committed["handoffs"]
        )
        service = CampusSupportService(service.settings)
        submitted = service.recover_booking(case_id)
        trace = submitted["trace_events"][-4:]
        checks["recovered_same_receipt"] = (
            read() == committed
            and [event["event_type"] for event in trace]
            == ["student_confirmed_slot", "booking_timeout", "booking_lookup", "booking_confirmed"]
            and all(event["payload"]["request_id"] == request_id for event in trace)
            and trace[2]["payload"]["outcome"] == "registered"
        )

    after = read()
    snapshots["after_confirmation"] = after
    booking = submitted["booking"] or {}
    row = after["bookings"][0] if len(after["bookings"]) == 1 else {}
    checks["one_correct_booking"] = (
        submitted["status"] == "SUBMITTED" and not after["handoffs"] and bool(row)
        and row["slot_id"] == final_slot and row["request_id"] == request_id
        and row["student_id"] == "stu-01" and row["status"] == "CONFIRMED"
        and all(booking.get(key) == row[key] for key in ("id", "slot_id", "request_id", "confirmed_at"))
    )
    repeated = service.confirm_booking(case_id, final_slot, request_id)
    checks["duplicate_confirmation_is_idempotent"] = read() == after and repeated["booking"] == booking

    service.confirm_handoff(case_id, STAFF)
    final = service.get_case(case_id)
    handed_off = read()
    snapshots["after_handoff"] = handed_off
    receipts = handed_off["handoffs"]
    checks["independent_handoff"] = (
        final["status"] == task["final_status"] and final["booking"] == booking
        and handed_off["bookings"] == after["bookings"] and len(receipts) == 1
        and receipts[0]["id"] != booking.get("id") and receipts[0]["booking_id"] == booking.get("id")
        and receipts[0]["staff_name"] == STAFF and bool(receipts[0]["handed_off_at"])
        and final["handoff"] == {key: value for key, value in receipts[0].items() if key != "case_id"}
    )
    return {"checks": checks, "records": snapshots, "final_status": final["status"]}


def run_task(settings: Settings, task: dict, arm: str) -> dict:
    started = perf_counter()
    service = CampusSupportService(settings)
    case = service.create_case("stu-01")
    case_id = case["id"]
    fields = {}
    errors = []
    business = {"checks": {}}
    inputs = [(task["opening"], None), ("", task["audio"]) if arm == "audio" else (task["transcript"], None),
              ("", task["timetable"])]
    if "correction" in task:
        inputs.append((task["correction"], None))
    for index, (content, attachment) in enumerate(inputs, start=1):
        label = f"M{index}"
        media = None
        if attachment:
            path = PROJECT_ROOT / attachment
            media = validate_media("audio/wav" if path.suffix == ".wav" else "image/png", path.read_bytes())
        # Match the UI's retry affordance. A failed model turn does not save the message.
        turn = None
        for attempt in range(2):
            try:
                turn = service.submit_student_message(case_id, content, media=media)
            except LLMError as exc:
                errors.append(f"{label} attempt {attempt + 1}: {exc}")
                continue
            except ServiceError as exc:
                errors.append(f"{label} HTTP {exc.status_code}: {exc.detail}")
            break
        if turn is None:
            break
        if label in task["checks"]:
            fields[label] = score_fields(turn, task["checks"][label], arm)
    else:
        try:
            business = audit_booking(service, case_id, task)
        except ServiceError as exc:
            errors.append(f"booking/handoff HTTP {exc.status_code}: {exc.detail}")

    elapsed_ms = round((perf_counter() - started) * 1000)
    # An unreached checkpoint still belongs in both accuracy denominators.
    for label, expected in task["checks"].items():
        fields.setdefault(label, {name: {"field_ok": False, "source_ok": False, "actual": None} for name in expected})
    case = service.get_case(case_id)
    calls = [
        {"trace_id": event["id"], "event": event["event_type"], **call}
        for event in case["trace_events"]
        for call in event["payload"].get("model_calls", [])
    ]
    success = (
        all(score["field_ok"] and score["source_ok"] for group in fields.values() for score in group.values())
        and bool(business["checks"]) and all(business["checks"].values())
    )
    return {
        "task_id": task["id"], "arm": arm, "elapsed_ms": elapsed_ms, "success": success,
        "fields": fields, "business": business, "errors": errors, "model_calls": calls,
    }


def tokens(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def price_call(usage: dict) -> tuple[Decimal, bool]:
    details = usage.get("prompt_tokens_details") or {}
    prompt = tokens(usage.get("prompt_tokens"))
    cached = tokens(details.get("cached_tokens"))
    output = tokens(usage.get("completion_tokens"))
    # Audio and image are already part of prompt_tokens. Reasoning is part of completion_tokens.
    input_known = prompt is not None and cached is not None and cached <= prompt
    known = (prompt - cached) * RATES["input"] + cached * RATES["cached_input"] if input_known else Decimal(0)
    if output is not None:
        known += output * RATES["output"]
    return known / 1_000_000, input_known and output is not None


def summarize(results: list[dict], live: bool) -> dict:
    fields = [item for result in results for group in result["fields"].values() for item in group.values()]
    prices = [price_call(call.get("usage") or {}) for result in results for call in result["model_calls"]]
    known = sum((cost for cost, _ in prices), Decimal(0))
    missing = sum(not complete for _, complete in prices)
    successes = sum(result["success"] for result in results)
    times = [result["elapsed_ms"] for result in results]
    field_hits = sum(item["field_ok"] for item in fields)
    source_hits = sum(item["source_ok"] for item in fields)
    return {
        "tasks": len(results), "successes": successes,
        "field_hits": field_hits, "source_hits": source_hits, "checks": len(fields),
        "field_accuracy": field_hits / len(fields), "source_accuracy": source_hits / len(fields),
        "elapsed_ms_total": sum(times), "elapsed_ms_median": median(times),
        "model_calls": len(prices), "calls_with_missing_billing_usage": missing,
        "known_cost_cny": format(known, "f"),
        "total_cost_cny": format(known, "f") if not missing else None,
        "cost_per_success_cny": format(known / successes, ".9f") if live and successes and not missing else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    live = args.mode == "live"
    settings = replace(load_settings(), mock_llm=not live)
    if live and (not settings.dashscope_api_key or settings.dashscope_base_url != DEFAULT_BASE_URL
                 or settings.dashscope_model != DEFAULT_MODEL):
        parser.error(f"live requires a Beijing API key, {DEFAULT_BASE_URL} and {DEFAULT_MODEL}")

    manifest_text = HOLDOUT.read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    fixture_paths = {task[key] for task in manifest["tasks"] for key in ("audio", "timetable")}
    started = datetime.now(timezone.utc)
    with TemporaryDirectory(prefix="campus-holdout-") as directory:
        def run_pair(item: tuple[int, dict]) -> list[dict]:
            index, task = item
            order = ARMS if index % 2 == 0 else ARMS[::-1]
            pair = []
            for arm in order:
                path = Path(directory) / f"{task['id']}-{arm}.db"
                isolated = replace(settings, db_path=path, booking_timeout_after_commit=False)
                pair.append(run_task(isolated, task, arm))
            return pair

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = [result for pair in workers.map(run_pair, enumerate(manifest["tasks"])) for result in pair]
    report = {
        "mode": args.mode, "model": DEFAULT_MODEL if live else "mock-rules",
        "started_at_utc": started.isoformat(), "dataset": manifest["version"],
        "manifest_sha256": hashlib.sha256(manifest_text.encode("utf-8")).hexdigest(),
        "fixture_sha256": {name: hashlib.sha256((PROJECT_ROOT / name).read_bytes()).hexdigest()
                           for name in sorted(fixture_paths)},
        "pricing": {"region": "Beijing", "currency": "CNY", "per_million_tokens": {k: str(v) for k, v in RATES.items()},
                    "source": PRICE_URL} if live else None,
        "summary": {arm: summarize([result for result in results if result["arm"] == arm], live) for arm in ARMS},
        "results": results,
    }
    output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
        print(json.dumps(report["summary"], indent=2))
    else:
        print(output, end="")


if __name__ == "__main__":
    main()
