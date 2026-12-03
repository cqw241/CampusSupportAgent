from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings, _parse_env_file, load_settings
from app.main import create_app
from app.schemas import validate_draft_against_context


def _make_settings(db_path: Path) -> Settings:
    return Settings(
        dashscope_api_key="sk-test-placeholder",
        dashscope_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        dashscope_model="qwen3.8-omni-flash",
        db_path=db_path,
        mock_llm=True,
    )


def test_env_parser_supports_bare_key_and_key_value(tmp_path: Path) -> None:
    bare_env = tmp_path / ".env.bare"
    bare_env.write_text("sk-bare1234567890\n", encoding="utf-8")
    assert _parse_env_file(bare_env)["DASHSCOPE_API_KEY"] == "sk-bare1234567890"

    kv_env = tmp_path / ".env.kv"
    kv_env.write_text(
        "# comment\nDASHSCOPE_API_KEY='sk-kv987654'\nDASHSCOPE_MODEL=qwen3.8-omni-flash\n",
        encoding="utf-8",
    )
    parsed = _parse_env_file(kv_env)
    assert parsed["DASHSCOPE_API_KEY"] == "sk-kv987654"
    assert parsed["DASHSCOPE_MODEL"] == "qwen3.8-omni-flash"


def test_load_settings_prefers_project_env_over_global_dashscope_model(
    tmp_path: Path, monkeypatch
) -> None:
    project_env = tmp_path / ".env"
    project_env.write_text("sk-project-key-001\n", encoding="utf-8")

    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-global-other-key")
    monkeypatch.setenv("DASHSCOPE_MODEL", "kimi-k2.5")
    monkeypatch.delenv("CAMPUS_API_KEY", raising=False)
    monkeypatch.delenv("CAMPUS_MODEL", raising=False)

    settings = load_settings(env_path=project_env)
    assert settings.dashscope_api_key == "sk-project-key-001"
    assert settings.dashscope_model == "qwen3.8-omni-flash"


def test_server_side_draft_validation_enforces_evidence_and_slots() -> None:
    raw = {
        "summary": "测试摘要",
        "help_wanted": {"value": "想找老师聊聊", "status": "confirmed", "evidence_ids": ["M1", "M99"]},
        "life_impact": {"value": "睡眠变差", "status": "confirmed", "evidence_ids": ["M99"]},
        "contact_preference": {"value": "", "status": "confirmed", "evidence_ids": ["M1"]},
        "urgent_contact_request": {"requested": True, "quote": "尽快联系", "evidence_ids": ["M88"]},
        "recommended_slot_ids": ["slot-wed-1920", "slot-fake-9999"],
    }
    draft, notes = validate_draft_against_context(
        raw,
        valid_source_labels={"M1"},
        available_slot_ids={"slot-wed-1920"},
    )
    assert draft.help_wanted.evidence_ids == ["M1"]
    assert draft.help_wanted.status == "confirmed"
    # M99 被过滤后无有效依据，强制标为待确认
    assert draft.life_impact.evidence_ids == []
    assert draft.life_impact.status == "needs_confirmation"
    # 空值字段强制待确认
    assert draft.contact_preference.status == "needs_confirmation"
    # 缺少真实依据的尽快联系诉求被重置
    assert draft.urgent_contact_request.requested is False
    # 过滤不存在的时段 ID
    assert draft.recommended_slot_ids == ["slot-wed-1920"]
    assert len(notes) >= 2


