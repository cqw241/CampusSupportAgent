from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.config import Settings, load_settings
from app.llm import LLMError
from app.media import MAX_MEDIA_BYTES, MEDIA_TYPES, validate_media
from app.schemas import (
    ConfirmBookingRequest,
    ConfirmHandoffRequest,
    CreateCaseRequest,
    SendMessageRequest,
    UpdateDraftRequest,
)
from app.service import BookingSlotConflict, CampusSupportService, ServiceError

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or load_settings()
    service = CampusSupportService(resolved_settings)

    app = FastAPI(title="高校求助与转介 Agent", version="0.1.0")
    app.state.settings = resolved_settings
    app.state.service = service

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    @app.get("/student", include_in_schema=False)
    def student_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "student.html")

    @app.get("/staff", include_in_schema=False)
    def staff_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "staff.html")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "model": resolved_settings.dashscope_model,
            "api_key_configured": bool(resolved_settings.dashscope_api_key),
            "mock_llm": resolved_settings.mock_llm,
        }

    @app.get("/api/students")
    def list_students() -> dict[str, Any]:
        return {"students": service.list_students()}

    @app.get("/api/slots")
    def list_slots(available_only: bool = Query(default=False)) -> dict[str, Any]:
        slots = service.list_slots(available_only=available_only)
        return {"count": len(slots), "slots": slots}

    @app.get("/api/bookings")
    def list_bookings() -> dict[str, Any]:
        bookings = service.list_bookings()
        return {"count": len(bookings), "bookings": bookings}

    @app.get("/api/cases")
    def list_cases() -> dict[str, Any]:
        cases = service.list_cases()
        return {"count": len(cases), "cases": cases}

    @app.post("/api/cases", status_code=201)
    def create_case(payload: CreateCaseRequest) -> dict[str, Any]:
        try:
            return service.create_case(student_id=payload.student_id)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    @app.get("/api/cases/{case_id}")
    def get_case(case_id: str) -> dict[str, Any]:
        try:
            return service.get_case(case_id)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    @app.post("/api/cases/{case_id}/messages")
    def post_message(case_id: str, payload: SendMessageRequest) -> dict[str, Any]:
        try:
            return service.submit_student_message(case_id, payload.content)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except LLMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/cases/{case_id}/messages/media")
    async def post_media_message(case_id: str, request: Request) -> dict[str, Any]:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in MEDIA_TYPES:
            raise HTTPException(status_code=415, detail="请发送 WAV、PNG 或 JPEG 文件")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_MEDIA_BYTES:
                raise HTTPException(status_code=413, detail="单条附件不能超过 4 MiB")
            data.extend(chunk)
        try:
            media = validate_media(content_type, bytes(data))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            return await run_in_threadpool(service.submit_student_message, case_id, "", media=media)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except LLMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/cases/{case_id}/messages/{source_label}/media")
    def get_message_media(case_id: str, source_label: str) -> Response:
        try:
            media = service.get_message_media(case_id, source_label)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        return Response(
            media.data,
            media_type=media.content_type,
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.patch("/api/cases/{case_id}/draft")
    def patch_draft(case_id: str, payload: UpdateDraftRequest) -> dict[str, Any]:
        try:
            return service.update_draft(case_id, payload)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    @app.post("/api/cases/{case_id}/confirm-booking")
    def confirm_booking(case_id: str, payload: ConfirmBookingRequest) -> dict[str, Any]:
        try:
            return service.confirm_booking(case_id, payload.slot_id, payload.request_id)
        except BookingSlotConflict as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": "slot_conflict", "message": exc.detail, "case": exc.case},
            ) from exc
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    @app.post("/api/cases/{case_id}/recover-booking")
    def recover_booking(case_id: str) -> dict[str, Any]:
        try:
            return service.recover_booking(case_id)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    @app.get("/api/staff/referrals")
    def staff_referrals() -> dict[str, Any]:
        return service.list_staff_referrals()

    @app.post("/api/staff/referrals/{case_id}/handoff")
    def confirm_handoff(case_id: str, payload: ConfirmHandoffRequest) -> dict[str, Any]:
        try:
            return service.confirm_handoff(case_id, payload.staff_name, payload.note)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return app


app = create_app()
