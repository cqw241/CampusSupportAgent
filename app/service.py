from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from time import perf_counter
from typing import Any

from app.config import Settings
from app.db import init_db, open_connection
from app.llm import LLMError, run_agent_turn, slot_query_preferences
from app.media import MAX_CASE_MEDIA_BYTES, MessageMedia
from app.schemas import FIELD_LABELS, ReferralDraft, UpdateDraftRequest, validate_draft_against_context

STATUS_LABELS = {
    "DRAFTING": "草稿整理中",
    "BOOKING_PENDING": "确认结果中",
    "SUBMITTED": "已提交，等待人工接手",
    "HANDED_OFF": "人工已接手",
}


def _case_status(case: sqlite3.Row) -> str:
    # 旧数据库的 status 约束保留，用已持久化的确认参数表示待查回执。
    if case["status"] == "DRAFTING" and case["booking_request_id"] is not None:
        return "BOOKING_PENDING"
    return case["status"]


class ServiceError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class BookingSlotConflict(ServiceError):
    def __init__(self, case: dict[str, Any]):
        super().__init__(409, "该预约时段已被占用，请重新选择并确认")
        self.case = case


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _format_slot(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "counselor_name": row["counselor_name"],
        "day_label": row["day_label"],
        "date_str": row["date_str"],
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "channel": row["channel"],
        "is_booked": bool(row["is_booked"]),
        "label": f"{row['day_label']} ({row['date_str']}) {row['start_time']}–{row['end_time']}",
    }


def _time_window_match(start_time: str, time_window: str | None) -> bool:
    if not time_window:
        return True
    hour = int(start_time.split(":")[0])
    if "晚" in time_window:
        return hour >= 18
    if "上" in time_window or "早" in time_window:
        return hour < 12
    if "下" in time_window:
        return 12 <= hour < 18
    return True