def test_full_normal_flow_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "campus_test.db"
    client = TestClient(create_app(_make_settings(db_path)))

    # 1. 页面可访问，初始状态无预约、无待接手转介单
    assert client.get("/").status_code == 200
    assert client.get("/staff").status_code == 200
    assert client.get("/api/bookings").json()["count"] == 0
    assert client.get("/api/staff/referrals").json()["pending_count"] == 0

    # 2. 学生创建会话并填写纯文字求助信息
    created = client.post("/api/cases", json={"student_id": "stu-01"}).json()
    case_id = created["id"]
    assert created["status"] == "DRAFTING"

    after_msg = client.post(
        f"/api/cases/{case_id}/messages",
        json={
            "content": "我想找老师聊聊，这几天没睡好，白天上课很难集中注意力。周三晚上方便，最好先发站内消息联系我。"
        },
    )
    assert after_msg.status_code == 200
    case_data = after_msg.json()
    assert case_data["status"] == "DRAFTING"
    assert case_data["draft"] is not None
    assert case_data["draft"]["help_wanted"]["evidence_ids"] == ["M1"]
    assert case_data["booking"] is None

    # 3. 确认之前，服务端必须没有任何预约记录，且工作人员端看不到未提交草稿
    assert client.get("/api/bookings").json()["count"] == 0
    assert client.get("/api/staff/referrals").json()["pending_count"] == 0

    # 4. 学生微调草稿，依然不写入预约
    edited = client.patch(
        f"/api/cases/{case_id}/draft",
        json={"contact_preference": "周三 19:20 以后方便，请先发站内消息"},
    )
    assert edited.status_code == 200
    assert "19:20" in edited.json()["draft"]["contact_preference"]["value"]
    assert client.get("/api/bookings").json()["count"] == 0

    # 5. 学生选择并确认模拟预约时段
    request_id = "req-test-idempotent-001"
    confirmed = client.post(
        f"/api/cases/{case_id}/confirm-booking",
        json={"slot_id": "slot-wed-1920", "request_id": request_id},
    )
    assert confirmed.status_code == 200
    confirmed_case = confirmed.json()
    assert confirmed_case["status"] == "SUBMITTED"
    assert confirmed_case["booking"]["slot_id"] == "slot-wed-1920"
    assert confirmed_case["handoff"] is None

    # 确认后服务端只有一条对应时段的预约
    bookings_resp = client.get("/api/bookings").json()
    assert bookings_resp["count"] == 1
    assert bookings_resp["bookings"][0]["slot_id"] == "slot-wed-1920"
    assert bookings_resp["bookings"][0]["case_id"] == case_id

    # 使用同一 request_id 重复提交保持幂等，依然只有一条预约
    duplicate = client.post(
        f"/api/cases/{case_id}/confirm-booking",
        json={"slot_id": "slot-wed-1920", "request_id": request_id},
    )
    assert duplicate.status_code == 200
    assert client.get("/api/bookings").json()["count"] == 1

    # 6. 工作人员在待接手列表看到该转介单并确认接手
    referrals = client.get("/api/staff/referrals").json()
    assert referrals["pending_count"] == 1
    assert referrals["pending"][0]["id"] == case_id

    handed = client.post(
        f"/api/staff/referrals/{case_id}/handoff",
        json={"staff_name": "王舒老师", "note": "已阅读草稿，将按约定时间发站内消息"},
    )
    assert handed.status_code == 200
    handed_case = handed.json()
    assert handed_case["status"] == "HANDED_OFF"
    assert handed_case["status_label"] == "人工已接手"
    assert handed_case["handoff"]["staff_name"] == "王舒老师"
    assert handed_case["handoff"]["booking_id"] == confirmed_case["booking"]["id"]

    # 7. 重新初始化应用实例模拟刷新页面与服务重启，确认预约和接手状态均持久化可查
    reloaded_client = TestClient(create_app(_make_settings(db_path)))
    reloaded_case = reloaded_client.get(f"/api/cases/{case_id}").json()
    assert reloaded_case["status"] == "HANDED_OFF"
    assert reloaded_case["status_label"] == "人工已接手"
    assert reloaded_case["booking"]["slot_id"] == "slot-wed-1920"
    assert reloaded_case["handoff"]["staff_name"] == "王舒老师"

    reloaded_bookings = reloaded_client.get("/api/bookings").json()
    assert reloaded_bookings["count"] == 1
    assert reloaded_bookings["bookings"][0]["slot_id"] == "slot-wed-1920"

    reloaded_staff = reloaded_client.get("/api/staff/referrals").json()
    assert reloaded_staff["pending_count"] == 0
    assert reloaded_staff["handed_off_count"] == 1
    assert reloaded_staff["handed_off"][0]["id"] == case_id
