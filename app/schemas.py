from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class DraftField(BaseModel):
    value: str = ""
    status: Literal["confirmed", "needs_confirmation"] = "needs_confirmation"
    evidence_ids: list[str] = Field(default_factory=list)


class UrgentContactRequest(BaseModel):
    requested: bool = False
    quote: str = ""
    evidence_ids: list[str] = Field(default_factory=list)


class ReferralDraft(BaseModel):
    summary: str = ""
    help_wanted: DraftField = Field(default_factory=DraftField)
    life_impact: DraftField = Field(default_factory=DraftField)
    contact_preference: DraftField = Field(default_factory=DraftField)
    urgent_contact_request: UrgentContactRequest = Field(default_factory=UrgentContactRequest)
    pending_confirmations: list[str] = Field(default_factory=list)
    recommended_slot_ids: list[str] = Field(default_factory=list)


class CreateCaseRequest(BaseModel):
    student_id: str | None = None


class SendMessageRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=4000)


class UpdateDraftRequest(BaseModel):
    summary: str | None = Field(default=None, max_length=600)
    help_wanted: str | None = Field(default=None, max_length=1000)
    life_impact: str | None = Field(default=None, max_length=1000)
    contact_preference: str | None = Field(default=None, max_length=500)
    urgent_requested: bool | None = None
    urgent_quote: str | None = Field(default=None, max_length=500)


class ConfirmBookingRequest(BaseModel):
    slot_id: str = Field(..., min_length=1, max_length=64)
    request_id: str = Field(..., min_length=1, max_length=128)


class ConfirmHandoffRequest(BaseModel):
    staff_name: str = Field(..., min_length=1, max_length=64)
    note: str = Field(default="", max_length=1000)


FIELD_LABELS = {
    "help_wanted": "希望获得的帮助",
    "life_impact": "困扰对当下生活的影响",
    "contact_preference": "联系偏好",
}


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _coerce_draft_field(raw: Any) -> DraftField:
    if isinstance(raw, DraftField):
        return raw.model_copy(deep=True)
    if isinstance(raw, str):
        return DraftField(value=raw.strip(), status="needs_confirmation", evidence_ids=[])
    if isinstance(raw, dict):
        value = str(raw.get("value") or "").strip()
        raw_status = str(raw.get("status") or "").strip()
        status: Literal["confirmed", "needs_confirmation"] = (
            "confirmed" if raw_status == "confirmed" else "needs_confirmation"
        )
        raw_ev = raw.get("evidence_ids")
        evidence_ids = [str(item).strip() for item in raw_ev] if isinstance(raw_ev, list) else []
        return DraftField(value=value, status=status, evidence_ids=evidence_ids)
    return DraftField()


def _coerce_urgent(raw: Any) -> UrgentContactRequest:
    if isinstance(raw, UrgentContactRequest):
        return raw.model_copy(deep=True)
    if isinstance(raw, dict):
        requested = bool(raw.get("requested", False))
        quote = str(raw.get("quote") or "").strip()
        raw_ev = raw.get("evidence_ids")
        evidence_ids = [str(item).strip() for item in raw_ev] if isinstance(raw_ev, list) else []
        return UrgentContactRequest(requested=requested, quote=quote, evidence_ids=evidence_ids)
    return UrgentContactRequest()


def validate_draft_against_context(
    raw_draft: dict[str, Any] | ReferralDraft,
    valid_source_labels: set[str],
    available_slot_ids: set[str],
    *,
    text_sources: dict[str, str] | None = None,
) -> tuple[ReferralDraft, list[str]]:
    """服务端校验草稿字段与证据来源 ID，对缺失证据的字段标为待确认。"""
    data = raw_draft.model_dump() if isinstance(raw_draft, ReferralDraft) else (raw_draft or {})
    notes: list[str] = []

    def verified_sources(ids: list[str], raw: Any, label: str) -> list[str]:
        raw_quotes = raw.get("text_evidence_quotes") if isinstance(raw, dict) else None
        quotes = raw_quotes if isinstance(raw_quotes, dict) else {}
        valid = []
        for source in _dedupe(ids):
            if source not in valid_source_labels:
                notes.append(f"{label} 移除了无效来源编号 {source}")
                continue
            if text_sources is not None and source in text_sources:
                quote = str(quotes.get(source) or "").strip()
                if not quote or quote not in text_sources[source]:
                    notes.append(f"{label} 的文字来源 {source} 缺少可核对原句")
                    continue
            valid.append(source)
        return valid

    validated_fields: dict[str, DraftField] = {}
    pending = [
        str(item).strip()
        for item in (data.get("pending_confirmations") or [])
        if str(item).strip()
    ]

    for field_name, label in FIELD_LABELS.items():
        raw_field = data.get(field_name)
        field = _coerce_draft_field(raw_field)
        field.evidence_ids = verified_sources(field.evidence_ids, raw_field, label)
        if not field.value:
            field.status = "needs_confirmation"
            field.evidence_ids = []
            reminder = f"请补充「{label}」"
            if reminder not in pending:
                pending.append(reminder)
        elif not field.evidence_ids:
            field.status = "needs_confirmation"
            notes.append(f"{label} 缺少可核查消息来源，已标为待确认")
            reminder = f"请确认「{label}」是否准确"
            if reminder not in pending:
                pending.append(reminder)

        validated_fields[field_name] = field

    raw_urgent = data.get("urgent_contact_request")
    urgent = _coerce_urgent(raw_urgent)
    urgent.evidence_ids = verified_sources(urgent.evidence_ids, raw_urgent, "尽快联系")
    if urgent.requested and not urgent.evidence_ids:
        urgent.requested = False
        urgent.quote = ""
        notes.append("尽快联系诉求缺少原始消息依据，已重置为未触发")

    raw_slots = data.get("recommended_slot_ids")
    rec_slots = _dedupe(
        [
            str(slot_id).strip()
            for slot_id in (raw_slots if isinstance(raw_slots, list) else [])
            if str(slot_id).strip() in available_slot_ids
        ]
    )

    summary = str(data.get("summary") or "").strip()
    if not summary:
        parts = [
            validated_fields[name].value
            for name in ("help_wanted", "life_impact", "contact_preference")
            if validated_fields[name].value
        ]
        summary = "；".join(parts)[:180] if parts else "学生发起了心理支持求助，待补充细节。"

    draft = ReferralDraft(
        summary=summary,
        help_wanted=validated_fields["help_wanted"],
        life_impact=validated_fields["life_impact"],
        contact_preference=validated_fields["contact_preference"],
        urgent_contact_request=urgent,
        pending_confirmations=_dedupe(pending),
        recommended_slot_ids=rec_slots,
    )
    return draft, notes
