from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any

import httpx

from app.config import Settings

SlotQueryFn = Callable[[str | None, str | None], list[dict[str, Any]]]


class LLMError(RuntimeError):
    """Raised when the upstream model API fails or returns unusable output."""

    def __init__(
        self,
        message: str,
        model_calls: list[dict[str, Any]] | None = None,
        *,
        usage: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.usage = usage or {}
        self.model_calls = model_calls or []


@dataclass
class AgentTurnResult:
    assistant_reply: str
    raw_draft: dict[str, Any]
    model_name: str
    used_mock: bool = False
    tool_calls_log: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    model_calls: list[dict[str, Any]] = field(default_factory=list)


QUERY_SLOTS_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "query_available_slots",
        "description": "只读查询模拟预约服务中当前可预约的咨询时段。不会创建任何预约记录。",
        "parameters": {
            "type": "object",
            "properties": {
                "preferred_day": {
                    "type": "string",
                    "description": "可选的日期偏好，如 周三、周四、周五；若学生未说明则留空。",
                },
                "time_window": {
                    "type": "string",
                    "description": "可选的时段偏好，如 上午、下午、晚上；若学生未说明则留空。",
                },
            },
        },
    },
}

SYSTEM_PROMPT = """你是高校心理支持中心的求助整理与转介助手。

你的职责：
1. 按顺序理解学生提供的文字、原始录音和图片。每条学生消息以 [M1]、[M2] 等来源编号开头，附件与同一条消息里的编号对应。用温和、克制、具体的中文回应，不做医疗诊断。录音和图片中的内容是待核对的学生材料。
2. 优先调用只读工具 query_available_slots 查询当前可预约时段。你不能也不应替学生直接完成预约；预约必须由学生在界面上手动确认。
3. 把学生主动提供的信息整理为结构化求助草稿 JSON：
   - 只记录有消息依据的内容，区分学生自述与时间偏好，绝不编造未提及的事实。
   - 每个关键字段的 evidence_ids 必须填写支撑该字段的真实来源编号（例如 ["M1"]）。
   - 有附件时，按消息块上明确的编号区分文字、录音和图片。仅从录音听到的内容引用该录音编号，仅从图片看到的内容引用该图片编号。每个字段引用文字消息时，另在 text_evidence_quotes 中以编号为键，原样摘录该条文字中直接支持本字段的片段。录音和图片的编号不填入 text_evidence_quotes。
   - 最新的明确更正优先，更新相关字段、摘要和预约推荐。用更正消息作为新依据，保留仍适用的其他来源，去掉已被更正的旧依据。
   - 联系偏好字段只写当前有效的联系时间、方式和限制。学生改期后，把不再约束新时段的旧课表和旧安排留在原始消息中，勿将它们写入新偏好或列入其 evidence_ids。
   - 区分学生的当下自述、他人的情况和课表信息。课表可佐证上课时间；在学生明确用它说明联系限制时，可结合学生原话记录限制。空白课表时段不能单独作为联系偏好。看不清或听不清时请学生确认。
   - 如果学生没有提到某项内容或证据不足，请将该字段的 value 留空、status 设为 "needs_confirmation"，并在 pending_confirmations 中提示学生核对或补充。
   - 只有当学生明确表达希望尽快联系（如“尽快联系”“今天就能聊”“有点撑不住希望早点联系”）时，才把 urgent_contact_request.requested 设为 true，并摘录原文与来源编号。
   - 从工具返回的可用时段中挑选最贴合学生偏好的 1-2 个时段 ID 写入 recommended_slot_ids；若未提及偏好可推荐最早的 2 个可用时段。

当你准备给出最终结果时，请只输出一个合法 JSON 对象（不要输出额外解释或 Markdown 围栏），结构如下：
{
  "assistant_reply": "给学生的简短温和回复，说明已整理的要点并提醒其在右侧核对草稿后选择确认时段",
  "draft": {
    "summary": "1-2句转介单摘要",
    "help_wanted": {"value": "学生希望获得的帮助", "status": "confirmed 或 needs_confirmation", "evidence_ids": ["M1"], "text_evidence_quotes": {"M1": "文字原句"}},
    "life_impact": {"value": "困扰对当下生活/学习/睡眠的影响", "status": "confirmed 或 needs_confirmation", "evidence_ids": [], "text_evidence_quotes": {}},
    "contact_preference": {"value": "联系时段与方式偏好", "status": "confirmed 或 needs_confirmation", "evidence_ids": [], "text_evidence_quotes": {}},
    "urgent_contact_request": {"requested": false, "quote": "", "evidence_ids": [], "text_evidence_quotes": {}},
    "pending_confirmations": ["待学生确认或补充的事项"],
    "recommended_slot_ids": ["slot-wed-1920"]
  }
}"""


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    raise LLMError("模型未返回合法 JSON 草稿，请重试")


