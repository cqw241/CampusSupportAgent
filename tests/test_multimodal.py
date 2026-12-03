from __future__ import annotations

import base64
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.llm import LLMError
from app.main import create_app

FIXTURES = Path(__file__).parent / "fixtures"
HELP = "我想找心理中心的老师聊聊。"
CORRECTION = "更正一下联系时间：周五上午十点方便，周三晚上不用考虑了。还是请先发站内消息。"


def test_multimodal_sources_follow_corrections_and_survive_restart(tmp_path, monkeypatch):
    settings = Settings("test", "https://example.test", "qwen3.8-omni-flash", tmp_path / "cases.db")
    wav = (FIXTURES / "intake-voice.wav").read_bytes()
    image = (FIXTURES / "intake-timetable.png").read_bytes()
    audio_part = {
        "type": "input_audio",
        "input_audio": {"data": "data:audio/wav;base64," + base64.b64encode(wav).decode(), "format": "wav"},
    }
    image_part = {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64," + base64.b64encode(image).decode()},
    }
    expected_messages = [
        [{"type": "text", "text": f"[M1] 学生文字：{HELP}"}],
        [
            {"type": "text", "text": "[M2] 学生原始录音开始"},
            audio_part,
            {"type": "text", "text": "[M2] 学生原始录音结束"},
        ],
        [
            {"type": "text", "text": "[M3] 学生上传图片开始"},
            image_part,
            {"type": "text", "text": "[M3] 学生上传图片结束"},
        ],
        [{"type": "text", "text": f"[M4] 学生文字：{CORRECTION}"}],
    ]
    calls = 0

    def complete(settings, messages, tools=None):
        nonlocal calls
        calls += 1
        user_messages = [m["content"] for m in messages if m["role"] == "user"]
        if calls == 1:
            assert user_messages == [f"[M1] {HELP}"]
        else:
            assert len(user_messages) == 1
            assert user_messages[0][:-1] == [part for message in expected_messages[:calls] for part in message]
        draft = {
            "help_wanted": {
                "value": HELP, "status": "confirmed", "evidence_ids": ["M1"],
                "text_evidence_quotes": {"M1": HELP},
            }
        }
        if calls >= 2:
            draft["life_impact"] = {"value": "凌晨两点睡不着", "status": "confirmed", "evidence_ids": ["M2"]}
        if calls == 3:
            draft["contact_preference"] = {
                "value": "周三 19:10 下课后发站内消息",
                "status": "confirmed",
                "evidence_ids": ["M2", "M3"],
            }
        if calls == 4:
            draft["contact_preference"] = {
                "value": "周五上午十点，先发站内消息",
                "status": "confirmed",
                "evidence_ids": ["M4", "M1", "M999"],
                "text_evidence_quotes": {"M4": "周五上午十点方便", "M1": "周五上午十点"},
            }
            draft["recommended_slot_ids"] = ["slot-fri-1000"]
        return {
            "content": json.dumps({"assistant_reply": "请核对草稿", "draft": draft}),
            "usage": {"total_tokens": 100, "prompt_tokens_details": {"audio_tokens": 40}},
        }

    monkeypatch.setattr("app.llm._chat_completion_stream", complete)
    client = TestClient(create_app(settings))
    case_id = client.post("/api/cases", json={}).json()["id"]
    path = f"/api/cases/{case_id}"

    first = client.post(f"{path}/messages", json={"content": HELP}).json()
    assert first["draft"]["life_impact"]["status"] == "needs_confirmation"
    assert first["draft"]["contact_preference"]["status"] == "needs_confirmation"

    audio = client.post(f"{path}/messages/media", content=wav, headers={"Content-Type": "audio/wav"}).json()
    assert audio["draft"]["life_impact"]["evidence_ids"] == ["M2"]
    timetable = client.post(f"{path}/messages/media", content=image, headers={"Content-Type": "image/png"}).json()
    assert timetable["draft"]["contact_preference"]["evidence_ids"] == ["M2", "M3"]
    updated = client.post(f"{path}/messages", json={"content": CORRECTION}).json()
    assert updated["draft"]["contact_preference"]["evidence_ids"] == ["M4"]
    assert updated["draft"]["life_impact"]["evidence_ids"] == ["M2"]
    assert updated["draft"]["recommended_slot_ids"] == ["slot-fri-1000"]
    trace = updated["trace_events"][-1]["payload"]
    assert trace["usage"]["total_tokens"] == 100
    assert trace["elapsed_ms"] >= 0
    assert trace["model_calls"][0]["usage"]["prompt_tokens_details"]["audio_tokens"] == 40

    assert client.post(
        f"{path}/confirm-booking", json={"slot_id": "slot-fri-1000", "request_id": "req-multimodal"}
    ).status_code == 200
    restarted = TestClient(create_app(settings))
    referral = restarted.get("/api/staff/referrals").json()["pending"][0]
    assert referral["draft"] == restarted.get(path).json()["draft"] == updated["draft"]
    evidence = [m for m in referral["messages"] if m["role"] == "student"]
    assert [(m["source_label"], m["modality"]) for m in evidence] == [
        ("M1", "text"), ("M2", "audio"), ("M3", "image"), ("M4", "text"),
    ]
    assert evidence[3]["content"] == CORRECTION
    for entry, content, content_type in [(evidence[1], wav, "audio/wav"), (evidence[2], image, "image/png")]:
        response = restarted.get(entry["media_url"])
        assert response.headers["Content-Type"] == content_type
        assert response.content == content
    another = restarted.post("/api/cases", json={}).json()["id"]
    assert restarted.get(f"/api/cases/{another}/messages/M2/media").status_code == 404
    assert restarted.post(
        f"{path}/messages/media", content=wav, headers={"Content-Type": "audio/wav"},
    ).status_code == 409


