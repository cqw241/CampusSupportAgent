from __future__ import annotations

import base64
import io
import wave
from dataclasses import dataclass
from typing import Any

MAX_MEDIA_BYTES = 4 * 1024 * 1024
MAX_CASE_MEDIA_BYTES = 12 * 1024 * 1024
MAX_AUDIO_SECONDS = 30
MEDIA_TYPES = {
    "audio/wav": "audio",
    "image/png": "image",
    "image/jpeg": "image",
}


@dataclass(frozen=True)
class MessageMedia:
    content_type: str
    data: bytes

    @property
    def modality(self) -> str:
        return MEDIA_TYPES[self.content_type]

    def model_part(self) -> dict[str, Any]:
        encoded = base64.b64encode(self.data).decode("ascii")
        url = f"data:{self.content_type};base64,{encoded}"
        if self.modality == "audio":
            return {"type": "input_audio", "input_audio": {"data": url, "format": "wav"}}
        return {"type": "image_url", "image_url": {"url": url}}


def validate_media(content_type: str, data: bytes) -> MessageMedia:
    if content_type == "audio/wav":
        try:
            with wave.open(io.BytesIO(data), "rb") as recording:
                frames = recording.getnframes()
                if not 0 < frames <= recording.getframerate() * MAX_AUDIO_SECONDS:
                    raise ValueError("录音需在 30 秒以内且包含音频")
                frame_size = recording.getnchannels() * recording.getsampwidth()
                if len(recording.readframes(frames)) != frames * frame_size:
                    raise ValueError("WAV 录音不完整")
        except (wave.Error, EOFError) as exc:
            raise ValueError("无法读取 PCM WAV 录音") from exc
    elif content_type == "image/png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("文件内容与 PNG 格式不符")
    elif content_type == "image/jpeg" and not data.startswith(b"\xff\xd8\xff"):
        raise ValueError("文件内容与 JPEG 格式不符")
    return MessageMedia(content_type, data)
