import json
from decimal import Decimal

import httpx
import pytest

from app.config import Settings
from app.llm import LLMError
from app.schemas import UpdateDraftRequest
from app.service import CampusSupportService
from delivery.evaluate import audit_booking, price_call, summarize


def test_stream_failure_keeps_received_usage_in_service_trace(tmp_path, monkeypatch):
    usage = {"prompt_tokens": 200, "prompt_tokens_details": {"cached_tokens": 0}, "completion_tokens": 30}
    original_client = httpx.Client

    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield f"data: {json.dumps({'usage': usage})}\n\n".encode()
            raise httpx.ReadError("connection lost")

    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=InterruptedStream()))
    monkeypatch.setattr("app.llm.httpx.Client", lambda **kwargs: original_client(transport=transport, **kwargs))
    service = CampusSupportService(Settings("test", "https://example.test", "test", tmp_path / "case.db"))
    case_id = service.create_case()["id"]

    with pytest.raises(LLMError):
        service.submit_student_message(case_id, "我想找老师聊聊。")

    trace = service.get_case(case_id)["trace_events"][-1]
    assert trace["event_type"] == "model_failed"
    call, = trace["payload"]["model_calls"]
    assert call["failed"] and call["usage"] == usage


def test_batch_cost_includes_failed_tasks_and_retries():
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "prompt_tokens_details": {"cached_tokens": 100, "audio_tokens": 50, "image_tokens": 60},
        "completion_tokens_details": {"reasoning_tokens": 150},
    }
    assert price_call(usage) == (Decimal("0.00127"), True)
    scored = {"M3": {"help_wanted": {"field_ok": True, "source_ok": True}}}
    results = [
        {"fields": scored, "elapsed_ms": 200, "success": True,
         "model_calls": [{"failed": True, "usage": usage}, {"usage": usage}]},
        {"fields": scored, "elapsed_ms": 300, "success": False,
         "model_calls": [{"usage": usage}]},
    ]
    summary = summarize(results, live=True)
    assert summary["model_calls"] == 3
    assert Decimal(summary["cost_per_success_cny"]) == Decimal("0.00381")

    results[1]["model_calls"].append({"failed": True, "usage": {"completion_tokens": 100}})
    summary = summarize(results, live=True)
    assert summary["calls_with_missing_billing_usage"] == 1
    assert Decimal(summary["known_cost_cny"]) == Decimal("0.00408")
    assert summary["total_cost_cny"] is None
    assert summary["cost_per_success_cny"] is None

    results[0]["success"] = False
    results[1]["model_calls"].pop()
    summary = summarize(results, live=True)
    assert Decimal(summary["total_cost_cny"]) == Decimal("0.00381")
    assert summary["cost_per_success_cny"] is None


def test_evaluation_injects_lost_receipt_after_live_intake(tmp_path):
    # Seed the output of intake without contacting the provider.
    service = CampusSupportService(Settings("test", "https://example.test", "test", tmp_path / "case.db"))
    case_id = service.create_case("stu-01")["id"]
    service.update_draft(case_id, UpdateDraftRequest(help_wanted="我想找老师聊聊。"))

    run = audit_booking(service, case_id, {
        "fault": "timeout_after_commit", "first_slot": "slot-fri-1000", "final_slot": "slot-fri-1000",
        "final_status": "HANDED_OFF",
    })
    assert run["checks"]["timeout_after_commit"]
    assert run["checks"]["recovered_same_receipt"]
    assert run["checks"]["independent_handoff"]