class CampusSupportService:
    def __init__(self, settings: Settings):
        self.settings = settings
        init_db(settings.db_path)

    def _connect(self) -> sqlite3.Connection:
        return open_connection(self.settings.db_path)

    def _append_trace(
        self,
        conn: sqlite3.Connection,
        case_id: str,
        event_type: str,
        summary: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO trace_events (case_id, event_type, summary, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                case_id,
                event_type,
                summary,
                json.dumps(payload or {}, ensure_ascii=False),
                _now_iso(),
            ),
        )

    def list_students(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM students ORDER BY id").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_slots(
        self,
        *,
        available_only: bool = False,
        preferred_day: str | None = None,
        time_window: str | None = None,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            sql = "SELECT * FROM slots"
            params: list[Any] = []
            clauses: list[str] = []
            if available_only:
                clauses.append("is_booked = 0")
            if preferred_day:
                clauses.append("(day_label LIKE ? OR date_str LIKE ?)")
                params.extend([f"%{preferred_day}%", f"%{preferred_day}%"])
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY date_str, start_time"
            rows = conn.execute(sql, params).fetchall()
            slots = [_format_slot(r) for r in rows]
            if time_window:
                slots = [s for s in slots if _time_window_match(s["start_time"], time_window)]
            return slots
        finally:
            conn.close()

    def _query_available_slots(
        self, preferred_day: str | None, time_window: str | None
    ) -> list[dict[str, Any]]:
        return self.list_slots(
            available_only=True, preferred_day=preferred_day, time_window=time_window
        )

    def list_bookings(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT b.*, s.counselor_name, s.day_label, s.date_str, s.start_time, s.end_time, s.channel,
                       st.name AS student_name, st.student_no
                FROM bookings b
                JOIN slots s ON s.id = b.slot_id
                JOIN students st ON st.id = b.student_id
                ORDER BY b.confirmed_at DESC
                """
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "request_id": r["request_id"],
                    "case_id": r["case_id"],
                    "student_id": r["student_id"],
                    "student_name": r["student_name"],
                    "student_no": r["student_no"],
                    "slot_id": r["slot_id"],
                    "slot_label": f"{r['day_label']} ({r['date_str']}) {r['start_time']}–{r['end_time']}",
                    "counselor_name": r["counselor_name"],
                    "channel": r["channel"],
                    "status": r["status"],
                    "confirmed_at": r["confirmed_at"],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def create_case(self, student_id: str | None = None) -> dict[str, Any]:
        conn = self._connect()
        try:
            if student_id:
                student = conn.execute("SELECT id FROM students WHERE id = ?", (student_id,)).fetchone()
                if not student:
                    raise ServiceError(404, f"未找到学生资料: {student_id}")
                target_student_id = student["id"]
            else:
                student = conn.execute("SELECT id FROM students ORDER BY id LIMIT 1").fetchone()
                if not student:
                    raise ServiceError(500, "缺少合成学生种子数据")
                target_student_id = student["id"]

            case_id = _new_id("case")
            now = _now_iso()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO cases (id, student_id, status, draft_json, created_at, updated_at)
                VALUES (?, ?, 'DRAFTING', NULL, ?, ?)
                """,
                (case_id, target_student_id, now, now),
            )
            self._append_trace(conn, case_id, "case_created", "创建求助会话（草稿阶段，无预约记录）")
            conn.execute("COMMIT")
            return self._serialize_case(conn, case_id)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_cases(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT id FROM cases ORDER BY updated_at DESC").fetchall()
            return [self._serialize_case(conn, r["id"]) for r in rows]
        finally:
            conn.close()

    def get_case(self, case_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            return self._serialize_case(conn, case_id)
        finally:
            conn.close()

    def get_message_media(self, case_id: str, source_label: str) -> MessageMedia:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT media.content_type, media.data FROM message_media media
                JOIN messages m ON m.id = media.message_id
                WHERE m.case_id = ? AND m.source_label = ?
                """,
                (case_id, source_label),
            ).fetchone()
            if not row:
                raise ServiceError(404, "未找到该消息的原始附件")
            return MessageMedia(row["content_type"], row["data"])
        finally:
            conn.close()

    def _record_student_message(
        self,
        conn: sqlite3.Connection,
        case_id: str,
        source_label: str,
        content: str,
        now: str,
        media: MessageMedia | None = None,
    ) -> None:
        message_id = _new_id("msg")
        modality = media.modality if media else "text"
        conn.execute(
            """
            INSERT INTO messages (id, case_id, source_label, role, modality, content, created_at)
            VALUES (?, ?, ?, 'student', ?, ?, ?)
            """,
            (message_id, case_id, source_label, modality, content, now),
        )
        if media:
            conn.execute(
                "INSERT INTO message_media (message_id, content_type, data) VALUES (?, ?, ?)",
                (message_id, media.content_type, media.data),
            )
        self._append_trace(
            conn,
            case_id,
            "message_received",
            f"收到学生消息 {source_label}",
            {"source_label": source_label, "modality": modality},
        )

    def submit_student_message(
        self, case_id: str, content: str, *, media: MessageMedia | None = None
    ) -> dict[str, Any]:
        cleaned = content.strip()
        if not cleaned and not media:
            raise ServiceError(400, "求助内容不能为空")

        conn = self._connect()
        try:
            conn.execute("BEGIN")
            case_row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
            if not case_row:
                raise ServiceError(404, f"未找到求助会话: {case_id}")
            if _case_status(case_row) == "BOOKING_PENDING":
                raise ServiceError(409, "预约确认结果中，暂时无法更新求助")
            if case_row["status"] != "DRAFTING":
                raise ServiceError(409, "该求助已提交转介，如需发起新的求助请新建会话")

            student = dict(
                conn.execute("SELECT * FROM students WHERE id = ?", (case_row["student_id"],)).fetchone()
            )

            history = []
            total_media_bytes = len(media.data) if media else 0
            for row in conn.execute(
                """
                SELECT m.*, media.content_type, media.data FROM messages m
                LEFT JOIN message_media media ON media.message_id = m.id
                WHERE m.case_id = ? ORDER BY m.rowid
                """,
                (case_id,),
            ):
                message = dict(row)
                data = message.pop("data")
                content_type = message.pop("content_type")
                if data is not None:
                    total_media_bytes += len(data)
                    message["media"] = MessageMedia(content_type, data)
                history.append(message)
            if total_media_bytes > MAX_CASE_MEDIA_BYTES:
                raise ServiceError(413, "本次求助的附件总大小不能超过 12 MiB，可继续发送文字")
            conn.execute("COMMIT")
        finally:
            conn.close()

        student_count = sum(m["role"] == "student" for m in history)
        assistant_count = len(history) - student_count
        source_label = f"M{student_count + 1}"
        history.append({"role": "student", "source_label": source_label, "content": cleaned, "media": media})

        # 模型与只读工具调用在数据库写事务外执行，避免长时间持锁
        started = perf_counter()
        try:
            turn_result = run_agent_turn(
                settings=self.settings,
                student=student,
                messages_history=history,
                query_slots_fn=self._query_available_slots,
            )
        except LLMError as exc:
            trace_conn = self._connect()
            try:
                self._append_trace(
                    trace_conn, case_id, "model_failed", "本轮草稿整理未完成",
                    {
                        "model": self.settings.dashscope_model,
                        "elapsed_ms": round((perf_counter() - started) * 1000),
                        "model_calls": exc.model_calls,
                    },
                )
            finally:
                trace_conn.close()
            raise
        elapsed_ms = round((perf_counter() - started) * 1000)
        turn_metrics = {
            "model": turn_result.model_name,
            "used_mock": turn_result.used_mock,
            "usage": turn_result.usage,
            "elapsed_ms": elapsed_ms,
            "model_calls": turn_result.model_calls,
        }

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            latest = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
            message_count = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE case_id = ?",
                (case_id,),
            ).fetchone()[0]
            if (
                _case_status(latest) != "DRAFTING"
                or latest["draft_json"] != case_row["draft_json"]
                or message_count != len(history) - 1
            ):
                self._append_trace(
                    conn, case_id, "draft_superseded", "求助已有更新，本轮草稿未写入", turn_metrics
                )
                conn.execute("COMMIT")
                raise ServiceError(409, "求助已有更新，请刷新后再发送")

            validated_draft, validation_notes = validate_draft_against_context(
                turn_result.raw_draft,
                valid_source_labels={m["source_label"] for m in history if m["role"] == "student"},
                available_slot_ids={
                    r["id"] for r in conn.execute("SELECT id FROM slots WHERE is_booked = 0")
                },
                text_sources=(
                    {m["source_label"]: m["content"] for m in history if m["role"] == "student" and not m.get("media")}
                    if not turn_result.used_mock and any(m.get("media") for m in history)
                    else None
                ),
            )
            assistant_label = f"A{assistant_count + 1}"
            now = _now_iso()

            self._record_student_message(conn, case_id, source_label, cleaned, now, media)
            conn.execute(
                """
                INSERT INTO messages (id, case_id, source_label, role, modality, content, created_at)
                VALUES (?, ?, ?, 'assistant', 'text', ?, ?)
                """,
                (_new_id("msg"), case_id, assistant_label, turn_result.assistant_reply, now),
            )
            conn.execute(
                """
                UPDATE cases
                SET draft_json = ?, updated_at = ?
                WHERE id = ? AND status = 'DRAFTING'
                """,
                (validated_draft.model_dump_json(), now, case_id),
            )
            for tc in turn_result.tool_calls_log:
                self._append_trace(
                    conn,
                    case_id,
                    "tool_query_slots",
                    f"只读查询可用预约空档，返回 {tc['result_count']} 个时段",
                    tc,
                )
            self._append_trace(
                conn,
                case_id,
                "draft_validated",
                f"模型（{turn_result.model_name}）生成草稿并通过服务端校验",
                {
                    **turn_metrics,
                    "validation_notes": validation_notes,
                    "recommended_slot_ids": validated_draft.recommended_slot_ids,
                },
            )
            conn.execute("COMMIT")
            return self._serialize_case(conn, case_id)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def update_draft(self, case_id: str, patch: UpdateDraftRequest) -> dict[str, Any]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            case_row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
            if not case_row:
                raise ServiceError(404, f"未找到求助会话: {case_id}")
            if _case_status(case_row) == "BOOKING_PENDING":
                raise ServiceError(409, "预约确认结果中，暂时无法修改草稿")
            if case_row["status"] != "DRAFTING":
                raise ServiceError(409, "已提交的转介单不可修改草稿")

            current = (
                ReferralDraft.model_validate_json(case_row["draft_json"])
                if case_row["draft_json"]
                else ReferralDraft()
            )
            valid_labels = {
                r["source_label"]
                for r in conn.execute(
                    "SELECT source_label FROM messages WHERE case_id = ? AND role = 'student'",
                    (case_id,),
                ).fetchall()
            }
            source_label = f"M{len(valid_labels) + 1}"
            corrections = []
            for name, label in FIELD_LABELS.items():
                supplied = getattr(patch, name)
                field = getattr(current, name)
                if supplied is None or supplied.strip() == field.value:
                    continue
                field.value = supplied.strip()
                field.status = "confirmed" if field.value else "needs_confirmation"
                field.evidence_ids = [source_label] if field.value else []
                corrections.append(f"{label}：{field.value or '撤回此项，待补充'}")
                if name == "contact_preference":
                    current.recommended_slot_ids = []

            if patch.summary is not None and patch.summary.strip() != current.summary:
                current.summary = patch.summary.strip()
                corrections.append(f"转介摘要：{current.summary or '由草稿字段重新整理'}")
            elif corrections:
                current.summary = ""

            urgent = current.urgent_contact_request
            if patch.urgent_requested is not None or patch.urgent_quote is not None:
                requested = urgent.requested if patch.urgent_requested is None else patch.urgent_requested
                quote = (patch.urgent_quote or "").strip() if patch.urgent_quote is not None else urgent.quote
                if (requested, quote) != (urgent.requested, urgent.quote):
                    urgent.requested = requested
                    urgent.quote = quote if requested else ""
                    urgent.evidence_ids = [source_label] if requested else []
                    corrections.append(f"尽快联系：{urgent.quote or ('希望尽快联系' if requested else '撤回此诉求')}")

            now = _now_iso()
            if corrections:
                text = "学生更正草稿\n" + "\n".join(corrections)
                self._record_student_message(conn, case_id, source_label, text, now)
                valid_labels.add(source_label)
                current.pending_confirmations = []

            available_ids = {
                r["id"] for r in conn.execute("SELECT id FROM slots WHERE is_booked = 0").fetchall()
            }
            validated, _ = validate_draft_against_context(
                current,
                valid_source_labels=valid_labels,
                available_slot_ids=available_ids,
            )
            conn.execute(
                "UPDATE cases SET draft_json = ?, updated_at = ? WHERE id = ?",
                (validated.model_dump_json(), now, case_id),
            )
            self._append_trace(conn, case_id, "draft_edited", "学生在提交前更新了求助草稿")
            conn.execute("COMMIT")
            return self._serialize_case(conn, case_id)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _refresh_slots_after_conflict(
        self, conn: sqlite3.Connection, case_row: sqlite3.Row, confirmation: dict[str, Any]
    ) -> None:
        case_id = case_row["id"]
        self._append_trace(
            conn, case_id, "booking_conflict",
            f"{confirmation['slot_label']} 已被占用", confirmation,
        )
        draft = ReferralDraft.model_validate_json(case_row["draft_json"])
        preferred_day, time_window = slot_query_preferences(draft.contact_preference.value)
        slots = self._query_available_slots(preferred_day, time_window)
        slot_ids = [slot["id"] for slot in slots]
        draft.recommended_slot_ids = slot_ids
        conn.execute(
            """
            UPDATE cases
            SET draft_json = ?, selected_slot_id = NULL, booking_request_id = NULL, updated_at = ?
            WHERE id = ?
            """,
            (draft.model_dump_json(), _now_iso(), case_id),
        )
        self._append_trace(
            conn, case_id, "tool_query_slots",
            f"时段冲突后按当前联系偏好重新查询，返回 {len(slot_ids)} 个匹配空档",
            {
                "tool": "query_available_slots",
                "reason": "slot_conflict",
                "arguments": {"preferred_day": preferred_day, "time_window": time_window},
                "result_count": len(slot_ids),
                "slot_ids": slot_ids,
            },
        )

    def _booking_case(self, conn: sqlite3.Connection, case_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise ServiceError(404, f"未找到求助会话: {case_id}")
        return row

    def _booking_confirmation(
        self, conn: sqlite3.Connection, slot_id: str, request_id: str
    ) -> dict[str, str]:
        slot = conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
        if slot is None:
            raise ServiceError(404, f"未找到预约时段: {slot_id}")
        return {"request_id": request_id, "slot_id": slot_id, "slot_label": _format_slot(slot)["label"]}

    def _is_pending_booking(self, case: sqlite3.Row, confirmation: dict[str, str]) -> bool:
        return (
            _case_status(case) == "BOOKING_PENDING"
            and case["booking_request_id"] == confirmation["request_id"]
            and case["selected_slot_id"] == confirmation["slot_id"]
        )

    def confirm_booking(self, case_id: str, slot_id: str, request_id: str) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._booking_case(conn, case_id)
            owner = conn.execute(
                "SELECT id, selected_slot_id FROM cases WHERE booking_request_id = ?",
                (request_id,),
            ).fetchone()
            if owner and (owner["id"] != case_id or owner["selected_slot_id"] != slot_id):
                raise ServiceError(409, "请求 ID 已被其他预约参数占用")
            if case["status"] != "DRAFTING":
                if owner:
                    return self._serialize_case(conn, case_id)
                raise ServiceError(409, "该求助已完成预约提交，请勿重复提交")

            confirmation = self._booking_confirmation(conn, slot_id, request_id)
            already_pending = _case_status(case) == "BOOKING_PENDING"
            if already_pending:
                if not self._is_pending_booking(case, confirmation):
                    raise ServiceError(409, "原预约确认结果中，请先查询该笔预约")
            else:
                if not case["draft_json"]:
                    raise ServiceError(400, "请先填写求助信息并生成草稿后再确认预约")
                conn.execute(
                    """
                    UPDATE cases SET selected_slot_id = ?, booking_request_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (slot_id, request_id, _now_iso(), case_id),
                )
                self._append_trace(
                    conn, case_id, "student_confirmed_slot",
                    f"学生确认预约时段 {confirmation['slot_label']}", confirmation,
                )

        if already_pending:
            return self.recover_booking(case_id, expected=confirmation)
        result = self._register_and_finish_booking(case_id, confirmation)
        if result["status"] == "DRAFTING":
            raise BookingSlotConflict(result)
        return result

    def _lookup_booking(self, request_id: str) -> sqlite3.Row | None:
        with closing(self._connect()) as conn:
            return conn.execute("SELECT * FROM bookings WHERE request_id = ?", (request_id,)).fetchone()

    def _register_booking(self, case_id: str, confirmation: dict[str, str]) -> sqlite3.Row | None:
        request_id = confirmation["request_id"]
        slot_id = confirmation["slot_id"]
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._booking_case(conn, case_id)
            existing = conn.execute("SELECT * FROM bookings WHERE request_id = ?", (request_id,)).fetchone()
            if existing:
                if existing["case_id"] != case_id or existing["slot_id"] != slot_id:
                    raise ServiceError(409, "请求 ID 已被其他预约参数占用")
                return existing
            if not self._is_pending_booking(case, confirmation):
                return None
            slot = conn.execute("SELECT is_booked FROM slots WHERE id = ?", (slot_id,)).fetchone()
            if slot["is_booked"]:
                return None

            receipt = conn.execute(
                """
                INSERT INTO bookings (id, request_id, case_id, student_id, slot_id, status, confirmed_at)
                VALUES (?, ?, ?, ?, ?, 'CONFIRMED', ?)
                RETURNING *
                """,
                (_new_id("bk"), request_id, case_id, case["student_id"], slot_id, _now_iso()),
            ).fetchone()
            conn.execute("UPDATE slots SET is_booked = 1 WHERE id = ?", (slot_id,))

        if self.settings.mock_llm and self.settings.booking_timeout_after_commit:
            raise TimeoutError("模拟预约服务已提交 SQLite，回执超时")
        return receipt

    def _register_and_finish_booking(
        self, case_id: str, confirmation: dict[str, str]
    ) -> dict[str, Any]:
        try:
            receipt = self._register_booking(case_id, confirmation)
        except TimeoutError:
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._is_pending_booking(self._booking_case(conn, case_id), confirmation):
                    self._append_trace(
                        conn, case_id, "booking_timeout", "预约登记调用超时，等待查询结果", confirmation,
                    )
                return self._serialize_case(conn, case_id)
        return self._finish_booking(case_id, confirmation, receipt)

    def recover_booking(
        self, case_id: str, *, expected: dict[str, str] | None = None
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            case = self._booking_case(conn, case_id)
            if _case_status(case) != "BOOKING_PENDING":
                return self._serialize_case(conn, case_id)
            if expected and not self._is_pending_booking(case, expected):
                return self._serialize_case(conn, case_id)
            confirmation = self._booking_confirmation(
                conn, case["selected_slot_id"], case["booking_request_id"]
            )

        try:
            receipt = self._lookup_booking(confirmation["request_id"])
        except (TimeoutError, sqlite3.OperationalError):
            receipt = None
            outcome, summary = "unknown", "暂时无法查询预约，等待下次确认"
        else:
            if receipt:
                outcome, summary = "registered", "按原请求 ID 查到已登记的预约"
            else:
                outcome, summary = "not_registered", "确认原请求未登记，使用原请求 ID 和时段重试"

        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._booking_case(conn, case_id)
            if not self._is_pending_booking(case, confirmation):
                return self._serialize_case(conn, case_id)
            self._append_trace(
                conn, case_id, "booking_lookup", summary, {**confirmation, "outcome": outcome},
            )
            if outcome == "unknown":
                return self._serialize_case(conn, case_id)
        if outcome == "not_registered":
            return self._register_and_finish_booking(case_id, confirmation)
        return self._finish_booking(case_id, confirmation, receipt)

    def _finish_booking(
        self, case_id: str, confirmation: dict[str, str], receipt: sqlite3.Row | None,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._booking_case(conn, case_id)
            if not self._is_pending_booking(case, confirmation):
                return self._serialize_case(conn, case_id)
            if receipt is None:
                self._refresh_slots_after_conflict(conn, case, confirmation)
            else:
                conn.execute(
                    "UPDATE cases SET status = 'SUBMITTED', updated_at = ? WHERE id = ?",
                    (_now_iso(), case_id),
                )
                booking_id = receipt["id"]
                self._append_trace(
                    conn, case_id, "booking_confirmed",
                    f"模拟预约服务已登记 {confirmation['slot_label']}，写入回执 {booking_id}",
                    {**confirmation, "booking_id": booking_id, "confirmed_at": receipt["confirmed_at"]},
                )
            return self._serialize_case(conn, case_id)

    def list_staff_referrals(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, status FROM cases
                WHERE status IN ('SUBMITTED', 'HANDED_OFF')
                ORDER BY
                    CASE status WHEN 'SUBMITTED' THEN 0 ELSE 1 END,
                    updated_at DESC
                """
            ).fetchall()
            referrals = [self._serialize_case(conn, r["id"]) for r in rows]
            pending = [r for r in referrals if r["status"] == "SUBMITTED"]
            handed_off = [r for r in referrals if r["status"] == "HANDED_OFF"]
            return {
                "pending_count": len(pending),
                "handed_off_count": len(handed_off),
                "pending": pending,
                "handed_off": handed_off,
                "all": referrals,
            }
        finally:
            conn.close()

    def confirm_handoff(self, case_id: str, staff_name: str, note: str = "") -> dict[str, Any]:
        cleaned_staff = staff_name.strip()
        if not cleaned_staff:
            raise ServiceError(400, "请填写接手工作人员姓名")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            case_row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
            if not case_row:
                raise ServiceError(404, f"未找到转介单: {case_id}")

            existing_handoff = conn.execute(
                "SELECT * FROM handoffs WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            if existing_handoff:
                conn.execute("COMMIT")
                return self._serialize_case(conn, case_id)

            if case_row["status"] != "SUBMITTED":
                raise ServiceError(409, "该求助尚未完成预约提交，无法接手")

            booking_row = conn.execute(
                "SELECT * FROM bookings WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            if not booking_row:
                raise ServiceError(409, "未找到对应的预约记录，无法完成接手")

            handoff_id = _new_id("ho")
            now = _now_iso()
            conn.execute(
                """
                INSERT INTO handoffs (id, case_id, booking_id, staff_name, note, handed_off_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (handoff_id, case_id, booking_row["id"], cleaned_staff, note.strip(), now),
            )
            conn.execute(
                "UPDATE cases SET status = 'HANDED_OFF', updated_at = ? WHERE id = ?",
                (now, case_id),
            )
            self._append_trace(
                conn,
                case_id,
                "staff_handed_off",
                f"工作人员 {cleaned_staff} 确认接手，生成独立接手回执 {handoff_id}",
                {
                    "handoff_id": handoff_id,
                    "booking_id": booking_row["id"],
                    "staff_name": cleaned_staff,
                    "note": note.strip(),
                },
            )
            conn.execute("COMMIT")
            return self._serialize_case(conn, case_id)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _serialize_case(self, conn: sqlite3.Connection, case_id: str) -> dict[str, Any]:
        case_row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if not case_row:
            raise ServiceError(404, f"未找到求助会话: {case_id}")

        status = _case_status(case_row)
        pending_booking = (
            self._booking_confirmation(conn, case_row["selected_slot_id"], case_row["booking_request_id"])
            if status == "BOOKING_PENDING" else None
        )
        student_row = conn.execute(
            "SELECT * FROM students WHERE id = ?",
            (case_row["student_id"],),
        ).fetchone()
        message_rows = conn.execute(
            """
            SELECT m.*, media.content_type AS media_type
            FROM messages m LEFT JOIN message_media media ON media.message_id = m.id
            WHERE m.case_id = ? ORDER BY m.rowid
            """,
            (case_id,),
        ).fetchall()
        booking_row = conn.execute(
            """
            SELECT b.*, s.counselor_name, s.day_label, s.date_str, s.start_time, s.end_time, s.channel
            FROM bookings b
            JOIN slots s ON s.id = b.slot_id
            WHERE b.case_id = ?
            """,
            (case_id,),
        ).fetchone()
        handoff_row = conn.execute(
            "SELECT * FROM handoffs WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        trace_rows = conn.execute(
            "SELECT * FROM trace_events WHERE case_id = ? ORDER BY id ASC",
            (case_id,),
        ).fetchall()
        avail_slot_rows = conn.execute(
            "SELECT * FROM slots WHERE is_booked = 0 ORDER BY date_str, start_time"
        ).fetchall()

        draft = json.loads(case_row["draft_json"]) if case_row["draft_json"] else None
        booking = (
            {
                "id": booking_row["id"],
                "request_id": booking_row["request_id"],
                "slot_id": booking_row["slot_id"],
                "slot_label": f"{booking_row['day_label']} ({booking_row['date_str']}) {booking_row['start_time']}–{booking_row['end_time']}",
                "counselor_name": booking_row["counselor_name"],
                "channel": booking_row["channel"],
                "status": booking_row["status"],
                "confirmed_at": booking_row["confirmed_at"],
            }
            if booking_row and status in {"SUBMITTED", "HANDED_OFF"}
            else None
        )
        handoff = (
            {
                "id": handoff_row["id"],
                "booking_id": handoff_row["booking_id"],
                "staff_name": handoff_row["staff_name"],
                "note": handoff_row["note"],
                "handed_off_at": handoff_row["handed_off_at"],
            }
            if handoff_row
            else None
        )

        return {
            "id": case_row["id"],
            "status": status,
            "status_label": STATUS_LABELS[status],
            "created_at": case_row["created_at"],
            "updated_at": case_row["updated_at"],
            "student": dict(student_row),
            "messages": [
                {
                    **dict(m),
                    "media_url": (
                        f"/api/cases/{case_id}/messages/{m['source_label']}/media"
                        if m["media_type"] else None
                    ),
                }
                for m in message_rows
            ],
            "draft": draft,
            "available_slots": [_format_slot(s) for s in avail_slot_rows],
            "booking": booking,
            "pending_booking": pending_booking,
            "handoff": handoff,
            "trace_events": [
                {
                    "id": t["id"],
                    "event_type": t["event_type"],
                    "summary": t["summary"],
                    "payload": json.loads(t["payload_json"]),
                    "created_at": t["created_at"],
                }
                for t in trace_rows
            ],
        }