def test_mock_attachment_validation_and_failed_turn_retry(tmp_path, monkeypatch):
    settings = Settings("", "", "test", tmp_path / "cases.db", mock_llm=True)
    client = TestClient(create_app(settings))
    case_id = client.post("/api/cases", json={}).json()["id"]
    path = f"/api/cases/{case_id}/messages/media"
    image = (FIXTURES / "intake-timetable.png").read_bytes()
    headers = {"Content-Type": "image/png"}
    assert client.post(path, content=image, headers={"Content-Type": "image/svg+xml"}).status_code == 415
    assert client.post(path, content=image, headers={"Content-Type": "audio/wav"}).status_code == 400
    assert client.post(path, content=b"x" * (4 * 1024 * 1024 + 1), headers=headers).status_code == 413

    def fail(**kwargs):
        raise LLMError("测试上游故障")

    with monkeypatch.context() as patch:
        patch.setattr("app.service.run_agent_turn", fail)
        assert client.post(path, content=image, headers=headers).status_code == 502
    case = client.get(f"/api/cases/{case_id}").json()
    assert case["messages"] == []
    assert case["trace_events"][-1]["event_type"] == "model_failed"
    saved = client.post(path, content=image, headers=headers).json()
    assert saved["messages"][0]["source_label"] == "M1"
    assert saved["draft"]["contact_preference"]["status"] == "needs_confirmation"
    assert saved["trace_events"][-1]["payload"]["model_calls"] == []

    edited = client.patch(f"/api/cases/{case_id}/draft", json={"contact_preference": "周五上午十点"}).json()
    assert edited["draft"]["contact_preference"]["evidence_ids"] == ["M2"]
    assert edited["draft"]["life_impact"]["status"] == "needs_confirmation"
    assert "周五上午十点" in next(m for m in edited["messages"] if m["source_label"] == "M2")["content"]

    corrected = client.post(
        f"/api/cases/{case_id}/messages", json={"content": CORRECTION},
    ).json()
    assert corrected["draft"]["contact_preference"]["evidence_ids"] == ["M3"]
    assert corrected["draft"]["recommended_slot_ids"] == ["slot-fri-1000"]
