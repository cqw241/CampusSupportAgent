from __future__ import annotations

from contextlib import closing
from pathlib import Path
from sqlite3 import connect

import pytest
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


def test_booking_conflict_requires_fresh_confirmation(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "conflict.db"
    client = TestClient(create_app(_make_settings(db_path)))
    first_slot, alternative = "slot-wed-1920", "slot-wed-1950"

    def prepare_case(student_id: str) -> str:
        created = client.post("/api/cases", json={"student_id": student_id})
        assert created.status_code == 201
        case_id = created.json()["id"]
        drafted = client.post(
            f"/api/cases/{case_id}/messages",
            json={"content": "我想找老师聊聊。周三方便，请先发站内消息。"},
        )
        assert drafted.status_code == 200
        assert drafted.json()["draft"]["recommended_slot_ids"][0] == first_slot
        return case_id

    def confirm(case_id: str, slot_id: str, request_id: str):
        return client.post(
            f"/api/cases/{case_id}/confirm-booking",
            json={"slot_id": slot_id, "request_id": request_id},
        )

    def demo_bookings() -> list[tuple[str, str, str]]:
        with closing(connect(db_path)) as conn:
            return conn.execute(
                "SELECT case_id, slot_id, request_id FROM bookings WHERE student_id = ?",
                ("stu-01",),
            ).fetchall()

    demo = prepare_case("stu-01")
    edited = client.patch(
        f"/api/cases/{demo}/draft",
        json={"contact_preference": "周三晚上方便，请先发站内消息。"},
    )
    assert edited.status_code == 200
    assert first_slot in {slot["id"] for slot in edited.json()["available_slots"]}
    other = prepare_case("stu-02")
    assert confirm(other, first_slot, "other-first").status_code == 200

    def unexpected_model_call(*args, **kwargs):
        raise AssertionError("明确的时段冲突应由执行层直接查询")

    monkeypatch.setattr("app.service.run_agent_turn", unexpected_model_call)
    response = confirm(demo, first_slot, "demo-first")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "slot_conflict"
    conflict = detail["case"]
    assert conflict["status"] == "DRAFTING"
    assert conflict["booking"] is None
    assert conflict["draft"]["recommended_slot_ids"] == [alternative]
    assert first_slot not in {slot["id"] for slot in conflict["available_slots"]}
    assert alternative in {slot["id"] for slot in conflict["available_slots"]}
    attempt, occupied, query = conflict["trace_events"][-3:]
    assert attempt["event_type"] == "student_confirmed_slot"
    assert occupied["event_type"] == "booking_conflict"
    assert occupied["payload"]["slot_id"] == first_slot
    assert query["event_type"] == "tool_query_slots"
    assert query["payload"]["arguments"] == {"preferred_day": "周三", "time_window": "晚上"}
    assert query["payload"]["slot_ids"] == [alternative]
    assert client.get(f"/api/cases/{demo}").json()["trace_events"][-1] == query
    assert demo_bookings() == []

    submitted = confirm(demo, alternative, "demo-second")
    assert submitted.status_code == 200
    case = submitted.json()
    assert case["status"] == "SUBMITTED"
    second_confirmation, receipt = case["trace_events"][-2:]
    assert second_confirmation["event_type"] == "student_confirmed_slot"
    assert second_confirmation["payload"]["slot_id"] == alternative
    assert receipt["event_type"] == "booking_confirmed"
    assert receipt["payload"]["booking_id"] == case["booking"]["id"]
    assert confirm(demo, alternative, "demo-second").status_code == 200
    assert demo_bookings() == [(demo, alternative, "demo-second")]

    handed_off = client.post(
        f"/api/staff/referrals/{demo}/handoff", json={"staff_name": "验收老师"}
    )
    assert handed_off.status_code == 200
    assert handed_off.json()["status"] == "HANDED_OFF"
    assert handed_off.json()["handoff"]["booking_id"] == case["booking"]["id"]
    assert demo_bookings() == [(demo, alternative, "demo-second")]


def _prepare_booking(client: TestClient, student_id: str = "stu-01") -> str:
    created = client.post("/api/cases", json={"student_id": student_id})
    assert created.status_code == 201
    case_url = f"/api/cases/{created.json()['id']}"
    drafted = client.post(
        f"{case_url}/messages", json={"content": "我想找老师聊聊。周三晚上方便。"}
    )
    assert drafted.status_code == 200
    return case_url


def _booking_rows(db_path: Path, case_id: str) -> list[tuple[str, str, str, str]]:
    with closing(connect(db_path)) as conn:
        return conn.execute(
            "SELECT id, request_id, slot_id, confirmed_at FROM bookings WHERE case_id = ?",
            (case_id,),
        ).fetchall()


def test_booking_timeout_recovers_committed_receipt(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "receipt-timeout.db"
    monkeypatch.setenv("MOCK_LLM", "1")
    monkeypatch.setenv("CAMPUS_DB_PATH", str(db_path))
    monkeypatch.setenv("CAMPUS_BOOKING_TIMEOUT_AFTER_COMMIT", "1")
    settings = load_settings(env_path=tmp_path / "absent.env")
    client = TestClient(create_app(settings))
    case_url = _prepare_booking(client)
    case_id = case_url.rsplit("/", 1)[1]
    confirmation = {"slot_id": "slot-wed-1920", "request_id": "receipt-timeout"}
    result = client.post(f"{case_url}/confirm-booking", json=confirmation)
    assert result.status_code == 200
    pending = result.json()
    assert pending["status"] == "BOOKING_PENDING"
    assert pending["status_label"] == "确认结果中"
    assert pending["booking"] is None
    assert pending["pending_booking"]["request_id"] == confirmation["request_id"]
    assert client.get("/api/staff/referrals").json()["pending_count"] == 0

    rows = _booking_rows(db_path, case_id)
    [(booking_id, request_id, slot_id, confirmed_at)] = rows
    assert (request_id, slot_id) == (confirmation["request_id"], confirmation["slot_id"])
    with closing(connect(db_path)) as conn:
        assert conn.execute(
            "SELECT booking_request_id, selected_slot_id FROM cases WHERE id = ?", (case_id,)
        ).fetchone() == (request_id, slot_id)

    reloaded = TestClient(create_app(settings))
    assert reloaded.get(case_url).json()["status"] == "BOOKING_PENDING"
    recovered = reloaded.post(f"{case_url}/recover-booking")
    assert recovered.status_code == 200
    submitted = recovered.json()
    assert submitted["status"] == "SUBMITTED"
    assert submitted["booking"]["id"] == booking_id
    assert submitted["booking"]["confirmed_at"] == confirmed_at
    attempt, timeout, lookup, receipt = submitted["trace_events"][-4:]
    assert [event["event_type"] for event in (attempt, timeout, lookup, receipt)] == [
        "student_confirmed_slot", "booking_timeout", "booking_lookup", "booking_confirmed",
    ]
    assert all(event["payload"]["request_id"] == request_id for event in (attempt, timeout, lookup, receipt))
    assert lookup["payload"]["outcome"] == "registered"
    assert receipt["payload"]["booking_id"] == booking_id
    assert receipt["payload"]["confirmed_at"] == confirmed_at
    assert reloaded.post(f"{case_url}/confirm-booking", json=confirmation).json() == submitted
    assert reloaded.post(f"{case_url}/recover-booking").json() == submitted

    assert reloaded.get("/api/staff/referrals").json()["pending"][0]["id"] == case_id
    handoff = reloaded.post(f"/api/staff/referrals/{case_id}/handoff", json={"staff_name": "验收老师"})
    assert handoff.status_code == 200
    assert handoff.json()["status"] == "HANDED_OFF"
    assert handoff.json()["handoff"]["booking_id"] == booking_id
    assert _booking_rows(db_path, case_id) == rows


@pytest.mark.parametrize("slot_taken_during_timeout", [False, True])
def test_booking_timeout_retries_only_after_definitive_miss(
    tmp_path: Path, monkeypatch, slot_taken_during_timeout: bool
) -> None:
    db_path = tmp_path / "unwritten.db"
    app = create_app(_make_settings(db_path))
    service = app.state.service
    client = TestClient(app)
    case_url = _prepare_booking(client)
    case_id = case_url.rsplit("/", 1)[1]
    confirmation = {"slot_id": "slot-wed-1920", "request_id": "original-request"}
    original_register = service._register_booking
    original_lookup = service._lookup_booking
    registrations = []
    queries = []

    def register(attempt_case_id, params):
        if attempt_case_id == case_id and params["request_id"] == confirmation["request_id"]:
            registrations.append({key: params[key] for key in confirmation})
            with closing(connect(db_path)) as conn:
                assert conn.execute(
                    "SELECT selected_slot_id, booking_request_id FROM cases WHERE id = ?", (case_id,)
                ).fetchone() == (confirmation["slot_id"], confirmation["request_id"])
            if len(registrations) == 1:
                raise TimeoutError("预约未写入")
        return original_register(attempt_case_id, params)

    def lookup(request_id):
        queries.append(request_id)
        if len(queries) == 1:
            raise TimeoutError("暂时无法查询")
        return original_lookup(request_id)

    monkeypatch.setattr(service, "_register_booking", register)
    monkeypatch.setattr(service, "_lookup_booking", lookup)
    confirm_url = f"{case_url}/confirm-booking"
    assert client.post(confirm_url, json=confirmation).json()["status"] == "BOOKING_PENDING"
    assert _booking_rows(db_path, case_id) == []
    assert client.patch(f"{case_url}/draft", json={"summary": "修改"}).status_code == 409
    assert client.post(f"{case_url}/messages", json={"content": "补充"}).status_code == 409
    assert client.post(
        confirm_url, json={**confirmation, "slot_id": "slot-wed-1950"}
    ).status_code == 409

    duplicate = client.post(confirm_url, json=confirmation).json()
    assert duplicate["status"] == "BOOKING_PENDING"
    assert duplicate["pending_booking"]["request_id"] == confirmation["request_id"]
    assert duplicate["trace_events"][-1]["payload"]["outcome"] == "unknown"
    assert client.get(case_url).json()["pending_booking"] == duplicate["pending_booking"]
    assert _booking_rows(db_path, case_id) == []
    assert registrations == [confirmation]

    if slot_taken_during_timeout:
        other_case_url = _prepare_booking(client, "stu-02")
        assert client.post(
            f"{other_case_url}/confirm-booking",
            json={**confirmation, "request_id": "other-request"},
        ).json()["status"] == "SUBMITTED"

    resolved = client.post(f"{case_url}/recover-booking").json()
    assert registrations == [confirmation, confirmation]
    assert queries == [confirmation["request_id"]] * 2
    lookups = [t["payload"]["outcome"] for t in resolved["trace_events"] if t["event_type"] == "booking_lookup"]
    assert lookups == ["unknown", "not_registered"]
    assert sum(t["event_type"] == "student_confirmed_slot" for t in resolved["trace_events"]) == 1

    if slot_taken_during_timeout:
        assert resolved["status"] == "DRAFTING"
        assert resolved["pending_booking"] is None
        assert _booking_rows(db_path, case_id) == []
        assert resolved["draft"]["recommended_slot_ids"] == ["slot-wed-1950"]
        assert [t["event_type"] for t in resolved["trace_events"][-2:]] == [
            "booking_conflict", "tool_query_slots",
        ]
        resolved = client.post(
            confirm_url, json={"slot_id": "slot-wed-1950", "request_id": "new-confirmation"}
        ).json()
    else:
        assert client.post(confirm_url, json=confirmation).json() == resolved
        assert registrations == [confirmation, confirmation]

    assert resolved["status"] == "SUBMITTED"
    [(booking_id, request_id, _, _)] = _booking_rows(db_path, case_id)
    assert resolved["booking"]["id"] == booking_id
    assert request_id == ("new-confirmation" if slot_taken_during_timeout else confirmation["request_id"])
