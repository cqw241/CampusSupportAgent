from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen3.8-omni-flash"


@dataclass(frozen=True)
class Settings:
    dashscope_api_key: str
    dashscope_base_url: str
    dashscope_model: str
    db_path: Path
    mock_llm: bool = False
    booking_timeout_after_commit: bool = False


def _parse_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values

    raw_text = env_path.read_text(encoding="utf-8-sig")
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                values[key] = value
        elif line.startswith("sk-") and "DASHSCOPE_API_KEY" not in values:
            # 兼容 .env 仅包含单行裸密钥的写法
            values["DASHSCOPE_API_KEY"] = line
    return values


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _first_non_empty(*candidates: str | None) -> str:
    for candidate in candidates:
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def load_settings(env_path: Path | None = None) -> Settings:
    file_values = _parse_env_file(env_path or (PROJECT_ROOT / ".env"))

    # 项目级环境变量 > 项目根目录 .env > 系统全局回退（模型默认锁定 qwen3.8-omni-flash，避免被系统全局 DASHSCOPE_MODEL 劫持）
    api_key = _first_non_empty(
        os.environ.get("CAMPUS_API_KEY"),
        file_values.get("CAMPUS_API_KEY"),
        file_values.get("DASHSCOPE_API_KEY"),
        os.environ.get("DASHSCOPE_API_KEY"),
    )
    base_url = _first_non_empty(
        os.environ.get("CAMPUS_BASE_URL"),
        file_values.get("CAMPUS_BASE_URL"),
        file_values.get("DASHSCOPE_BASE_URL"),
        DEFAULT_BASE_URL,
    ).rstrip("/")
    model = _first_non_empty(
        os.environ.get("CAMPUS_MODEL"),
        file_values.get("CAMPUS_MODEL"),
        file_values.get("DASHSCOPE_MODEL"),
        DEFAULT_MODEL,
    )
    db_raw = _first_non_empty(
        os.environ.get("CAMPUS_DB_PATH"),
        file_values.get("CAMPUS_DB_PATH"),
        str(PROJECT_ROOT / "data" / "campus_support.db"),
    )
    mock_raw = _first_non_empty(
        os.environ.get("MOCK_LLM"),
        file_values.get("MOCK_LLM"),
        "0",
    )

    db_path = Path(db_raw)
    if not db_path.is_absolute():
        db_path = PROJECT_ROOT / db_path

    return Settings(
        dashscope_api_key=api_key,
        dashscope_base_url=base_url,
        dashscope_model=model,
        db_path=db_path,
        mock_llm=_is_truthy(mock_raw),
        booking_timeout_after_commit=_is_truthy(os.environ.get("CAMPUS_BOOKING_TIMEOUT_AFTER_COMMIT")),
    )