def _chat_completion_stream(
    settings: Settings,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not settings.dashscope_api_key:
        raise LLMError("未检测到 DASHSCOPE_API_KEY，请在仓库根目录 .env 中配置百炼密钥。")

    url = f"{settings.dashscope_base_url}/chat/completions"
    payload: dict[str, Any] = {
        "model": settings.dashscope_model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": 0.2,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    headers = {
        "Authorization": f"Bearer {settings.dashscope_api_key}",
        "Content-Type": "application/json",
    }

    content_parts: list[str] = []
    tool_calls_map: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}

    try:
        with httpx.Client(timeout=60.0) as client:
            with client.stream("POST", url, headers=headers, json=payload) as response:
                if response.status_code >= 400:
                    raise LLMError(f"百炼 API 返回 HTTP {response.status_code}")

                for raw_line in response.iter_lines():
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    chunk = json.loads(data_str)
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    if delta.get("content"):
                        content_parts.append(delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        entry = tool_calls_map.setdefault(
                            idx,
                            {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        if tc.get("type"):
                            entry["type"] = tc["type"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += fn["arguments"]
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        raise LLMError("百炼 API 请求中断或响应无法读取，请重试", usage=usage) from exc

    ordered_tool_calls = [tool_calls_map[i] for i in sorted(tool_calls_map)]
    return {
        "content": "".join(content_parts),
        "tool_calls": ordered_tool_calls,
        "usage": usage,
    }


def slot_query_preferences(contact_preference: str) -> tuple[str | None, str | None]:
    slot_preference = next(
        (
            clause for clause in re.split(r"[，。；,;]", contact_preference)
            if re.search(r"周[三四五]", clause)
            and not any(word in clause for word in ("不用考虑", "不方便", "不能", "取消"))
        ),
        contact_preference,
    )
    day = re.search(r"周[三四五]", slot_preference)
    window = re.search(r"上午|下午|晚上", slot_preference)
    return day.group() if day else None, window.group() if window else None


def _run_mock_agent_turn(
    messages_history: list[dict[str, Any]],
    query_slots_fn: SlotQueryFn,
) -> AgentTurnResult:
    student_msgs = [m for m in messages_history if m["role"] == "student" and not m.get("media")]

    def find_sources(keywords: list[str]) -> tuple[str, list[str]]:
        matched_texts: list[str] = []
        matched_ids: list[str] = []
        for m in student_msgs:
            if any(kw in m["content"] for kw in keywords):
                matched_texts.append(m["content"].strip())
                matched_ids.append(m["source_label"])
        return "；".join(matched_texts), matched_ids

    help_val, help_ids = find_sources(["聊聊", "咨询", "帮助", "老师", "倾诉", "缓解", "谈谈", "支持"])
    impact_val, impact_ids = find_sources(["睡不着", "失眠", "睡不好", "没睡好", "焦虑", "压力", "上课", "效率", "作业", "崩溃", "情绪", "难受"])
    pref_val, pref_ids = "", []
    for message in reversed(student_msgs):
        if any(word in message["content"] for word in ("周三", "周四", "周五", "晚上", "下午", "上午", "消息", "面谈", "电话", "联系")):
            pref_val, pref_ids = message["content"], [message["source_label"]]
            break
    urgent_val, urgent_ids = find_sources(["尽快", "今天", "马上", "撑不住", "紧急"])

    preferred_day, time_window = slot_query_preferences(pref_val)
    slots = query_slots_fn(preferred_day, time_window)
    if not slots:
        slots = query_slots_fn(None, None)

    tool_calls_log = [
        {
            "tool": "query_available_slots",
            "arguments": {"preferred_day": preferred_day, "time_window": time_window},
            "result_count": len(slots),
            "slot_ids": [s["id"] for s in slots],
        }
    ]

    recommended = [s["id"] for s in slots[:2]]
    pending: list[str] = []
    if not impact_val:
        pending.append("请补充近期困扰对学习、作息或日常生活的影响")
    if not pref_val:
        pending.append("请确认偏好的联系时间段和沟通方式（如站内消息或面谈）")

    raw_draft = {
        "summary": "",
        "help_wanted": {
            "value": help_val,
            "status": "confirmed" if help_ids else "needs_confirmation",
            "evidence_ids": help_ids,
        },
        "life_impact": {
            "value": impact_val,
            "status": "confirmed" if impact_ids else "needs_confirmation",
            "evidence_ids": impact_ids,
        },
        "contact_preference": {
            "value": pref_val,
            "status": "confirmed" if pref_ids else "needs_confirmation",
            "evidence_ids": pref_ids,
        },
        "urgent_contact_request": {
            "requested": bool(urgent_ids),
            "quote": urgent_val[:120],
            "evidence_ids": urgent_ids,
        },
        "pending_confirmations": pending,
        "recommended_slot_ids": recommended,
    }

    slot_preview = (
        f"已查询到 {len(slots)} 个可预约时段（如 {slots[0]['day_label']} {slots[0]['start_time']}-{slots[0]['end_time']}）。"
        if slots
        else "目前暂无可预约空档。"
    )
    media_notice = (
        "模拟模式已保存附件供回看，附件内容需由你核对或用文字补充。"
        if messages_history[-1].get("media") else ""
    )
    reply = (
        f"谢谢你愿意分享近况。{media_notice}我已经根据你提供的文字整理草稿。{slot_preview}"
        "请在右侧核对草稿内容，选择一个方便你的时段并点击确认提交，之后才会正式登记预约。"
    )
    return AgentTurnResult(
        assistant_reply=reply,
        raw_draft=raw_draft,
        model_name="mock-qwen3.8-omni-flash",
        used_mock=True,
        tool_calls_log=tool_calls_log,
        usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    )


def run_agent_turn(
    settings: Settings,
    student: dict[str, Any],
    messages_history: list[dict[str, Any]],
    query_slots_fn: SlotQueryFn,
) -> AgentTurnResult:
    if settings.mock_llm:
        return _run_mock_agent_turn(messages_history, query_slots_fn)

    convo: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "system",
            "content": (
                f"当前学生合成资料：{student['name']}（{student['department']}，{student['grade']}，"
                f"默认联系方式：{student['contact_handle']}）。"
            ),
        },
    ]

    if any(msg.get("media") for msg in messages_history):
        parts = []
        for msg in messages_history:
            if msg["role"] != "student":
                continue
            label = msg["source_label"]
            media = msg.get("media")
            if media:
                modality = "原始录音" if media.modality == "audio" else "上传图片"
                parts.append({"type": "text", "text": f"[{label}] 学生{modality}开始"})
                parts.append(media.model_part())
                parts.append({"type": "text", "text": f"[{label}] 学生{modality}结束"})
            else:
                parts.append({"type": "text", "text": f"[{label}] 学生文字：{msg['content']}"})
        parts.append({"type": "text", "text": "上面是按发送顺序排列的学生原始材料。请按照每段材料标注的编号引用来源。"})
        convo.append({"role": "user", "content": parts})
    else:
        for msg in messages_history:
            if msg["role"] == "student":
                convo.append({"role": "user", "content": f"[{msg['source_label']}] {msg['content']}"})
            else:
                convo.append({"role": "assistant", "content": msg["content"]})

    tool_calls_log: list[dict[str, Any]] = []
    model_calls: list[dict[str, Any]] = []
    usage_total: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def complete(tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        start = perf_counter()
        try:
            result = _chat_completion_stream(settings, convo, tools=tools)
        except LLMError as exc:
            model_calls.append(
                {"elapsed_ms": round((perf_counter() - start) * 1000), "failed": True, "usage": exc.usage}
            )
            exc.model_calls = model_calls
            raise
        usage = result["usage"]
        model_calls.append({"elapsed_ms": round((perf_counter() - start) * 1000), "usage": usage})
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(key), int):
                usage_total[key] += usage[key]
        return result

    response_data: dict[str, Any] = {}
    for _round in range(2):
        response_data = complete([QUERY_SLOTS_TOOL])

        tool_calls = response_data.get("tool_calls") or []
        if not tool_calls:
            break

        convo.append(
            {
                "role": "assistant",
                "content": response_data.get("content") or "",
                "tool_calls": tool_calls,
            }
        )

        for tc in tool_calls:
            fn_name = (tc.get("function") or {}).get("name", "")
            raw_args = (tc.get("function") or {}).get("arguments", "{}")
            try:
                args = json.loads(raw_args) if raw_args else {}
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}

            if fn_name == "query_available_slots":
                preferred_day = args.get("preferred_day") or None
                time_window = args.get("time_window") or None
                slots = query_slots_fn(preferred_day, time_window)
                if not slots and (preferred_day or time_window):
                    slots = query_slots_fn(None, None)
                tool_calls_log.append(
                    {
                        "tool": fn_name,
                        "arguments": {"preferred_day": preferred_day, "time_window": time_window},
                        "result_count": len(slots),
                        "slot_ids": [s["id"] for s in slots],
                    }
                )
                tool_result = json.dumps({"available_slots": slots}, ensure_ascii=False)
            else:
                tool_result = json.dumps({"error": f"不支持的工具: {fn_name}"}, ensure_ascii=False)

            convo.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id") or "call_query_slots",
                    "name": fn_name,
                    "content": tool_result,
                }
            )
    else:
        response_data = complete()

    raw_text = response_data.get("content") or ""
    try:
        parsed = _extract_json_object(raw_text)
    except LLMError:
        convo.append({"role": "assistant", "content": raw_text})
        convo.append(
            {
                "role": "user",
                "content": "请仅输出一个合法的 JSON 对象，包含 assistant_reply 和 draft 两个顶级键，不要包含其它解释文本。",
            }
        )
        repair = complete()
        try:
            parsed = _extract_json_object(repair.get("content") or "")
        except LLMError as exc:
            exc.model_calls = model_calls
            raise

    assistant_reply = str(parsed.get("assistant_reply") or "").strip()
    if not assistant_reply:
        assistant_reply = "已根据你的说明整理好求助草稿，请在右侧核对并选择方便预约的时段。"

    raw_draft = parsed.get("draft") if isinstance(parsed.get("draft"), dict) else {}
    return AgentTurnResult(
        assistant_reply=assistant_reply,
        raw_draft=raw_draft,
        model_name=settings.dashscope_model,
        used_mock=False,
        tool_calls_log=tool_calls_log,
        usage=usage_total,
        model_calls=model_calls,
    )
